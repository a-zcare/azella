"""Azella AI Gateway: routing, fallback, limits, usage and cost accounting.

* Routes map a task type (``chat``, ``plan``, ``summarize``, ``embed``...) to an
  ordered list of ``provider:model`` references. ``default`` is used otherwise.
* A provider is skipped when its data policy does not allow the request's
  data class, while it is cooling down after a rate limit or repeated failures,
  or when a paid model would exceed the daily/monthly budget.
* Requests wait in a FIFO queue bounded by a global and a per-provider
  concurrency limit, are retried with backoff on transient errors, and fall
  back to the next model. When nothing is usable ``AllProvidersFailed`` carries
  a readable reason and, when known, when to try again.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import time
from dataclasses import dataclass, field
from collections.abc import AsyncIterator, Awaitable, Callable

from azella_modules.ai_gateway.providers import LOCAL_KINDS, Provider, ProviderConfig, build_provider
from azella_modules.ai_gateway.types import (DATA_CLASSES, AllProvidersFailed, AuthFailed, BadRequest, BudgetExceeded,
                                             ChatRequest, ChatResponse, NotSupported, ProviderError, RateLimited,
                                             StreamChunk, Unavailable, Usage)
from azella_modules.common.db import Database

log = logging.getLogger('azella.ai_gateway')


@dataclass
class Limits:
    daily_cost: float | None = None      # in the pricing currency (USD by default)
    monthly_cost: float | None = None
    daily_tokens: int | None = None
    monthly_tokens: int | None = None
    max_concurrency: int = 4
    queue_timeout: float = 120.0
    retries: int = 2
    backoff: float = 1.0
    failure_cooldown: float = 30.0


@dataclass
class Price:
    input_per_mtok: float = 0.0
    output_per_mtok: float = 0.0

    def cost(self, usage: Usage) -> float:
        return (usage.input_tokens * self.input_per_mtok + usage.output_tokens * self.output_per_mtok) / 1_000_000


def split_ref(ref: str) -> tuple[str, str]:
    provider, sep, model = ref.partition(':')
    if not sep or not provider or not model:
        raise ValueError(f'Model reference must be provider:model, got {ref!r}')
    return provider, model


class UsageLedger:
    def __init__(self, db: Database):
        self.db = db
        db.executescript('''CREATE TABLE IF NOT EXISTS ai_usage (
            ts REAL NOT NULL, day TEXT NOT NULL, month TEXT NOT NULL, provider TEXT NOT NULL,
            model TEXT NOT NULL, task TEXT NOT NULL, principal TEXT NOT NULL,
            input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cost REAL NOT NULL, outcome TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS ai_usage_day ON ai_usage(day);
            CREATE INDEX IF NOT EXISTS ai_usage_month ON ai_usage(month);''')

    def record(self, provider: str, model: str, task: str, principal: str, usage: Usage, cost: float, outcome: str = 'ok') -> None:
        t = dt.datetime.now(dt.UTC)
        self.db.execute('INSERT INTO ai_usage VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                        (t.timestamp(), t.strftime('%Y-%m-%d'), t.strftime('%Y-%m'), provider, model, task, principal,
                         usage.input_tokens, usage.output_tokens, cost, outcome))

    def totals(self, period: str = 'day') -> dict:
        t = dt.datetime.now(dt.UTC)
        column, value = ('day', t.strftime('%Y-%m-%d')) if period == 'day' else ('month', t.strftime('%Y-%m'))
        row = self.db.one(f'SELECT COALESCE(SUM(cost),0) AS cost, COALESCE(SUM(input_tokens+output_tokens),0) AS tokens, '
                          f'COUNT(*) AS requests FROM ai_usage WHERE {column}=? AND outcome=?', (value, 'ok'))
        return {'cost': float(row['cost']), 'tokens': int(row['tokens']), 'requests': int(row['requests'])}

    def by_model(self, period: str = 'month') -> list[dict]:
        t = dt.datetime.now(dt.UTC)
        column, value = ('day', t.strftime('%Y-%m-%d')) if period == 'day' else ('month', t.strftime('%Y-%m'))
        return self.db.query(f'SELECT provider, model, COUNT(*) AS requests, SUM(input_tokens) AS input_tokens, '
                             f'SUM(output_tokens) AS output_tokens, SUM(cost) AS cost FROM ai_usage WHERE {column}=? '
                             f'GROUP BY provider, model ORDER BY cost DESC', (value,))


@dataclass
class _State:
    cooldown_until: float = 0.0
    failures: int = 0
    last_error: str = ''
    semaphore: asyncio.Semaphore | None = None


@dataclass
class Gateway:
    providers: dict[str, Provider]
    routes: dict[str, list[str]]
    ledger: UsageLedger | None = None
    limits: Limits = field(default_factory=Limits)
    pricing: dict[str, Price] = field(default_factory=dict)
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    clock: Callable[[], float] = time.monotonic

    def __post_init__(self):
        self._state = {name: _State() for name in self.providers}
        self._global: asyncio.Semaphore | None = None

    # -- helpers ---------------------------------------------------------
    def _sem(self, name: str) -> asyncio.Semaphore:
        st = self._state.setdefault(name, _State())
        if st.semaphore is None:
            st.semaphore = asyncio.Semaphore(max(1, self.providers[name].config.concurrency))
        return st.semaphore

    @property
    def _global_sem(self) -> asyncio.Semaphore:
        if self._global is None:
            self._global = asyncio.Semaphore(max(1, self.limits.max_concurrency))
        return self._global

    def price(self, ref: str) -> Price:
        provider, _ = split_ref(ref)
        if ref in self.pricing:
            return self.pricing[ref]
        if provider in self.providers and self.providers[provider].config.kind in LOCAL_KINDS:
            return Price()
        return self.pricing.get(provider + ':*', Price())

    def budget_reason(self) -> str | None:
        if not self.ledger:
            return None
        lim = self.limits
        day, month = self.ledger.totals('day'), self.ledger.totals('month')
        if lim.daily_cost is not None and day['cost'] >= lim.daily_cost:
            return 'daily cost limit reached'
        if lim.monthly_cost is not None and month['cost'] >= lim.monthly_cost:
            return 'monthly cost limit reached'
        if lim.daily_tokens is not None and day['tokens'] >= lim.daily_tokens:
            return 'daily token limit reached'
        if lim.monthly_tokens is not None and month['tokens'] >= lim.monthly_tokens:
            return 'monthly token limit reached'
        return None

    def candidates(self, request: ChatRequest) -> list[str]:
        refs = request.models or self.routes.get(request.task) or self.routes.get('default') or []
        seen, out = set(), []
        for ref in refs:
            if ref not in seen:
                seen.add(ref)
                out.append(ref)
        return out

    def _skip_reason(self, ref: str, request: ChatRequest, budget: str | None) -> str | None:
        name, _ = split_ref(ref)
        provider = self.providers.get(name)
        if provider is None:
            return 'provider not configured'
        if not provider.config.enabled:
            return 'provider disabled'
        if request.providers is not None and name not in request.providers:
            return 'policy: provider not allowed for this workspace'
        if request.local_only and not (provider.config.local or provider.config.kind in LOCAL_KINDS):
            return 'policy: only local models are allowed for this data'
        if DATA_CLASSES.index(request.data_class) > DATA_CLASSES.index(provider.config.max_data_class):
            return f'policy: {request.data_class} data is not sent to this provider'
        st = self._state[name]
        if st.cooldown_until > self.clock():
            return f'cooling down ({st.last_error})'
        if budget and (self.price(ref).input_per_mtok or self.price(ref).output_per_mtok):
            return f'budget: {budget}'
        return None

    async def _acquire(self, name: str) -> None:
        try:
            await asyncio.wait_for(self._global_sem.acquire(), self.limits.queue_timeout)
        except TimeoutError:
            raise Unavailable('Gateway queue is full') from None
        try:
            await asyncio.wait_for(self._sem(name).acquire(), self.limits.queue_timeout)
        except TimeoutError:
            self._global_sem.release()
            raise Unavailable('Provider queue is full') from None

    def _release(self, name: str) -> None:
        self._sem(name).release()
        self._global_sem.release()

    def _fail(self, name: str, exc: ProviderError) -> None:
        st = self._state[name]
        st.last_error = type(exc).__name__
        if isinstance(exc, RateLimited):
            st.cooldown_until = self.clock() + (exc.retry_after or max(self.limits.failure_cooldown, 5))
        elif isinstance(exc, Unavailable):
            st.failures += 1
            if st.failures >= max(1, self.limits.retries + 1):
                st.cooldown_until = self.clock() + self.limits.failure_cooldown
        elif isinstance(exc, AuthFailed):
            st.cooldown_until = self.clock() + 600

    # -- public API --------------------------------------------------------
    async def chat(self, request: ChatRequest, principal: str = 'system') -> ChatResponse:
        attempts: list[str] = []
        budget = self.budget_reason()
        retry_after: float | None = None
        for ref in self.candidates(request):
            reason = self._skip_reason(ref, request, budget)
            if reason:
                attempts.append(f'{ref}: {reason}')
                name = ref.partition(':')[0]
                if name in self._state and self._state[name].cooldown_until > self.clock():
                    wait = self._state[name].cooldown_until - self.clock()
                    retry_after = wait if retry_after is None else min(retry_after, wait)
                continue
            name, model = split_ref(ref)
            provider = self.providers[name]
            for attempt in range(self.limits.retries + 1):
                try:
                    await self._acquire(name)
                    try:
                        timeout = request.timeout or provider.config.timeout
                        response = await asyncio.wait_for(provider.chat(model, request), timeout + 5)
                    finally:
                        self._release(name)
                except TimeoutError:
                    exc: ProviderError = Unavailable('Provider timed out')
                except ProviderError as e:
                    exc = e
                else:
                    self._state[name].failures = 0
                    response.cost = self.price(ref).cost(response.usage)
                    response.attempts = attempts + [f'{ref}: ok']
                    if self.ledger:
                        await asyncio.to_thread(self.ledger.record, name, model, request.task, principal,
                                                response.usage, response.cost)
                    return response
                attempts.append(f'{ref}: {type(exc).__name__}: {exc}')
                self._fail(name, exc)
                if isinstance(exc, RateLimited):
                    wait = exc.retry_after or self.limits.failure_cooldown
                    retry_after = wait if retry_after is None else min(retry_after, wait)
                    break
                if isinstance(exc, (AuthFailed, BadRequest, NotSupported)) or not exc.retryable:
                    break
                if attempt < self.limits.retries:
                    await self.sleep(self.limits.backoff * (2 ** attempt))
        if not attempts:
            raise AllProvidersFailed('No AI model is configured for this task. Add a provider in the AI settings.', [])
        if budget and all('budget' in a or 'policy' in a or 'not configured' in a for a in attempts):
            raise BudgetExceeded(f'AI {budget}; only free or local models can be used until the limit resets.')
        raise AllProvidersFailed('All allowed AI models are unavailable right now.', attempts, retry_after)

    async def stream(self, request: ChatRequest, principal: str = 'system') -> AsyncIterator[StreamChunk]:
        """Stream from the first usable model; fallback happens only before the first chunk."""
        attempts: list[str] = []
        budget = self.budget_reason()
        for ref in self.candidates(request):
            reason = self._skip_reason(ref, request, budget)
            if reason:
                attempts.append(f'{ref}: {reason}')
                continue
            name, model = split_ref(ref)
            started = False
            try:
                await self._acquire(name)
                try:
                    async for chunk in self.providers[name].stream(model, request):
                        started = True
                        if chunk.done:
                            usage = chunk.usage or Usage()
                            if self.ledger:
                                await asyncio.to_thread(self.ledger.record, name, model, request.task, principal,
                                                        usage, self.price(ref).cost(usage))
                        yield chunk
                finally:
                    self._release(name)
                return
            except ProviderError as exc:
                self._fail(name, exc)
                attempts.append(f'{ref}: {type(exc).__name__}')
                if started:
                    raise
        raise AllProvidersFailed('All allowed AI models are unavailable right now.', attempts)

    async def embed(self, texts: list[str], data_class: str = 'personal', principal: str = 'system', *,
                    local_only: bool = False, providers: list[str] | None = None) -> tuple[str, list[list[float]]]:
        request = ChatRequest([], task='embed', data_class=data_class, local_only=local_only, providers=providers)
        attempts = []
        for ref in self.candidates(request):
            reason = self._skip_reason(ref, request, self.budget_reason())
            if reason:
                attempts.append(f'{ref}: {reason}')
                continue
            name, model = split_ref(ref)
            try:
                await self._acquire(name)
                try:
                    vectors = await self.providers[name].embed(model, texts)
                finally:
                    self._release(name)
            except ProviderError as exc:
                self._fail(name, exc)
                attempts.append(f'{ref}: {type(exc).__name__}')
                continue
            if self.ledger:
                usage = Usage(sum(len(t) for t in texts) // 4, 0)
                await asyncio.to_thread(self.ledger.record, name, model, 'embed', principal, usage, self.price(ref).cost(usage))
            return ref, vectors
        raise AllProvidersFailed('No embedding model is available.', attempts)

    async def gather(self, requests: list[ChatRequest], principal: str = 'system') -> list[ChatResponse | Exception]:
        """Run independent requests in parallel within the concurrency limits."""
        return list(await asyncio.gather(*(self.chat(r, principal) for r in requests), return_exceptions=True))

    async def status(self, check_health: bool = False) -> dict:
        providers = []
        for name, p in self.providers.items():
            st = self._state.get(name, _State())
            item = {'name': name, 'kind': p.config.kind, 'models': p.config.models, 'enabled': p.config.enabled,
                    'max_data_class': p.config.max_data_class, 'local': p.config.local or p.config.kind in LOCAL_KINDS,
                    'cooling_down': st.cooldown_until > self.clock(), 'last_error': st.last_error}
            if check_health:
                try:
                    item['healthy'] = await asyncio.wait_for(p.health(), 10)
                except Exception:
                    item['healthy'] = False
            providers.append(item)
        usage = {}
        if self.ledger:
            usage = {'today': self.ledger.totals('day'), 'month': self.ledger.totals('month'),
                     'by_model': self.ledger.by_model('month')}
        return {'providers': providers, 'routes': self.routes, 'usage': usage,
                'limits': self.limits.__dict__, 'budget_block': self.budget_reason()}

    async def aclose(self) -> None:
        for p in self.providers.values():
            await p.aclose()


ENV_PROVIDERS = {
    # name: (kind, key env, model env, base url env)
    'openai': ('openai', 'OPENAI_API_KEY', 'OPENAI_MODEL', 'OPENAI_BASE_URL'),
    'anthropic': ('anthropic', 'ANTHROPIC_API_KEY', 'ANTHROPIC_MODEL', None),
    'gemini': ('gemini', 'GEMINI_API_KEY', 'GEMINI_MODEL', None),
    'openrouter': ('openrouter', 'OPENROUTER_API_KEY', 'OPENROUTER_MODEL', None),
    'deepseek': ('deepseek', 'DEEPSEEK_API_KEY', 'DEEPSEEK_MODEL', None),
    'groq': ('groq', 'GROQ_API_KEY', 'GROQ_MODEL', None),
    'mistral': ('mistral', 'MISTRAL_API_KEY', 'MISTRAL_MODEL', None),
    'azure': ('azure_openai', 'AZURE_OPENAI_API_KEY', 'AZURE_OPENAI_DEPLOYMENT', 'AZURE_OPENAI_ENDPOINT'),
    'ollama': ('ollama', None, 'OLLAMA_MODEL', 'OLLAMA_BASE_URL'),
    'lmstudio': ('lmstudio', None, 'LMSTUDIO_MODEL', 'LMSTUDIO_BASE_URL'),
    'llamacpp': ('llamacpp', None, 'LLAMACPP_MODEL', 'LLAMACPP_BASE_URL'),
}


def from_config(ai: dict, db: Database | None = None, env: dict | None = None) -> Gateway:
    """Build a gateway from the ``[ai]`` section of azella.toml plus environment.

    Secrets are never stored in the file: ``api_key_env`` names the variable.
    Without explicit providers, providers are discovered from the documented
    environment variables (``OPENAI_API_KEY`` + ``OPENAI_MODEL`` and so on).
    """
    env = dict(os.environ if env is None else env)
    providers: dict[str, Provider] = {}
    for name, spec in (ai.get('providers') or {}).items():
        spec = dict(spec)
        key = env.get(spec.pop('api_key_env', ''), '') if 'api_key_env' in spec else ''
        cfg = ProviderConfig(name=name, kind=spec.pop('kind', name), base_url=spec.pop('base_url', ''), api_key=key,
                             models=list(spec.pop('models', [])), max_data_class=spec.pop('max_data_class', 'personal'),
                             concurrency=int(spec.pop('concurrency', 2)), timeout=float(spec.pop('timeout', 60)),
                             enabled=bool(spec.pop('enabled', True)), local=bool(spec.pop('local', False)),
                             extra_headers=dict(spec.pop('headers', {})), options=spec)
        if cfg.max_data_class not in DATA_CLASSES:
            raise ValueError(f'{name}: max_data_class must be one of {DATA_CLASSES}')
        providers[name] = build_provider(cfg)
    routes = {k: list(v) for k, v in (ai.get('routes') or {}).items()}
    if not providers:
        default: list[str] = []
        for name, (kind, key_env, model_env, url_env) in ENV_PROVIDERS.items():
            key = env.get(key_env, '') if key_env else ''
            model = env.get(model_env, '')
            if (key_env and not key) or not model:
                continue
            local = kind in LOCAL_KINDS
            providers[name] = build_provider(ProviderConfig(
                name=name, kind=kind, api_key=key, base_url=env.get(url_env, '') if url_env else '',
                models=[model], max_data_class='sensitive' if local else 'personal', local=local))
            default.append(f'{name}:{model}')
        routes.setdefault('default', default)
    lim = ai.get('limits') or {}
    limits = Limits(**{k: lim[k] for k in Limits.__dataclass_fields__ if k in lim})
    pricing = {ref: Price(float(p.get('input_per_mtok', 0)), float(p.get('output_per_mtok', 0)))
               for ref, p in (ai.get('pricing') or {}).items()}
    return Gateway(providers, routes, UsageLedger(db) if db else None, limits, pricing)
