"""End-to-end: the bots' AutomationClient against the real API server."""
import pytest

from azella_automation.server import create_app
from conftest import FakeMail

client_mod = pytest.importorskip('azella_core.automation_client')


async def _setup(make_runtime, aiohttp_server, workspace, **kw):
    import httpx
    rt = make_runtime(**kw)
    _, token = rt.tokens.issue(f'service:telegram-{workspace}', {'assistant', 'tasks', 'approvals', 'memory', 'knowledge',
                                                                  'scheduler', 'models', 'integrations', 'delegate'}, workspace=workspace)
    server = await aiohttp_server(create_app(rt))
    settings = client_mod.AutomationSettings(str(server.make_url('')).rstrip('/'), token)
    return rt, client_mod.AutomationClient(settings, httpx.AsyncClient())


async def test_private_bot_owner_flow_with_approval(make_runtime, aiohttp_server):
    mail = FakeMail()
    rt, c = await _setup(make_runtime, aiohttp_server, 'personal', connectors={'mail': mail}, script=[
        {'tool': 'mail_send_draft', 'arguments': {'draft_id': 'd1', 'to': 'a@example.com', 'subject': 'Hi'}}, 'Sent it.'])
    owner = 'user:telegram:1'  # listed in AZELLA_OWNER_PRINCIPALS by the fixture
    status = await c.status(owner)
    assert status['principal']['owner'] is True
    task = await c.ask(owner, 'send draft d1', channel='telegram', wait=0)
    await rt.run_until_done(task['id'])
    view = await c.task(owner, task['id'])
    text = client_mod.format_task(view)
    assert 'Approval needed' in text and '/approve ' in text and 'a@example.com' in text
    pending = await c.approvals(owner)
    await c.decide(owner, pending[0]['id'], True, pending[0]['digest'])
    assert (await rt.run_until_done(task['id']))['result'] == 'Sent it.'
    assert client_mod.format_task(await c.task(owner, task['id'])) == 'Sent it.'
    mails = await c.mail(owner)
    assert mails[0]['subject'] == 'Contract renewal'
    await c.close()


async def test_public_bot_user_gets_only_own_scope(make_runtime, aiohttp_server):
    rt, c = await _setup(make_runtime, aiohttp_server, 'public')
    stranger = 'user:telegram:500'
    with pytest.raises(client_mod.AutomationError) as e:
        await c.status(stranger)
    assert e.value.status == 401
    rt.tokens.allow_user(stranger, workspace='public', scopes={'assistant', 'tasks', 'memory', 'scheduler'})
    await c.remember(stranger, 'Prefers short answers')
    assert [m['content'] for m in (await c.memory(stranger))['items']] == ['Prefers short answers']
    owner_via_public = await c.status('user:telegram:1')
    assert owner_via_public['principal']['owner'] is False  # public bot never unlocks the owner's data
    with pytest.raises(client_mod.AutomationError) as e:
        await c.mail(stranger)
    assert e.value.status == 403
    job = await c.remind(stranger, '+1s', 'Stretch')
    rt.db.execute('UPDATE jobs SET next_run=0 WHERE id=?', (job['id'],))
    await rt.scheduler.tick()
    pending = await c.relay_pending('telegram')
    assert [(n['user_id'], n['body']) for n in pending] == [(stranger, 'Stretch')]
    await c.relay_done('telegram', pending[0]['id'])
    assert await c.relay_pending('telegram') == []
    await c.close()


async def test_unreachable_service_is_reported(make_runtime):
    c = client_mod.AutomationClient(client_mod.AutomationSettings('http://127.0.0.1:9', 'azt_x', timeout=2))
    with pytest.raises(client_mod.AutomationError) as e:
        await c.status('user:telegram:1')
    assert e.value.status == 0
    await c.close()
