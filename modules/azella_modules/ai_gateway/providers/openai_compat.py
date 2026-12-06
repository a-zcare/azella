"""OpenAI Chat Completions and every API that follows it.

Covers OpenAI, Azure OpenAI, OpenRouter, DeepSeek, Groq, Mistral, LM Studio,
llama.cpp server and custom OpenAI-compatible endpoints.
"""
from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator

import httpx

from azella_modules.ai_gateway.providers.base import Provider, parse_structured, post_json, raise_for_status, sse_lines
from azella_modules.ai_gateway.types import (BadRequest, ChatRequest, ChatResponse, StreamChunk, ToolCall, Unavailable,
                                             Usage)

PRESETS = {
    'openai': ('https://api.openai.com/v1', False),
    'openrouter': ('https://openrouter.ai/api/v1', False),
    'deepseek': ('https://api.deepseek.com/v1', False),
    'groq': ('https://api.groq.com/openai/v1', False),
    'mistral': ('https://api.mistral.ai/v1', False),
    'lmstudio': ('http://127.0.0.1:1234/v1', True),
    'llamacpp': ('http://127.0.0.1:8080/v1', True),
    'openai_compatible': ('', False),
    'azure_openai': ('', False),
}


def to_openai_messages(request: ChatRequest) -> list[dict]:
    out = []
    for m in request.messages:
        if m.role == 'tool':
            out.append({'role': 'tool', 'tool_call_id': m.tool_call_id, 'content': m.content})
            continue
        item: dict = {'role': m.role}
        if m.images:
            parts = [{'type': 'text', 'text': m.content}] if m.content else []
            for mime, data in m.images:
                parts.append({'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{base64.b64encode(data).decode()}'}})
            item['content'] = parts
        else:
            item['content'] = m.content
        if m.tool_calls:
            item['tool_calls'] = [{'id': c.id, 'type': 'function',
                                   'function': {'name': c.name, 'arguments': json.dumps(c.arguments)}} for c in m.tool_calls]
        out.append(item)
    return out


class OpenAICompatibleProvider(Provider):
    @property
    def base_url(self) -> str:
        base = self.config.base_url or PRESETS.get(self.config.kind, ('', False))[0]
        if not base:
            raise BadRequest(f'Provider {self.config.name}: base_url is required')
        return base.rstrip('/')

    def headers(self) -> dict:
        h = dict(self.config.extra_headers)
        if self.config.api_key:
            if self.config.kind == 'azure_openai':
                h['api-key'] = self.config.api_key
            else:
                h['Authorization'] = f'Bearer {self.config.api_key}'
        if self.config.kind == 'openrouter':
            h.setdefault('X-Title', 'Azella')
        return h

    def url(self, model: str, path: str) -> str:
        if self.config.kind == 'azure_openai':
            version = self.config.options.get('api_version', '2024-10-21')
            return f'{self.base_url}/openai/deployments/{model}/{path}?api-version={version}'
        return f'{self.base_url}/{path}'

    def payload(self, model: str, request: ChatRequest, stream: bool = False) -> dict:
        body: dict = {'messages': to_openai_messages(request)}
        if self.config.kind != 'azure_openai':
            body['model'] = model
        field = self.config.options.get('max_tokens_field',
                                        'max_completion_tokens' if self.config.kind in ('openai', 'azure_openai') else 'max_tokens')
        body[field] = request.max_tokens
        if request.temperature is not None:
            body['temperature'] = request.temperature
        if self.config.kind == 'openai':
            body['store'] = False
        if request.tools:
            body['tools'] = [{'type': 'function', 'function': {'name': t.name, 'description': t.description,
                                                               'parameters': t.parameters}} for t in request.tools]
        if request.response_schema is not None:
            if self.config.options.get('json_schema', True):
                body['response_format'] = {'type': 'json_schema', 'json_schema': {
                    'name': 'azella_output', 'schema': request.response_schema, 'strict': False}}
            else:
                body['response_format'] = {'type': 'json_object'}
        if stream:
            body['stream'] = True
            if self.config.options.get('stream_usage', True):
                body['stream_options'] = {'include_usage': True}
        return body

    async def chat(self, model: str, request: ChatRequest) -> ChatResponse:
        data = await post_json(self.client, self.url(model, 'chat/completions'), self.payload(model, request),
                               self.headers(), request.timeout or self.config.timeout)
        try:
            choice = data['choices'][0]['message']
        except (KeyError, IndexError, TypeError) as exc:
            raise Unavailable('Unexpected provider response shape') from exc
        calls = []
        for c in choice.get('tool_calls') or []:
            try:
                args = json.loads(c['function'].get('arguments') or '{}')
            except ValueError:
                args = {'_invalid_json': c['function'].get('arguments', '')}
            calls.append(ToolCall(c.get('id', ''), c['function']['name'], args))
        usage = data.get('usage') or {}
        text = choice.get('content') or ''
        response = ChatResponse(text=text, provider=self.config.name, model=model, tool_calls=calls,
                                usage=Usage(int(usage.get('prompt_tokens') or 0), int(usage.get('completion_tokens') or 0)))
        if request.response_schema is not None and not calls:
            response.structured = parse_structured(text)
        return response

    async def stream(self, model: str, request: ChatRequest) -> AsyncIterator[StreamChunk]:
        usage = None
        async for data in sse_lines(self.client, self.url(model, 'chat/completions'), self.payload(model, request, True),
                                    self.headers(), request.timeout or self.config.timeout):
            try:
                event = json.loads(data)
            except ValueError:
                continue
            if event.get('usage'):
                u = event['usage']
                usage = Usage(int(u.get('prompt_tokens') or 0), int(u.get('completion_tokens') or 0))
            for choice in event.get('choices') or []:
                delta = (choice.get('delta') or {}).get('content')
                if delta:
                    yield StreamChunk(text=delta, provider=self.config.name, model=model)
        yield StreamChunk(done=True, usage=usage or Usage(), provider=self.config.name, model=model)

    async def embed(self, model: str, texts: list[str]) -> list[list[float]]:
        body = {'input': texts}
        if self.config.kind != 'azure_openai':
            body['model'] = model
        data = await post_json(self.client, self.url(model, 'embeddings'), body, self.headers(), self.config.timeout)
        return [item['embedding'] for item in sorted(data['data'], key=lambda d: d.get('index', 0))]

    async def transcribe(self, model: str, audio: bytes, mime: str, language: str | None = None) -> str:
        files = {'file': ('audio' + _ext(mime), audio, mime)}
        form = {'model': model}
        if language:
            form['language'] = language
        try:
            response = await self.client.post(self.url(model, 'audio/transcriptions'), headers=self.headers(),
                                              data=form, files=files, timeout=self.config.timeout)
        except httpx.TransportError as exc:
            raise Unavailable('Speech provider unreachable') from exc
        raise_for_status(response)
        return response.json().get('text', '')

    async def speak(self, model: str, text: str, voice: str, fmt: str = 'mp3') -> bytes:
        try:
            response = await self.client.post(self.url(model, 'audio/speech'), headers=self.headers(), timeout=self.config.timeout,
                                              json={'model': model, 'input': text, 'voice': voice, 'response_format': fmt})
        except httpx.TransportError as exc:
            raise Unavailable('Speech provider unreachable') from exc
        raise_for_status(response)
        return response.content

    async def health(self) -> bool:
        if self.config.kind == 'azure_openai':
            return True
        try:
            response = await self.client.get(f'{self.base_url}/models', headers=self.headers(), timeout=10)
            return response.status_code < 400
        except httpx.HTTPError:
            return False


def _ext(mime: str) -> str:
    return {'audio/ogg': '.ogg', 'audio/mpeg': '.mp3', 'audio/wav': '.wav', 'audio/x-wav': '.wav',
            'audio/webm': '.webm', 'audio/mp4': '.m4a', 'audio/flac': '.flac'}.get(mime, '.bin')
