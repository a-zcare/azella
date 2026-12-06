from azella_automation.mcp import handle_request, register_approved_tool
from azella_automation.server import create_app
from azella_modules.security.auth import Principal
from conftest import OWNER, FakeMail


def _client_setup(make_runtime, **kw):
    rt = make_runtime(**kw)
    _, owner_token = rt.tokens.issue('owner', {'admin'}, workspace='personal', owner=True)
    _, bot_token = rt.tokens.issue('service:telegram-public', {'assistant', 'tasks', 'memory', 'knowledge', 'scheduler', 'delegate'},
                                   workspace='public')
    return rt, {'Authorization': f'Bearer {owner_token}'}, bot_token


async def test_api_requires_auth_and_sets_security_headers(make_runtime, aiohttp_client):
    rt, owner_h, _ = _client_setup(make_runtime)
    client = await aiohttp_client(create_app(rt))
    assert (await client.get('/healthz')).status == 200
    r = await client.get('/api/v1/status')
    assert r.status == 401
    r = await client.get('/api/v1/status', headers={'Authorization': 'Bearer azt_wrong'})
    assert r.status == 401
    r = await client.get('/api/v1/status', headers=owner_h)
    data = await r.json()
    assert r.status == 200 and data['principal']['owner'] is True and 'modules' in data
    assert r.headers['X-Content-Type-Options'] == 'nosniff' and 'default-src' in r.headers['Content-Security-Policy']
    r = await client.get('/', headers=owner_h)
    assert r.status == 200 and 'Azella' in await r.text()


async def test_api_assistant_approval_round_trip(make_runtime, aiohttp_client):
    mail = FakeMail()
    rt, owner_h, _ = _client_setup(make_runtime, connectors={'mail': mail}, script=[
        {'tool': 'mail_send_draft', 'arguments': {'draft_id': 'd1', 'to': 'a@example.com', 'subject': 'Hi'}}, 'Sent.'])
    client = await aiohttp_client(create_app(rt))
    r = await client.post('/api/v1/assistant', json={'message': 'send draft d1'}, headers=owner_h)
    assert r.status == 202
    task_id = (await r.json())['id']
    await rt.run_until_done(task_id)
    view = await (await client.get(f'/api/v1/tasks/{task_id}', headers=owner_h)).json()
    assert view['status'] == 'waiting_approval'
    approval = view['approvals'][0]
    r = await client.post(f'/api/v1/approvals/{approval["id"]}', json={'decision': 'approve', 'digest': 'x' * 64}, headers=owner_h)
    assert r.status == 403
    r = await client.post(f'/api/v1/approvals/{approval["id"]}', json={'decision': 'approve', 'digest': approval['digest']}, headers=owner_h)
    assert r.status == 200
    assert (await rt.run_until_done(task_id))['status'] == 'succeeded' and mail.sent == ['d1']
    audit = await (await client.get('/api/v1/audit/verify', headers=owner_h)).json()
    assert audit['ok'] is True


async def test_api_bot_delegation_and_isolation(make_runtime, aiohttp_client):
    rt, owner_h, bot_token = _client_setup(make_runtime)
    client = await aiohttp_client(create_app(rt))
    bot_h = {'Authorization': f'Bearer {bot_token}', 'X-Azella-On-Behalf-Of': 'user:telegram:42'}
    assert (await client.get('/api/v1/status', headers=bot_h)).status == 401  # not on the allowlist
    r = await client.post('/api/v1/security/allowlist', json={'principal': 'user:telegram:42', 'workspace': 'public',
                                                              'scopes': ['assistant', 'tasks', 'memory']}, headers=owner_h)
    assert r.status in (200, 201)
    me = await (await client.get('/api/v1/status', headers=bot_h)).json()
    assert me['principal'] == {'id': 'user:telegram:42', 'owner': False, 'workspace': 'public', 'scopes': ['assistant', 'memory', 'tasks']}
    assert 'modules' not in me
    for path in ('/api/v1/audit', '/api/v1/security/tokens', '/api/v1/backups', '/api/v1/mail'):
        assert (await client.get(path, headers=bot_h)).status == 403, path
    r = await client.post('/api/v1/memory', json={'content': 'I like green tea'}, headers=bot_h)
    assert r.status in (200, 201)
    await client.post('/api/v1/memory', json={'content': 'Owner bank is Swedbank'}, headers=owner_h)
    mine = await (await client.get('/api/v1/memory', headers=bot_h)).json()
    assert [m['content'] for m in mine['items']] == ['I like green tea']
    # the owner's own account through the *public* bot never gets owner rights
    r = await client.get('/api/v1/status', headers={**bot_h, 'X-Azella-On-Behalf-Of': 'user:telegram:1'})
    assert (await r.json())['principal']['owner'] is False and (await r.json())['principal']['workspace'] == 'public'
    # owner token cannot mint admin tokens over HTTP
    r = await client.post('/api/v1/security/tokens', json={'principal': 'x', 'scopes': ['admin']}, headers=owner_h)
    assert r.status == 403


async def test_api_scheduler_and_relay(make_runtime, aiohttp_client):
    rt, owner_h, bot_token = _client_setup(make_runtime)
    rt.tokens.allow_user('user:telegram:42', workspace='public', scopes={'assistant', 'tasks', 'scheduler'})
    client = await aiohttp_client(create_app(rt))
    bot_h = {'Authorization': f'Bearer {bot_token}', 'X-Azella-On-Behalf-Of': 'user:telegram:42'}
    r = await client.post('/api/v1/scheduler/jobs', json={'name': 'water', 'kind': 'once', 'spec': '+1s',
                                                          'action': {'type': 'reminder', 'text': 'Drink water'}}, headers=owner_h)
    assert r.status in (200, 201), await r.text()
    r = await client.post('/api/v1/scheduler/jobs', json={'name': 'cron', 'kind': 'cron', 'spec': 'bad cron',
                                                          'action': {'type': 'reminder', 'text': 'x'}}, headers=owner_h)
    assert r.status == 400
    r = await client.post('/api/v1/scheduler/jobs', json={'name': 'mine', 'kind': 'once', 'spec': '+1h',
                                                          'action': {'type': 'reminder', 'text': 'Mine'}}, headers=bot_h)
    assert r.status == 201
    r = await client.post('/api/v1/scheduler/jobs', json={'name': 'x', 'kind': 'once', 'spec': '+1h',
                                                          'action': {'type': 'workflow', 'name': 'backup'}}, headers=bot_h)
    assert r.status == 403
    assert [j['name'] for j in await (await client.get('/api/v1/scheduler/jobs', headers=bot_h)).json()] == ['mine']
    await rt.notifier.send('Reminder', 'Stretch', user='user:telegram:42')
    plain_bot = {'Authorization': f'Bearer {bot_token}'}
    pending = await (await client.get('/api/v1/relay/telegram', headers=plain_bot)).json()
    assert [n['body'] for n in pending] == ['Stretch']
    assert (await client.post(f'/api/v1/relay/telegram/{pending[0]["id"]}', headers=plain_bot)).status == 200
    assert await (await client.get('/api/v1/relay/telegram', headers=plain_bot)).json() == []


async def test_mcp_lists_and_calls_tools_with_approval(make_runtime):
    rt = make_runtime()
    register_approved_tool(rt)
    init = await handle_request(rt, OWNER, {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}})
    assert init['result']['serverInfo']['name'] == 'azella'
    listed = await handle_request(rt, OWNER, {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
    names = {t['name'] for t in listed['result']['tools']}
    assert {'memory_save', 'files_write', 'time_now'} <= names
    ok = await handle_request(rt, OWNER, {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                                          'params': {'name': 'memory_save', 'arguments': {'content': 'MCP fact'}}})
    assert not ok['result'].get('isError')
    gated = await handle_request(rt, OWNER, {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
                                             'params': {'name': 'files_write', 'arguments': {'path': 'mcp.txt', 'content': 'hi'}}})
    assert gated['result']['isError'] and 'Approval required' in gated['result']['content'][0]['text']
    approval = rt.approvals.list('pending')[0]
    rt.decide_approval(approval['id'], OWNER, True)
    done = await handle_request(rt, OWNER, {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call',
                                            'params': {'name': 'azella_approved', 'arguments': {'approval_id': approval['id']}}})
    assert not done['result'].get('isError') and (make_runtime.docs / 'mcp.txt').read_text() == 'hi'
    stranger = Principal('user:discord:5', frozenset({'assistant'}), 'public')
    listed = await handle_request(rt, stranger, {'jsonrpc': '2.0', 'id': 6, 'method': 'tools/list'})
    assert 'files_write' not in {t['name'] for t in listed['result']['tools']}
    assert await handle_request(rt, OWNER, {'jsonrpc': '2.0', 'method': 'notifications/initialized'}) is None
