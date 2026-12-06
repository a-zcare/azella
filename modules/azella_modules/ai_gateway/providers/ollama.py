"""Ollama native API adapter (local models, tools, structured output, embeddings)."""
from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator

import httpx

from azella_modules.ai_gateway.providers.base import Provider, parse_structured, post_json, sse_lines
from azella_modules.ai_gateway.types import ChatRequest, ChatResponse, StreamChunk, ToolCall, Usage


class OllamaProvider(Provider):
    @property
    def base(self) -> str:
        return (self.config.base_url or 'http://127.0.0.1:11434').rstrip('/')

    def payload(self, model: str, request: ChatRequest, stream: bool) -> dict:
        messages = []
        for m in request.messages:
            item: dict = {'role': m.role, 'content': m.content}
            if m.images:
                item['images'] = [base64.b64encode(data).decode() for _, data in m.images]
            if m.tool_calls:
                item['tool_calls'] = [{'function': {'name': c.name, 'arguments': c.arguments}} for c in m.tool_calls]
            messages.append(item)
        body: dict = {'model': model, 'messages': messages, 'stream': stream,
                      'options': {'num_predict': request.max_tokens,
                                  'num_ctx': int(self.config.options.get('num_ctx', 8192))}}
        if request.temperature is not None:
            body['options']['temperature'] = request.temperature
        if self.config.options.get('keep_alive') is not None:
            body['keep_alive'] = self.config.options['keep_alive']
        if request.tools:
            body['tools'] = [{'type': 'function', 'function': {'name': t.name, 'description': t.description,
                                                               'parameters': t.parameters}} for t in request.tools]
        if request.response_schema is not None:
            body['format'] = request.response_schema
        return body

    async def chat(self, model: str, request: ChatRequest) -> ChatResponse:
        data = await post_json(self.client, f'{self.base}/api/chat', self.payload(model, request, False), {},
                               request.timeout or self.config.timeout)
        msg = data.get('message') or {}
        calls = [ToolCall(f'call_{i}', c['function']['name'], c['function'].get('arguments') or {})
                 for i, c in enumerate(msg.get('tool_calls') or [])]
        response = ChatResponse(text=msg.get('content') or '', provider=self.config.name, model=model, tool_calls=calls,
                                usage=Usage(int(data.get('prompt_eval_count') or 0), int(data.get('eval_count') or 0)))
        if request.response_schema is not None and not calls:
            response.structured = parse_structured(response.text)
        return response

    async def stream(self, model: str, request: ChatRequest) -> AsyncIterator[StreamChunk]:
        usage = Usage()
        async for line in sse_lines(self.client, f'{self.base}/api/chat', self.payload(model, request, True), {},
                                    request.timeout or self.config.timeout):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            text = (event.get('message') or {}).get('content')
            if text:
                yield StreamChunk(text=text, provider=self.config.name, model=model)
            if event.get('done'):
                usage = Usage(int(event.get('prompt_eval_count') or 0), int(event.get('eval_count') or 0))
        yield StreamChunk(done=True, usage=usage, provider=self.config.name, model=model)

    async def embed(self, model: str, texts: list[str]) -> list[list[float]]:
        data = await post_json(self.client, f'{self.base}/api/embed', {'model': model, 'input': texts}, {}, self.config.timeout)
        return data['embeddings']

    async def health(self) -> bool:
        try:
            return (await self.client.get(f'{self.base}/api/tags', timeout=5)).status_code == 200
        except httpx.HTTPError:
            return False
