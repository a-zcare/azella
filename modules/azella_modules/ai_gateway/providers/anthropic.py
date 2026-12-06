"""Anthropic Messages API adapter (tool use, vision, streaming)."""
from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator

from azella_modules.ai_gateway.providers.base import Provider, parse_structured, post_json, sse_lines
from azella_modules.ai_gateway.types import BadRequest, ChatRequest, ChatResponse, StreamChunk, ToolCall, Usage

API = 'https://api.anthropic.com/v1'
VERSION = '2023-06-01'


def to_anthropic(request: ChatRequest) -> tuple[str, list[dict]]:
    system = '\n\n'.join(m.content for m in request.messages if m.role == 'system')
    if request.response_schema is not None:
        system += ('\n\nReply with a single JSON value that matches this JSON Schema and nothing else:\n'
                   + json.dumps(request.response_schema))
    messages: list[dict] = []
    for m in request.messages:
        if m.role == 'system':
            continue
        if m.role == 'tool':
            block = {'type': 'tool_result', 'tool_use_id': m.tool_call_id, 'content': m.content}
            if messages and messages[-1]['role'] == 'user' and isinstance(messages[-1]['content'], list):
                messages[-1]['content'].append(block)
            else:
                messages.append({'role': 'user', 'content': [block]})
            continue
        content: list[dict] = []
        for mime, data in m.images:
            content.append({'type': 'image', 'source': {'type': 'base64', 'media_type': mime,
                                                        'data': base64.b64encode(data).decode()}})
        if m.content:
            content.append({'type': 'text', 'text': m.content})
        for c in m.tool_calls:
            content.append({'type': 'tool_use', 'id': c.id, 'name': c.name, 'input': c.arguments})
        messages.append({'role': m.role, 'content': content or [{'type': 'text', 'text': ''}]})
    return system.strip(), messages


class AnthropicProvider(Provider):
    def headers(self) -> dict:
        if not self.config.api_key:
            raise BadRequest(f'Provider {self.config.name}: api_key is required')
        return {'x-api-key': self.config.api_key, 'anthropic-version': VERSION, **self.config.extra_headers}

    def payload(self, model: str, request: ChatRequest, stream: bool = False) -> dict:
        system, messages = to_anthropic(request)
        body: dict = {'model': model, 'max_tokens': request.max_tokens, 'messages': messages}
        if system:
            body['system'] = system
        if request.temperature is not None:
            body['temperature'] = request.temperature
        if request.tools:
            body['tools'] = [{'name': t.name, 'description': t.description, 'input_schema': t.parameters} for t in request.tools]
        if stream:
            body['stream'] = True
        return body

    @property
    def base(self) -> str:
        return (self.config.base_url or API).rstrip('/')

    async def chat(self, model: str, request: ChatRequest) -> ChatResponse:
        data = await post_json(self.client, f'{self.base}/messages', self.payload(model, request), self.headers(),
                               request.timeout or self.config.timeout)
        text, calls = '', []
        for block in data.get('content') or []:
            if block.get('type') == 'text':
                text += block.get('text', '')
            elif block.get('type') == 'tool_use':
                calls.append(ToolCall(block['id'], block['name'], block.get('input') or {}))
        u = data.get('usage') or {}
        response = ChatResponse(text=text, provider=self.config.name, model=model, tool_calls=calls,
                                usage=Usage(int(u.get('input_tokens') or 0), int(u.get('output_tokens') or 0)))
        if request.response_schema is not None and not calls:
            response.structured = parse_structured(text)
        return response

    async def stream(self, model: str, request: ChatRequest) -> AsyncIterator[StreamChunk]:
        usage = Usage()
        async for data in sse_lines(self.client, f'{self.base}/messages', self.payload(model, request, True), self.headers(),
                                    request.timeout or self.config.timeout):
            try:
                event = json.loads(data)
            except ValueError:
                continue
            kind = event.get('type')
            if kind == 'message_start':
                usage.input_tokens = int((event.get('message', {}).get('usage') or {}).get('input_tokens') or 0)
            elif kind == 'content_block_delta' and event.get('delta', {}).get('type') == 'text_delta':
                yield StreamChunk(text=event['delta'].get('text', ''), provider=self.config.name, model=model)
            elif kind == 'message_delta':
                usage.output_tokens = int((event.get('usage') or {}).get('output_tokens') or 0)
        yield StreamChunk(done=True, usage=usage, provider=self.config.name, model=model)
