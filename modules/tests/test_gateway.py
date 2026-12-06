import asyncio
import json

import httpx
import pytest

from azella_modules.ai_gateway import (AllProvidersFailed, BudgetExceeded, ChatRequest, Gateway, Limits, Message, Price,
                                       RateLimited, ToolSpec, Unavailable, UsageLedger, from_config)
from azella_modules.ai_gateway.providers import ProviderConfig, build_provider
from azella_modules.ai_gateway.providers.scripted import ScriptedProvider
from azella_modules.common.db import Database


def req(text='hello', **kw):
    return ChatRequest([Message('system', 'be brief'), Message('user', text)], **kw)


def scripted(name, script=None, **opts):
    return ScriptedProvider(ProviderConfig(name, 'scripted', models=['m'], max_data_class=opts.pop('max_data_class', 'secret'),
                                           options=opts), script=script)


async def no_sleep(_):
    return None


def make(providers, routes=None, **kw):
    return Gateway({p.config.name: p for p in providers}, routes or {'default': [f'{p.config.name}:m' for p in providers]},
                   sleep=no_sleep, **kw)


# -- adapters against mocked HTTP --------------------------------------------------------

def mock_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_openai_adapter_tools_and_usage():
    seen = {}

    def handler(request):
        seen['url'] = str(request.url)
        seen['auth'] = request.headers['authorization']
        seen['body'] = json.loads(request.content)
        return httpx.Response(200, json={'choices': [{'message': {'content': None, 'tool_calls': [
            {'id': 'c1', 'type': 'function', 'function': {'name': 'time_now', 'arguments': '{"tz":"UTC"}'}}]}}],
            'usage': {'prompt_tokens': 12, 'completion_tokens': 3}})

    p = build_provider(ProviderConfig('openai', 'openai', api_key='sk-test'), mock_client(handler))
    r = await p.chat('gpt-x', req(tools=[ToolSpec('time_now', 'Current time', {'type': 'object', 'properties': {}})]))
    assert seen['url'] == 'https://api.openai.com/v1/chat/completions'
    assert seen['auth'] == 'Bearer sk-test'
    assert seen['body']['store'] is False and seen['body']['max_completion_tokens'] == 800
    assert seen['body']['tools'][0]['function']['name'] == 'time_now'
    assert r.tool_calls[0].name == 'time_now' and r.tool_calls[0].arguments == {'tz': 'UTC'}
    assert (r.usage.input_tokens, r.usage.output_tokens) == (12, 3)


async def test_azure_and_compatible_urls():
    urls = []

    def handler(request):
        urls.append((str(request.url), dict(request.headers)))
        return httpx.Response(200, json={'choices': [{'message': {'content': 'ok'}}], 'usage': {}})

    azure = build_provider(ProviderConfig('az', 'azure_openai', base_url='https://x.openai.azure.com', api_key='k'), mock_client(handler))
    await azure.chat('deploy1', req())
    assert urls[-1][0].startswith('https://x.openai.azure.com/openai/deployments/deploy1/chat/completions?api-version=')
    assert urls[-1][1]['api-key'] == 'k'
    for kind, base in [('groq', 'https://api.groq.com/openai/v1'), ('deepseek', 'https://api.deepseek.com/v1'),
                       ('mistral', 'https://api.mistral.ai/v1'), ('openrouter', 'https://openrouter.ai/api/v1'),
                       ('lmstudio', 'http://127.0.0.1:1234/v1'), ('llamacpp', 'http://127.0.0.1:8080/v1')]:
        p = build_provider(ProviderConfig(kind, kind, api_key='k'), mock_client(handler))
        assert (await p.chat('m', req())).text == 'ok'
        assert urls[-1][0] == base + '/chat/completions'


async def test_structured_output_parsed():
    def handler(request):
        body = json.loads(request.content)
        assert body['response_format']['type'] == 'json_schema'
        return httpx.Response(200, json={'choices': [{'message': {'content': '{"intent":"remind"}'}}], 'usage': {}})

    p = build_provider(ProviderConfig('o', 'openai', api_key='k'), mock_client(handler))
    r = await p.chat('m', req(response_schema={'type': 'object'}))
    assert r.structured == {'intent': 'remind'}


async def test_anthropic_adapter():
    def handler(request):
        body = json.loads(request.content)
        assert request.headers['x-api-key'] == 'ak' and body['system'] == 'be brief'
        assert body['messages'] == [{'role': 'user', 'content': [{'type': 'text', 'text': 'hello'}]}]
        return httpx.Response(200, json={'content': [{'type': 'text', 'text': 'Hi'},
                                                     {'type': 'tool_use', 'id': 't1', 'name': 'x', 'input': {'a': 1}}],
                                         'usage': {'input_tokens': 5, 'output_tokens': 2}})

    p = build_provider(ProviderConfig('anthropic', 'anthropic', api_key='ak'), mock_client(handler))
    r = await p.chat('claude-x', req())
    assert r.text == 'Hi' and r.tool_calls[0].arguments == {'a': 1} and r.usage.output_tokens == 2


async def test_gemini_adapter_and_embeddings():
    def handler(request):
        assert request.headers['x-goog-api-key'] == 'gk'
        if request.url.path.endswith(':batchEmbedContents'):
            return httpx.Response(200, json={'embeddings': [{'values': [0.1, 0.2]}]})
        body = json.loads(request.content)
        assert body['systemInstruction']['parts'][0]['text'] == 'be brief'
        return httpx.Response(200, json={'candidates': [{'content': {'parts': [{'text': 'Labdien'}]}}],
                                         'usageMetadata': {'promptTokenCount': 4, 'candidatesTokenCount': 1}})

    p = build_provider(ProviderConfig('gemini', 'gemini', api_key='gk'), mock_client(handler))
    r = await p.chat('gemini-x', req())
    assert r.text == 'Labdien' and r.usage.input_tokens == 4
    assert await p.embed('e', ['x']) == [[0.1, 0.2]]


async def test_ollama_adapter_stream():
    def handler(request):
        lines = [{'message': {'content': 'Hel'}}, {'message': {'content': 'lo'}},
                 {'done': True, 'prompt_eval_count': 3, 'eval_count': 2}]
        return httpx.Response(200, content='\n'.join(json.dumps(x) for x in lines).encode())

    p = build_provider(ProviderConfig('ollama', 'ollama'), mock_client(handler))
    chunks = [c async for c in p.stream('qwen3:8b', req())]
    assert ''.join(c.text for c in chunks) == 'Hello' and chunks[-1].done and chunks[-1].usage.output_tokens == 2


async def test_openai_stream_sse():
    def handler(request):
        events = [{'choices': [{'delta': {'content': 'A'}}]}, {'choices': [{'delta': {'content': 'B'}}]},
                  {'choices': [], 'usage': {'prompt_tokens': 1, 'completion_tokens': 2}}]
        body = ''.join(f'data: {json.dumps(e)}\n\n' for e in events) + 'data: [DONE]\n\n'
        return httpx.Response(200, content=body.encode(), headers={'content-type': 'text/event-stream'})

    p = build_provider(ProviderConfig('o', 'openai', api_key='k'), mock_client(handler))
    chunks = [c async for c in p.stream('m', req())]
    assert ''.join(c.text for c in chunks) == 'AB' and chunks[-1].usage.output_tokens == 2


async def test_http_errors_map_to_types():
    def handler(request):
        return httpx.Response(429, headers={'retry-after': '7'})

    p = build_provider(ProviderConfig('o', 'openai', api_key='k'), mock_client(handler))
    with pytest.raises(RateLimited) as err:
        await p.chat('m', req())
    assert err.value.retry_after == 7


# -- routing, fallback, limits -------------------------------------------------------------

async def test_fallback_to_backup_model_when_primary_down(tmp_path):
    primary, backup = scripted('primary'), scripted('backup')
    primary.fail_with = Unavailable('down')
    gw = make([primary, backup], ledger=UsageLedger(Database(tmp_path / 'u.db')), limits=Limits(retries=1))
    r = await gw.chat(req())
    assert r.provider == 'backup'
    assert len(primary.calls) == 2  # one retry before falling back
    assert any('primary' in a and 'Unavailable' in a for a in r.attempts)
    status = await gw.status()
    assert status['usage']['today']['requests'] == 1


async def test_rate_limit_puts_provider_on_cooldown():
    primary, backup = scripted('primary'), scripted('backup')
    primary.fail_with = RateLimited('slow down', retry_after=60)
    gw = make([primary, backup])
    assert (await gw.chat(req())).provider == 'backup'
    assert (await gw.chat(req())).provider == 'backup'
    assert len(primary.calls) == 1  # skipped while cooling down


async def test_all_unavailable_reports_retry_after():
    a = scripted('a')
    a.fail_with = RateLimited('x', retry_after=30)
    gw = make([a])
    with pytest.raises(AllProvidersFailed) as err:
        await gw.chat(req())
    assert err.value.retry_after == 30 and err.value.attempts


async def test_data_policy_blocks_cloud_for_sensitive():
    cloud = scripted('cloud', max_data_class='personal')
    local = scripted('local')
    gw = make([cloud, local])
    r = await gw.chat(req(data_class='sensitive'))
    assert r.provider == 'local' and not cloud.calls
    with pytest.raises(AllProvidersFailed):
        await make([cloud]).chat(req(data_class='secret'))


async def test_local_only_and_workspace_provider_restriction():
    cloud = build_provider(ProviderConfig('cloud', 'openai', api_key='k', max_data_class='secret'),
                           mock_client(lambda r: httpx.Response(200, json={'choices': [{'message': {'content': 'cloud'}}]})))
    local = scripted('local')
    gw = make([cloud, local])
    assert (await gw.chat(req(local_only=True))).provider == 'local'
    assert (await gw.chat(req(providers=['local']))).provider == 'local'
    assert (await gw.chat(req())).provider == 'cloud'


async def test_task_routing():
    a, b = scripted('a'), scripted('b')
    gw = make([a, b], routes={'default': ['a:m'], 'summarize': ['b:m']})
    assert (await gw.chat(req(task='summarize'))).provider == 'b'
    assert (await gw.chat(req(task='chat'))).provider == 'a'


async def test_budget_blocks_paid_but_allows_local(tmp_path):
    paid, local = scripted('paid'), scripted('local')
    ledger = UsageLedger(Database(tmp_path / 'u.db'))
    gw = make([paid, local], ledger=ledger, limits=Limits(daily_cost=0.001),
              pricing={'paid:m': Price(1000.0, 1000.0)})
    first = await gw.chat(req())
    assert first.provider == 'paid' and first.cost > 0.001
    second = await gw.chat(req())
    assert second.provider == 'local'
    with pytest.raises(BudgetExceeded):
        await make([paid], ledger=ledger, limits=Limits(daily_cost=0.001), pricing={'paid:m': Price(1000.0, 0)}).chat(req())


async def test_concurrency_limit_and_parallel_gather():
    active = {'now': 0, 'max': 0}

    class Slow(ScriptedProvider):
        async def chat(self, model, request):
            active['now'] += 1
            active['max'] = max(active['max'], active['now'])
            await asyncio.sleep(0.01)
            active['now'] -= 1
            return await super().chat(model, request)

    p = Slow(ProviderConfig('slow', 'scripted', concurrency=2, max_data_class='secret'))
    gw = make([p], limits=Limits(max_concurrency=8))
    results = await gw.gather([req(str(i)) for i in range(6)])
    assert all(not isinstance(r, Exception) for r in results)
    assert active['max'] == 2


async def test_gateway_stream_falls_back_before_first_chunk():
    bad, good = scripted('bad'), scripted('good')
    bad.fail_with = Unavailable('x')
    gw = make([bad, good])
    chunks = [c async for c in gw.stream(req('stream me'))]
    assert chunks[-1].done and 'stream me' in ''.join(c.text for c in chunks)


def test_from_config_env_discovery_and_file_config(tmp_path):
    gw = from_config({}, env={'OPENAI_API_KEY': 'sk-x', 'OPENAI_MODEL': 'gpt-x', 'OLLAMA_MODEL': 'qwen3:4b',
                              'GEMINI_API_KEY': 'g'})
    assert set(gw.providers) == {'openai', 'ollama'}  # gemini lacks a model, so it is not routed
    assert gw.routes['default'] == ['openai:gpt-x', 'ollama:qwen3:4b']
    assert gw.providers['ollama'].config.max_data_class == 'sensitive'
    gw = from_config({'providers': {'main': {'kind': 'anthropic', 'api_key_env': 'K', 'models': ['c'], 'concurrency': 1}},
                      'routes': {'default': ['main:c']}, 'limits': {'daily_cost': 2.5},
                      'pricing': {'main:c': {'input_per_mtok': 3, 'output_per_mtok': 15}}}, Database(tmp_path / 'x.db'),
                     env={'K': 'secret'})
    assert gw.providers['main'].config.api_key == 'secret' and gw.limits.daily_cost == 2.5
    assert 'secret' not in repr(gw.providers['main'].config)
    with pytest.raises(ValueError):
        from_config({'providers': {'x': {'kind': 'nope'}}})
