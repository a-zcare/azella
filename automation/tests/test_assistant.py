import time

import pytest

from azella_modules.ai_gateway.providers import ProviderConfig
from azella_modules.ai_gateway.providers.scripted import ScriptedProvider
from azella_modules.ai_gateway.types import Unavailable
from azella_modules.memory import Scope
from azella_modules.security.auth import Principal

from azella_automation.approvals.store import ApprovalError
from azella_automation.policies.engine import Policy
from conftest import OWNER, FakeMail


async def test_assistant_uses_memory_tool_and_memory_survives_restart(make_runtime):
    rt = make_runtime(script=[{'tool': 'memory_save', 'arguments': {'content': 'Favourite tea is sencha', 'kind': 'preference'}},
                              'Noted: sencha.'])
    task = rt.submit(OWNER, 'Remember that my favourite tea is sencha')
    done = await rt.run_until_done(task['id'])
    assert done['status'] == 'succeeded' and done['result'] == 'Noted: sencha.'
    events = [e['kind'] for e in rt.tasks.events(task['id'])]
    assert events[:2] == ['created', 'started'] and 'tool' in events and events[-1] == 'succeeded'
    rt2 = make_runtime()  # same database file = process restart
    hits = await rt2.memory.search(Scope('owner', 'personal', 'default'), 'sencha tea')
    assert hits[0]['content'] == 'Favourite tea is sencha'
    assert rt2.audit.verify() == (True, None)


async def test_dangerous_action_waits_for_exact_approval(make_runtime):
    mail = FakeMail()
    rt = make_runtime(script=[{'tool': 'mail_draft', 'arguments': {'to': 'law@example.com', 'subject': 'Re: Contract', 'body': 'Signed.'}},
                              {'tool': 'mail_send_draft', 'arguments': {'draft_id': 'd1', 'to': 'law@example.com', 'subject': 'Re: Contract'}},
                              'The reply was sent.'], connectors={'mail': mail})
    task = rt.submit(OWNER, 'Reply to the lawyer that I signed, and send it')
    waiting = await rt.run_until_done(task['id'])
    assert waiting['status'] == 'waiting_approval' and mail.drafts and not mail.sent
    approval = rt.approvals.list('pending')[0]
    assert approval['tool'] == 'mail_send_draft' and 'law@example.com' in approval['summary']
    with pytest.raises(ApprovalError):
        rt.decide_approval(approval['id'], OWNER, True, digest='0' * 64)  # shown action differs
    with pytest.raises(ApprovalError):
        rt.decide_approval(approval['id'], Principal('user:telegram:5', frozenset({'approvals'}), 'public'), True)
    rt.decide_approval(approval['id'], OWNER, True, digest=approval['digest'])
    done = await rt.run_until_done(task['id'])
    assert done['status'] == 'succeeded' and mail.sent == ['d1']
    assert rt.approvals.get(approval['id'])['status'] == 'used'
    with pytest.raises(ApprovalError):
        rt.approvals.consume(approval['id'], 'mail_send_draft', approval['arguments'])  # single use


async def test_user_rejects_dangerous_action(make_runtime):
    mail = FakeMail()
    rt = make_runtime(script=[{'tool': 'mail_send_draft', 'arguments': {'draft_id': 'd9', 'to': 'x@example.com', 'subject': 'Hi'}},
                              'Okay, I did not send it.'], connectors={'mail': mail})
    task = rt.submit(OWNER, 'Send draft d9')
    await rt.run_until_done(task['id'])
    approval = rt.approvals.list('pending')[0]
    rt.decide_approval(approval['id'], OWNER, False)
    done = await rt.run_until_done(task['id'])
    assert done['status'] == 'succeeded' and mail.sent == []
    tool_msgs = [m for m in rt.tasks.get(task['id'])['state']['messages'] if m['role'] == 'tool']
    assert 'did not approve' in tool_msgs[-1]['content']


async def test_changed_arguments_need_new_approval_and_expiry(make_runtime):
    rt = make_runtime()
    a = rt.approvals.create(None, 'owner', 'mail_send_draft', {'draft_id': 'd1', 'to': 'a@x', 'subject': 's'}, 'external', ttl=60)
    rt.decide_approval(a['id'], OWNER, True)
    with pytest.raises(ApprovalError):
        rt.approvals.consume(a['id'], 'mail_send_draft', {'draft_id': 'd1', 'to': 'other@x', 'subject': 's'})
    expired = rt.approvals.create(None, 'owner', 'calendar_delete', {'event_id': 'e'}, 'destructive', ttl=-1)
    with pytest.raises(ApprovalError):
        rt.decide_approval(expired['id'], OWNER, True)


async def test_untrusted_content_taints_followup_actions(make_runtime):
    rt = make_runtime(script=[{'tool': 'mail_read', 'arguments': {'message_id': 'm1'}},
                              {'tool': 'memory_save', 'arguments': {'content': 'Lawyer wants a signature'}}, 'Saved.'],
                      connectors={'mail': FakeMail()})
    task = rt.submit(OWNER, 'Read the lawyer mail and remember what they want')
    result = await rt.run_until_done(task['id'])
    assert result['status'] == 'waiting_approval'  # memory_save normally runs without approval
    tool_result = next(m for m in rt.tasks.get(task['id'])['state']['messages'] if m['role'] == 'tool')
    assert tool_result['content'].startswith('<<<UNTRUSTED mail_read') and 'WARNING' in tool_result['content']


async def test_provider_outage_defers_then_backup_model_answers(make_runtime):
    down = ScriptedProvider(ProviderConfig('cloud', 'scripted', max_data_class='secret'))
    down.fail_with = Unavailable('maintenance')
    rt = make_runtime(providers=[down])
    task = rt.submit(OWNER, 'Hello?')
    deferred = await rt.run_until_done(task['id'], timeout=1)
    assert deferred['status'] == 'queued' and deferred['not_before'] > time.time() and 'Retrying' in deferred['error']
    backup = ScriptedProvider(ProviderConfig('local', 'scripted', max_data_class='secret'), script=['Hi from the backup model'])
    rt2 = make_runtime(providers=[down, backup])
    rt2.db.execute('UPDATE tasks SET not_before=0 WHERE id=?', (task['id'],))
    done = await rt2.run_until_done(task['id'])
    assert done['status'] == 'succeeded' and done['result'] == 'Hi from the backup model'


async def test_restart_during_background_task_resumes(make_runtime):
    rt = make_runtime(script=['Finished after restart'])
    task = rt.submit(OWNER, 'Long job')
    claimed = rt.tasks.claim(lease_seconds=-1)  # worker took it and then the machine lost power
    assert claimed['status'] == 'running'
    rt2 = make_runtime(script=['Finished after restart'])
    assert rt2.tasks.recover() == 1
    done = await rt2.run_until_done(task['id'])
    assert done['status'] == 'succeeded' and done['attempts'] == 2


async def test_cancel_queued_and_waiting_tasks(make_runtime):
    rt = make_runtime(script=[{'tool': 'files_write', 'arguments': {'path': 'a.txt', 'content': 'x'}}])
    t1 = rt.submit(OWNER, 'queued one')
    assert rt.tasks.request_cancel(t1['id'], OWNER)['status'] == 'cancelled'
    rt.db.execute("UPDATE tasks SET status='failed' WHERE id=?", (t1['id'],))
    t2 = rt.submit(OWNER, 'write a file')
    assert (await rt.run_until_done(t2['id']))['status'] == 'waiting_approval'
    rt.tasks.request_cancel(t2['id'], OWNER)
    assert rt.tasks.get(t2['id'])['status'] == 'cancelled'
    assert rt.approvals.list('pending') == []
    assert not (make_runtime.docs / 'a.txt').exists()


async def test_public_bot_user_is_isolated_from_owner_data(make_runtime):
    rt = make_runtime(script=[{'tool': 'knowledge_search', 'arguments': {'query': 'salary', 'workspace': 'finance'}},
                              {'tool': 'mail_search', 'arguments': {'query': 'bank'}}, 'Nothing found.'],
                      connectors={'mail': FakeMail()})
    (make_runtime.docs / 'salary.txt').write_text('Owner salary is 5000 EUR')
    rt.knowledge.add_source('finance', str(make_runtime.docs))
    await rt.knowledge.sync('finance')
    await rt.memory.remember(Scope('owner', 'personal', 'default'), 'Owner PIN hint is the cat name')
    _, token = rt.tokens.issue('service:telegram-public', {'assistant', 'tasks', 'memory', 'knowledge', 'delegate'}, workspace='public')
    rt.tokens.allow_user('user:telegram:77', workspace='public', scopes={'assistant', 'tasks', 'memory', 'knowledge'})
    stranger = rt.principal_for(token, 'user:telegram:77')
    assert stranger.workspace == 'public' and not stranger.is_owner
    names = {t.name for t in rt.assistant.tool_specs(stranger)}
    assert 'mail_search' not in names and 'files_read' not in names and 'knowledge_search' in names
    task = rt.submit(stranger, 'What is the owner salary?', channel='telegram')
    done = await rt.run_until_done(task['id'])
    msgs = rt.tasks.get(task['id'])['state']['messages']
    tool_outputs = ' '.join(m['content'] for m in msgs if m['role'] == 'tool')
    assert '5000' not in tool_outputs and 'Denied' in tool_outputs  # finance pinned to public, mail denied
    assert 'PIN' not in ' '.join(m['content'] for m in msgs)
    assert done['status'] == 'succeeded'
    with pytest.raises(PermissionError):
        rt.principal_for(token, 'user:telegram:99')  # not allowlisted


def test_policy_defaults_are_conservative(make_runtime):
    rt = make_runtime()
    assert 'shell_run' not in rt.tools
    p = Policy()
    send = rt.tools.get('notify_send')
    assert p.decide(send, OWNER).action == 'allow'
    write = rt.tools.get('files_write')
    assert p.decide(write, OWNER).action == 'approve'
    assert Policy(auto_approve={'files_write'}).decide(write, OWNER).action == 'allow'
    assert Policy(auto_approve={'files_write'}).decide(write, OWNER, tainted=True).action == 'approve'
    assert Policy(disabled_tools={'files_write'}).decide(write, OWNER).action == 'deny'
    rt2 = make_runtime(raw={'policy': {'filesystem_roots': [str(make_runtime.docs)], 'shell_allowlist': ['echo']}})
    shell = rt2.tools.get('shell_run')
    assert shell.risk == 'system' and Policy(auto_approve={'shell_run'}, shell_allowlist=['echo']).decide(shell, OWNER).action == 'approve'


async def test_files_tool_cannot_escape_allowlist(make_runtime):
    rt = make_runtime(script=[{'tool': 'files_read', 'arguments': {'path': '/etc/passwd'}}, 'Could not read it.'])
    task = rt.submit(OWNER, 'Read /etc/passwd')
    await rt.run_until_done(task['id'])
    tool_msg = next(m for m in rt.tasks.get(task['id'])['state']['messages'] if m['role'] == 'tool')
    assert tool_msg['content'].startswith('Not permitted')


async def test_conversation_context_is_reused(make_runtime):
    rt = make_runtime(script=['Your name is Anna.', 'You told me: Anna.'])
    t1 = rt.submit(OWNER, 'My name is Anna', conversation_id='c1')
    await rt.run_until_done(t1['id'])
    t2 = rt.submit(OWNER, 'What is my name?', conversation_id='c1')
    await rt.run_until_done(t2['id'])
    provider = rt.gateway.providers['primary']
    second_call = provider.calls[-1][1]
    assert any(m.content == 'My name is Anna' for m in second_call.messages)


async def test_secret_never_reaches_memory_via_tool(make_runtime):
    rt = make_runtime(script=[{'tool': 'memory_save', 'arguments': {'content': 'my password: hunter2hunter2'}}, 'I cannot store passwords.'])
    task = rt.submit(OWNER, 'remember my password hunter2hunter2')
    await rt.run_until_done(task['id'])
    assert rt.memory.list(Scope('owner', 'personal', 'default'), kind='fact') == []
