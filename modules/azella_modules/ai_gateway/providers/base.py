"""Shared HTTP plumbing for provider adapters."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from collections.abc import AsyncIterator

import httpx

from azella_modules.ai_gateway.types import (AuthFailed, BadRequest, ChatRequest, ChatResponse, NotSupported,
                                             ProviderError, RateLimited, StreamChunk, Unavailable)

MAX_BODY = 4 * 1024 * 1024


@dataclass
class ProviderConfig:
    name: str                       # instance name used in routing, e.g. "openai", "home-ollama"
    kind: str                       # adapter kind, e.g. "openai", "anthropic", "gemini", "ollama"
    base_url: str = ''
    api_key: str = field(default='', repr=False)
    models: list[str] = field(default_factory=list)
    max_data_class: str = 'personal'
    concurrency: int = 2
    timeout: float = 60.0
    extra_headers: dict[str, str] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    local: bool = False             # runs on hardware the owner controls


def raise_for_status(response: httpx.Response) -> None:
    code = response.status_code
    if code < 400:
        return
    if code == 429:
        retry = response.headers.get('retry-after')
        try:
            delay = float(retry) if retry else None
        except ValueError:
            delay = None
        raise RateLimited('HTTP 429 from provider', delay)
    if code in (401, 403):
        raise AuthFailed(f'HTTP {code}: check the API key and model permissions')
    if code in (400, 404, 409, 413, 422):
        raise BadRequest(f'HTTP {code}: request rejected by provider')
    raise Unavailable(f'HTTP {code}: provider unavailable')


async def post_json(client: httpx.AsyncClient, url: str, payload: dict, headers: dict, timeout: float) -> dict:
    try:
        response = await client.post(url, json=payload, headers=headers, timeout=timeout)
    except httpx.TimeoutException as exc:
        raise Unavailable('Provider timed out') from exc
    except httpx.TransportError as exc:
        raise Unavailable(f'Provider unreachable: {type(exc).__name__}') from exc
    raise_for_status(response)
    if len(response.content) > MAX_BODY:
        raise Unavailable('Provider response too large')
    try:
        return response.json()
    except ValueError as exc:
        raise Unavailable('Provider returned invalid JSON') from exc


async def sse_lines(client: httpx.AsyncClient, url: str, payload: dict, headers: dict, timeout: float) -> AsyncIterator[str]:
    try:
        async with client.stream('POST', url, json=payload, headers=headers, timeout=timeout) as response:
            if response.status_code >= 400:
                await response.aread()
                raise_for_status(response)
            async for line in response.aiter_lines():
                line = line.strip()
                if line.startswith('data:'):
                    data = line[5:].strip()
                    if data and data != '[DONE]':
                        yield data
                elif line.startswith('{'):
                    yield line  # NDJSON (Ollama)
    except httpx.TimeoutException as exc:
        raise Unavailable('Provider timed out') from exc
    except httpx.TransportError as exc:
        raise Unavailable(f'Provider unreachable: {type(exc).__name__}') from exc


def parse_structured(text: str) -> Any:
    text = text.strip()
    if text.startswith('```'):
        text = text.strip('`')
        text = text[text.find('\n') + 1:] if '\n' in text else text
    try:
        return json.loads(text)
    except ValueError as exc:
        raise BadRequest('Model did not return valid JSON for structured output') from exc


class Provider:
    """Adapter interface. Subclasses implement chat; others are optional."""

    def __init__(self, config: ProviderConfig, client: httpx.AsyncClient | None = None):
        self.config = config
        self._client = client

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(follow_redirects=False, trust_env=False)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def chat(self, model: str, request: ChatRequest) -> ChatResponse:
        raise NotImplementedError

    async def stream(self, model: str, request: ChatRequest) -> AsyncIterator[StreamChunk]:
        response = await self.chat(model, request)
        yield StreamChunk(text=response.text, done=True, usage=response.usage, provider=self.config.name, model=model)

    async def embed(self, model: str, texts: list[str]) -> list[list[float]]:
        raise NotSupported(f'{self.config.kind} does not support embeddings')

    async def transcribe(self, model: str, audio: bytes, mime: str, language: str | None = None) -> str:
        raise NotSupported(f'{self.config.kind} does not support speech-to-text')

    async def speak(self, model: str, text: str, voice: str, fmt: str = 'mp3') -> bytes:
        raise NotSupported(f'{self.config.kind} does not support text-to-speech')

    async def health(self) -> bool:
        return True


__all__ = ['Provider', 'ProviderConfig', 'ProviderError', 'post_json', 'sse_lines', 'raise_for_status', 'parse_structured']
