"""Stateless provider transport for the standalone /ask command."""

import asyncio
import json
from dataclasses import dataclass, field

import httpx

from .ai_providers import validate_ollama_url
from .errors import CoreError


@dataclass(frozen=True)
class StandaloneSettings:
    owner_id: int = field(repr=False)
    provider: str
    model: str
    api_key: str = field(repr=False)
    ollama_url: str = 'http://127.0.0.1:11434'

    def __post_init__(self):
        if self.provider == 'ollama':
            validate_ollama_url(self.ollama_url)


class StandaloneClient:
    def __init__(self, settings: StandaloneSettings, client=None):
        self.settings = settings
        self.client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(30, connect=5),
            follow_redirects=False,
            trust_env=False,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
        )

    async def close(self):
        await self.client.aclose()

    async def ask(self, question):
        payload = {
            'model': self.settings.model,
            'messages': [{'role': 'user', 'content': question}],
            'stream': False,
        }
        openai = self.settings.provider == 'openai'
        headers = {}
        if openai:
            url = 'https://api.openai.com/v1/chat/completions'
            headers['Authorization'] = 'Bearer ' + self.settings.api_key
            payload['max_completion_tokens'] = 1000
        else:
            url = self.settings.ollama_url.rstrip('/') + '/api/chat'
            payload['options'] = {'num_predict': 1000}

        try:
            async with asyncio.timeout(45), self.client.stream(
                'POST', url, headers=headers, json=payload
            ) as response:
                if response.status_code != 200:
                    raise CoreError(response.status_code)
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    body.extend(chunk)
                    if len(body) > 262144:
                        raise CoreError(502)
            result = json.loads(body)
            message = result['choices'][0]['message'] if openai else result['message']
            answer = message['content']
            if not isinstance(answer, str) or not answer.strip():
                raise CoreError(502)
            return answer
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, IndexError, TypeError):
            raise CoreError(503) from None
