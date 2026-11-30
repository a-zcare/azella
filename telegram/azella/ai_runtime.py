"""Durable fail-closed AI accounting; no prompt or answer content is stored."""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
import httpx
from azella_core import catalog_storage
from azella_core.ai_assistant import answer_question

AI_DDL = '''
CREATE TABLE IF NOT EXISTS ai_daily(day TEXT PRIMARY KEY, requests INTEGER NOT NULL DEFAULT 0, reserved INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS ai_requests(id INTEGER PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, user_id INTEGER, day TEXT NOT NULL, reserve INTEGER NOT NULL, status TEXT NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, feedback INTEGER CHECK(feedback IN (-1,1)));
CREATE INDEX IF NOT EXISTS ai_requests_user_day ON ai_requests(user_id, day);
'''

@dataclass(frozen=True)
class AIResult:
    text: str = ''
    request_id: int | None = None
    blocked: str | None = None


def classify_intent(question):
    text = question.casefold()
    # Explanatory questions mention catalog subjects too, but should stay in
    # conversation mode instead of being turned into a search for their words.
    if any(marker in text for marker in (
        'почему', 'зачем', 'как написать', 'как создать', 'как сделать',
        'kāpēc', 'kā uzrakstīt', 'kā izveidot', 'kā izdarīt',
        'why ', 'why?', 'how to write', 'how do i write', 'how to create',
    )):
        return None
    groups = {'recipes': ('рецепт', 'готов', 'ингредиент', 'recipe', 'cook', 'ēdien', 'recep', 'ko gatavot'),
              'movies': ('фильм', 'кино', 'посмотреть', 'watch', 'movie', 'film', 'ko skatīties'),
              'series': ('сериал', 'series', 'seriāl'),
              'books': ('книг', 'читать', 'почитать', 'book', 'read', 'grāmat', 'ko lasīt'),
              'places': ('мест', 'сходить', 'куда сходить', 'place', 'visit', 'viet', 'kur aiziet')}
    found = [category for category, words in groups.items() if any(w in text for w in words)]
    return found[0] if len(found) == 1 else None


def is_recommendation(question):
    text = ' '.join(str(question or '').casefold().split())
    return any(marker in text for marker in (
        'посоветуй', 'порекомендуй', 'что посмотреть', 'что почитать',
        'что приготовить', 'куда сходить', 'подбери', 'выбери мне',
        'recommend', 'suggest', 'what should i watch', 'what to read',
        'what should i cook', 'where should i go', 'iesaki', 'ko skatīties',
        'ko lasīt', 'ko gatavot', 'kur aiziet',
    ))


def is_explanatory_question(question):
    text = ' '.join(str(question or '').casefold().split())
    return any(marker in text for marker in (
        'почему', 'зачем', 'как написать', 'как создать', 'как сделать',
        'kāpēc', 'kā uzrakstīt', 'kā izveidot', 'why ', 'why?',
        'how to write', 'how do i write', 'how to create',
    ))


def _provider_block(exc):
    """Map transport failures to safe user-facing codes without exposing details."""
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
        return 'timeout'
    response = getattr(exc, 'response', None)
    status = getattr(response, 'status_code', None)
    code = getattr(exc, 'code', None)
    name = type(exc).__name__.casefold()
    if status == 401 or code == 401 or str(code).casefold() in {'unauthenticated','invalid_api_key'}:
        return 'provider_auth'
    if status == 403 or code == 403 or str(code).casefold() in {'permission_denied','forbidden'}:
        return 'provider_access'
    if status == 429 or code == 429 or str(code).casefold() in {'resource_exhausted','quota_exceeded'} or any(
            marker in name for marker in ('quota', 'resourceexhausted', 'ratelimit')):
        return 'quota'
    return 'provider_error'


def _reserve(path, user_id, key, day, reserve, budget, user_limit=5, global_limit=20, *, monthly_budget=0,input_price=0,output_price=0,group_id=None,thresholds=(50,80,100)):
    with catalog_storage.transaction(path) as db:
        if db.execute('SELECT 1 FROM ai_requests WHERE request_key=?', (key,)).fetchone():
            return None, 'duplicate'
        daily = db.execute('SELECT requests,reserved FROM ai_daily WHERE day=?', (day,)).fetchone()
        count, spent = tuple(daily) if daily else (0, 0)
        per_user = db.execute('SELECT COUNT(*) FROM ai_requests WHERE user_id=? AND day=?', (user_id, day)).fetchone()[0]
        if count >= global_limit or per_user >= user_limit:
            return None, 'limit'
        from azella import ai_accounting
        if ai_accounting.check(db,day,reserve,budget,monthly_budget,thresholds):
            return None, 'budget'
        db.execute('INSERT INTO ai_daily(day,requests,reserved) VALUES(?,1,?) ON CONFLICT(day) DO UPDATE SET requests=requests+1,reserved=reserved+excluded.reserved', (day, reserve))
        ident = db.execute("INSERT INTO ai_requests(request_key,user_id,day,reserve,status) VALUES(?,?,?,?,'reserved')", (key, user_id, day, reserve)).lastrowid
        ai_accounting.snapshot(db,ident,day,reserve,input_price,output_price,group_id)
        return ident, None


def _finish(path, ident, answer):
    with catalog_storage.transaction(path) as db:
        if answer is None:
            db.execute("UPDATE ai_requests SET status='failed' WHERE id=?", (ident,))
        else:
            db.execute("UPDATE ai_requests SET status='completed',input_tokens=?,output_tokens=? WHERE id=?", (answer.input_tokens, answer.output_tokens, ident))
        from azella.ai_accounting import finish
        finish(db,ident,answer)
        # Conservative reservations are retained even after failure or missing usage.


async def call_ai(store, user_id, request_key, question, language='ru', api_key='', *, provider=None, style=None, local=False, group_id=None):
    # The Telegram UI is Russian-only; old stored/callback language values must
    # never make an external answer switch languages.
    from azella.modules import enabled
    if not await asyncio.to_thread(enabled,'ai',getattr(store,'path',None)):return AIResult(blocked='disabled')
    language='ru'
    if style is not None and getattr(style,'language','ru')!='ru':
        from dataclasses import replace
        style=replace(style,language='ru')
    if type(user_id) is not int or user_id <= 0 or not isinstance(request_key, str) or not 1 <= len(request_key) <= 200:
        return AIResult(blocked='invalid')
    if not isinstance(question, str) or not 1 <= len(question.strip()) <= 700:
        return AIResult(blocked='invalid')
    # `ai_paid_enabled` is retained as a compatibility alias for older
    # deployments. It is only an external-request gate; it does not describe
    # the provider's actual plan or billing state.
    external_enabled = await store.setting('ai_external_enabled', '')
    if external_enabled not in ('true', 'false'):
        external_enabled = await store.setting('ai_paid_enabled', 'false')
    if await store.setting('ai_enabled', 'false') != 'true' or (not local and external_enabled != 'true'):
        return AIResult(blocked='disabled')
    # Every real Gemini request, including media/document wrappers, uses the
    # same protected Core ledger. No direct-provider fallback on Core failure.
    from azella_core.ai_providers import GeminiProvider
    wrapped=getattr(provider,'provider',getattr(provider,'model',None))
    central=not local and (isinstance(provider,GeminiProvider) or isinstance(wrapped,GeminiProvider) or (provider is None and os.getenv('AI_PROVIDER','').lower()=='gemini'))
    if central:
        from azella_core.api.client import request,configured
        if not configured():return AIResult(blocked='unconfigured')
        payload={'user_id':str(user_id),'guild_id':str(group_id) if group_id else None,'request_id':hashlib.sha256(request_key.encode()).hexdigest(),'question':question}
        try:
            # Verify access and reserve in Core before any media download. A
            # prepare/complete pair keeps large input outside the reservation race.
            prepared=await request('/core/v1/ai/prepare',payload)
            if hasattr(provider,'core_payload'):
                try:payload.update(await provider.core_payload(question,style))
                except BaseException:
                    try:await asyncio.shield(request('/core/v1/ai/cancel',{**payload,'reservation_token':prepared['reservation_token']}))
                    except Exception:pass
                    raise
            payload['reservation_token']=prepared['reservation_token']
            value=await request('/core/v1/ai/ask',payload)
            return AIResult(text=value['text'])
        except PermissionError:return AIResult(blocked='access')
        except BlockingIOError:return AIResult(blocked='limit')
        except (ValueError,ConnectionError,httpx.HTTPError):return AIResult(blocked='provider_error')
    if not api_key and provider is None:
        return AIResult(blocked='unconfigured')
    try:
        budget = int(await store.setting('ai_daily_budget_microusd', '0'))
        monthly_budget = int(await store.setting('ai_monthly_budget_microusd','0'))
        thresholds = (int(await store.setting('ai_warning_low','50')),int(await store.setting('ai_warning_high','80')),100)
        input_price = int(await store.setting('ai_input_microusd_per_million', '0'))
        output_price = int(await store.setting('ai_output_microusd_per_million', '0'))
        user_limit = int(await store.setting('ai_user_daily_limit', '5'))
        global_limit = int(await store.setting('ai_global_daily_limit', '20'))
    except (ValueError, TypeError):
        return AIResult(blocked='unconfigured')
    if monthly_budget<0 or any(not 1<=t<=100 for t in thresholds):return AIResult(blocked='unconfigured')
    if not 1<=user_limit<=100 or not 1<=global_limit<=1000:
        return AIResult(blocked='unconfigured')
    if local:
        budget, input_price, output_price, monthly_budget = 1000000000, 0, 0, 0
    if not local and min(budget, input_price, output_price) <= 0:
        return AIResult(blocked='unconfigured')
    reserve = (4096 * input_price + 250 * output_price + 999999) // 1000000
    key = hashlib.sha256(request_key.encode()).hexdigest()
    day = datetime.now(timezone.utc).date().isoformat()
    from azella.modules import configuration_path
    quota_path,configured_scope=configuration_path(store.path)
    from azella.platform_access import AccessEngine, enabled as private_enabled
    if private_enabled():
        engine=AccessEngine(quota_path)
        try:
            await asyncio.to_thread(engine.initialize)
            if await asyncio.to_thread(engine.setting,'emergency_stop',False) or await asyncio.to_thread(engine.setting,'maintenance',False):return AIResult(blocked='access')
            decision=await asyncio.to_thread(engine.consume,user_id,'ask','ai:'+key,
                group_id=group_id if group_id is not None else configured_scope if configured_scope<0 else None,
                ai_requests=1,tokens_reserved=4346)
        except Exception:
            return AIResult(blocked='access')
        if not decision.allowed:return AIResult(blocked='duplicate' if decision.reason=='duplicate' else 'limit' if decision.reason.startswith('quota_') else 'access')
    ident, blocked = await asyncio.to_thread(_reserve, quota_path, user_id, key, day, reserve, budget,user_limit,global_limit,monthly_budget=monthly_budget,input_price=input_price,output_price=output_price,group_id=group_id,thresholds=thresholds)
    if blocked:
        return AIResult(blocked=blocked)
    try:
        async with asyncio.timeout(25):
            if provider is None:
                answer = await answer_question(question, api_key, language=language, with_usage=True)
            else:
                from azella_core.personality import Style
                answer = await provider.generate(question, style or Style(language=language))
        if answer is None or type(answer.input_tokens) is not int or type(answer.output_tokens) is not int or not 0<=answer.input_tokens<=4096 or not 0<=answer.output_tokens<=250:
            raise ValueError('Provider exceeded reservation')
    except asyncio.CancelledError:
        # Reservation survives cancellation and restart.
        raise
    except Exception as exc:
        await asyncio.to_thread(_finish, quota_path, ident, None)
        return AIResult(request_id=ident, blocked=_provider_block(exc))
    await asyncio.to_thread(_finish, quota_path, ident, answer)
    return AIResult(text=answer.text, request_id=ident)


def feedback(path, user_id, request_id, vote):
    if type(vote) is not int or vote not in (-1, 1):
        return False
    with catalog_storage.transaction(path) as db:
        return db.execute("UPDATE ai_requests SET feedback=? WHERE id=? AND user_id=? AND status='completed' AND feedback IS NULL", (vote, request_id, user_id)).rowcount == 1


def delete_user_data(path, user_id):
    with catalog_storage.transaction(path) as db:
        # Anonymize; retain request idempotency and budget totals.
        db.execute('UPDATE ai_requests SET user_id=NULL,feedback=NULL WHERE user_id=?', (user_id,))
