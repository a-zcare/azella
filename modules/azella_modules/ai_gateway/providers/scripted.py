"""Offline provider for tests, demos and CI. It never contacts a network.

``echo`` mode answers with a fixed prefix plus the last user message. A list of
scripted responses can be supplied to simulate tool calls. It is reported as
``scripted`` in the UI so it is never mistaken for a real model.
"""
from __future__ import annotations

import hashlib
import math

from azella_modules.ai_gateway.providers.base import Provider
from azella_modules.ai_gateway.types import ChatRequest, ChatResponse, ToolCall, Unavailable, Usage


class ScriptedProvider(Provider):
    def __init__(self, config, client=None, script: list | None = None):
        super().__init__(config, client)
        self.script = list(script or config.options.get('script', []))
        self.fail_with: Exception | None = None
        self.calls: list[tuple[str, ChatRequest]] = []

    async def chat(self, model: str, request: ChatRequest) -> ChatResponse:
        self.calls.append((model, request))
        if self.fail_with is not None:
            raise self.fail_with
        if self.config.options.get('down'):
            raise Unavailable('Scripted provider is configured as down')
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
            if isinstance(step, dict) and 'tool' in step:
                return ChatResponse('', self.config.name, model, Usage(10, 5),
                                    [ToolCall(step.get('id', f'call_{len(self.calls)}'), step['tool'], step.get('arguments', {}))])
            text = step if isinstance(step, str) else str(step.get('text', ''))
            response = ChatResponse(text, self.config.name, model, Usage(10, max(1, len(text) // 4)))
            if request.response_schema is not None:
                import json
                response.structured = json.loads(text)
            return response
        last = next((m.content for m in reversed(request.messages) if m.role == 'user'), '')
        return ChatResponse(f'[offline] {last[:500]}', self.config.name, model, Usage(len(last) // 4 + 1, 8))

    async def embed(self, model: str, texts: list[str]) -> list[list[float]]:
        """Deterministic bag-of-words hashing embedding (64 dims) for offline semantic search."""
        out = []
        for text in texts:
            vec = [0.0] * 64
            for word in text.lower().split():
                word = ''.join(c for c in word if c.isalnum())
                if word:
                    vec[int(hashlib.md5(word.encode(), usedforsecurity=False).hexdigest(), 16) % 64] += 1.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out
