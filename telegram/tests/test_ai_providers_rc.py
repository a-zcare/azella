"""Network-free provider contract tests against the installed official SDK types."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from google import genai
from google.genai import types

from azella_core.ai_providers import GeminiProvider, OllamaProvider
from azella_core.personality import Style


def gemini_client(monkeypatch, response=None, error=None):
    generate = AsyncMock(return_value=response, side_effect=error)
    client = SimpleNamespace(aio=SimpleNamespace(
        models=SimpleNamespace(generate_content=generate), aclose=AsyncMock()), close=Mock())
    constructor = Mock(return_value=client)
    monkeypatch.setattr(genai, 'Client', constructor)
    return client, constructor


def test_gemini_official_sdk_config_usage_and_cleanup(monkeypatch):
    response = types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(parts=[types.Part(text='Answer')]))],
        usage_metadata=types.UsageMetadata(prompt_token_count=12, total_token_count=20))
    client, constructor = gemini_client(monkeypatch, response)
    answer = asyncio.run(GeminiProvider('synthetic-key', 'synthetic-model', 2).generate('Hi', Style()))
    assert (answer.text, answer.input_tokens, answer.output_tokens) == ('Answer', 12, 8)
    options = constructor.call_args.kwargs['http_options']
    assert options.timeout == 2000 and options.retry_options.attempts == 1
    request = client.aio.models.generate_content.call_args.kwargs
    assert request['contents'] == 'Hi' and request['model'] == 'synthetic-model'
    assert request['config'].tools == []
    assert request['config'].automatic_function_calling.disable is True
    assert request['config'].max_output_tokens == 250
    client.aio.aclose.assert_awaited_once()
    client.close.assert_called_once()


@pytest.mark.parametrize('response', [
    SimpleNamespace(text='Answer', usage_metadata=None),
    SimpleNamespace(text='Answer', usage_metadata=SimpleNamespace(prompt_token_count=2, total_token_count=1)),
    SimpleNamespace(text=None, usage_metadata=SimpleNamespace(prompt_token_count=2, total_token_count=3)),
])
def test_gemini_rejects_missing_usage_and_blocked_responses(monkeypatch, response):
    client, _ = gemini_client(monkeypatch, response)
    with pytest.raises(ValueError):
        asyncio.run(GeminiProvider('key', 'model').generate('Hi', Style()))
    client.aio.aclose.assert_awaited_once()
    client.close.assert_called_once()


def test_gemini_cleanup_on_provider_failure_and_cleanup_failure(monkeypatch):
    client, _ = gemini_client(monkeypatch, error=RuntimeError('upstream unavailable'))
    with pytest.raises(RuntimeError, match='upstream unavailable'):
        asyncio.run(GeminiProvider('key', 'model').generate('Hi', Style()))
    client.aio.aclose.assert_awaited_once()
    client.aio.aclose.side_effect = RuntimeError('close failed')
    with pytest.raises(RuntimeError, match='upstream unavailable'):
        asyncio.run(GeminiProvider('key', 'model').generate('Hi', Style()))
    assert client.close.call_count == 2


def test_gemini_wall_clock_timeout_closes_client(monkeypatch):
    client, _ = gemini_client(monkeypatch)
    async def delayed(**kwargs):
        await asyncio.sleep(1)
    client.aio.models.generate_content.side_effect = delayed
    with pytest.raises(TimeoutError):
        asyncio.run(GeminiProvider('key', 'model', .01).generate('Hi', Style()))
    client.aio.aclose.assert_awaited_once()
    client.close.assert_called_once()


def ollama_transport(monkeypatch, payload, delay=False):
    captured = {}
    class Response:
        def raise_for_status(self):
            pass
        async def aiter_bytes(self):
            if delay:
                await asyncio.sleep(1)
            yield json.dumps(payload).encode()
    class Stream:
        async def __aenter__(self):
            return Response()
        async def __aexit__(self, *args):
            captured['stream_closed'] = True
    class Client:
        def __init__(self, **kwargs):
            captured.update(kwargs)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            captured['client_closed'] = True
        def stream(self, method, url, **kwargs):
            captured.update(method=method, url=url, **kwargs)
            return Stream()
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    return captured


def test_ollama_bounded_request_schema(monkeypatch):
    captured = ollama_transport(monkeypatch, {'message': {'content': 'Hello'}, 'prompt_eval_count': 4, 'eval_count': 2})
    answer = asyncio.run(OllamaProvider('model').generate('Hi', Style()))
    assert answer.text == 'Hello' and answer.output_tokens == 2
    assert captured['trust_env'] is False and captured['follow_redirects'] is False
    assert captured['json']['stream'] is False
    assert captured['json']['options']['num_predict'] == 250
    assert captured['json']['messages'][1] == {'role': 'user', 'content': 'Hi'}
    assert captured['client_closed'] and captured['stream_closed']


def test_ollama_total_deadline_and_cleanup(monkeypatch):
    captured = ollama_transport(monkeypatch, {}, delay=True)
    with pytest.raises(TimeoutError):
        asyncio.run(OllamaProvider('model', timeout=.01).generate('Hi', Style()))
    assert captured['client_closed'] and captured['stream_closed']


@pytest.mark.parametrize('timeout', [0, -1, float('inf'), float('nan')])
def test_providers_reject_unbounded_timeout(timeout):
    with pytest.raises(ValueError):
        GeminiProvider('key', 'model', timeout)
    with pytest.raises(ValueError):
        OllamaProvider('model', timeout=timeout)


@pytest.mark.parametrize('payload', [[], {}, {'message': []}, {'message': {'content': 'Hello'}},
    {'message': {'content': 'Hello'}, 'prompt_eval_count': True, 'eval_count': 2},
    {'message': {'content': 'Hello'}, 'prompt_eval_count': 2, 'eval_count': -1}])
def test_ollama_rejects_invalid_schema_and_usage(monkeypatch, payload):
    captured = ollama_transport(monkeypatch, payload)
    with pytest.raises(ValueError):
        asyncio.run(OllamaProvider('model').generate('Hi', Style()))
    assert captured['client_closed'] and captured['stream_closed']
