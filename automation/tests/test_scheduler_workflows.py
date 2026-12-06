import datetime as dt
import time

import pytest

from azella_automation.scheduler.engine import Cron, CronError, JobStore, Scheduler, next_run, parse_when
from conftest import OWNER

UTC = dt.UTC


def test_cron_parsing_and_next_runs():
    c = Cron.parse('0 8 * * *')
    t = c.next_after(dt.datetime(2026, 12, 6, 7, 59, tzinfo=UTC), 'UTC')
    assert t == dt.datetime(2026, 12, 6, 8, 0, tzinfo=UTC)
    assert c.next_after(t, 'UTC') == dt.datetime(2026, 12, 7, 8, 0, tzinfo=UTC)
    riga = Cron.parse('30 9 * * mon-fri').next_after(dt.datetime(2026, 12, 5, 12, tzinfo=UTC), 'Europe/Riga')  # Saturday
    assert riga == dt.datetime(2026, 12, 7, 7, 30, tzinfo=UTC)  # Monday 09:30 EET
    assert Cron.parse('*/15 * * * *').next_after(dt.datetime(2026, 1, 1, 0, 7, tzinfo=UTC)).minute == 15
    # day-of-month OR day-of-week (standard cron)
    either = Cron.parse('0 0 13 * fri')
    hits = []
    t = dt.datetime(2027, 8, 1, tzinfo=UTC)
    for _ in range(4):
        t = either.next_after(t)
        hits.append(t.day)
    assert hits == [6, 13, 20, 27]
    assert Cron.parse('@monthly').next_after(dt.datetime(2026, 12, 6, tzinfo=UTC)) == dt.datetime(2027, 1, 1, tzinfo=UTC)
    for bad in ['* * *', '61 * * * *', '* * * * 9', 'a b c d e']:
        with pytest.raises(CronError):
            Cron.parse(bad)


def test_cron_dst_gap_skips_missing_time():
    # 2027-03-28 03:30 does not exist in Europe/Riga (clocks jump 03:00 → 04:00)
    t = Cron.parse('30 3 * * *').next_after(dt.datetime(2027, 3, 27, 12, tzinfo=UTC), 'Europe/Riga')
    assert t.astimezone(dt.timezone(dt.timedelta(hours=3))).date() == dt.date(2027, 3, 29)


def test_parse_when_and_intervals():
    assert abs(parse_when('+2h') - (time.time() + 7200)) < 2
    assert parse_when('2027-01-15T09:00', 'Europe/Riga') == dt.datetime(2027, 1, 15, 7, tzinfo=UTC).timestamp()
    with pytest.raises(ValueError):
        next_run('interval', '30', 'UTC', 0)


async def test_scheduler_runs_persists_and_prevents_double_execution(make_runtime):
    rt = make_runtime()
    job = rt.jobs.create('owner', 'personal', 'Call the bank', 'once', '+1s', {'type': 'reminder', 'text': 'Call the bank'})
    rt.db.execute('UPDATE jobs SET next_run=? WHERE id=?', (time.time() - 1, job['id']))
    other = JobStore(rt.db)
    first, second = rt.jobs.claim_due(worker='a'), other.claim_due(worker='b')
    assert [j['id'] for j in first] == [job['id']] and second == []  # lease protects the slot
    rt.db.execute('UPDATE jobs SET lease_until=NULL WHERE id=?', (job['id'],))
    rt2 = make_runtime()  # restart: schedule is read from the database
    ran = await rt2.scheduler.tick()
    assert ran == 1
    after = rt2.jobs.get(job['id'])
    assert after['enabled'] == 0 and after['next_run'] is None and after['last_status'] == 'ok'
    assert rt2.jobs.runs(job['id'])[0]['status'] == 'ok'
    assert rt2.notifier.inbox()[0]['body'] == 'Call the bank'
    assert await rt2.scheduler.tick() == 0


async def test_failed_job_retries_with_backoff_then_continues(make_runtime):
    rt = make_runtime()
    calls = []

    async def flaky(job):
        calls.append(job['id'])
        raise RuntimeError('site down')

    sched = Scheduler(rt.jobs, flaky)
    job = rt.jobs.create('owner', 'personal', 'check', 'interval', '3600', {'type': 'builtin', 'name': 'memory_cleanup'}, max_retries=1)
    rt.db.execute('UPDATE jobs SET next_run=? WHERE id=?', (time.time() - 1, job['id']))
    await sched.tick()
    j = rt.jobs.get(job['id'])
    assert j['retries'] == 1 and 50 < j['next_run'] - time.time() < 70 and j['last_status'] == 'failed'
    rt.db.execute('UPDATE jobs SET next_run=? WHERE id=?', (time.time() - 1, job['id']))
    await sched.tick()
    j = rt.jobs.get(job['id'])
    assert j['retries'] == 0 and 3500 < j['next_run'] - time.time() < 3700  # gave up, back on schedule
    assert [r['status'] for r in rt.jobs.runs(job['id'])] == ['failed', 'failed']


async def test_assistant_job_creates_task_and_crash_marks_run_interrupted(make_runtime):
    rt = make_runtime(script=['Here is your schedule.'])
    job = rt.jobs.create('owner', 'personal', 'Morning', 'cron', '0 8 * * *', {'type': 'assistant', 'prompt': 'Send my schedule'})
    rt.jobs.run_now(job['id'])
    await rt.scheduler.tick()
    task_id = rt.tasks.list('owner')[0]['id']
    assert (await rt.run_until_done(task_id))['result'] == 'Here is your schedule.'
    run_id = rt.jobs.start_run(job['id'])
    assert rt.jobs.recover() == 1 and rt.jobs.runs(job['id'])[0]['status'] == 'interrupted'
    assert run_id


async def test_non_owner_cannot_schedule_tool_or_workflow(make_runtime):
    rt = make_runtime()
    job = rt.jobs.create('user:telegram:9', 'public', 'x', 'once', '+1s', {'type': 'workflow', 'name': 'backup'})
    with pytest.raises(PermissionError):
        await rt.run_job(job)
    reminder = rt.jobs.create('user:telegram:9', 'public', 'r', 'once', '+1s', {'type': 'reminder', 'text': 'stretch'})
    await rt.run_job(reminder)
    pending = rt.notifier.relay_pending('user:telegram:')
    assert pending[0]['body'] == 'stretch'  # relayed by the bot to that user, not sent to the owner
    assert rt.notifier.inbox('user:telegram:9')[0]['delivery'] == {}


async def test_web_check_job_notifies_on_change(make_runtime):
    class FakeWeb:
        kind = 'web'
        n = 0

        async def check(self, url, contains=None):
            self.n += 1
            return {'url': url, 'changed': self.n > 1, 'diff': '+new filing deadline', 'condition_met': None}

    rt = make_runtime(connectors={'web': FakeWeb()})
    rt.web = rt.connectors['web']
    from azella_automation.tools.registry import ToolRegistry
    from azella_automation.tools.builtin import register_builtin
    rt.tools = ToolRegistry()
    register_builtin(rt.tools, rt)
    job = rt.jobs.create('owner', 'personal', 'Court page', 'interval', '3600',
                         {'type': 'tool', 'tool': 'web_check', 'args': {'url': 'https://court.example/case'}, 'notify': 'on_change'})
    await rt.run_job(rt.jobs.get(job['id']))
    assert rt.notifier.inbox() == []
    await rt.run_job(rt.jobs.get(job['id']))
    assert rt.notifier.inbox()[0]['body'] == '+new filing deadline'


async def test_daily_briefing_and_weekly_report(make_runtime):
    class FakeCalendar:
        kind = 'fake'

        async def list_events(self, start, end, limit=100):
            from azella_integrations.calendar import Event
            return [Event('1', 'Dentist', start.replace(hour=10), start.replace(hour=11)),
                    Event('2', 'Call', start.replace(hour=10, minute=30), start.replace(hour=11, minute=30))]

    rt = make_runtime(script=['Today: dentist at 10, overlaps with a call.'], connectors={'calendar': FakeCalendar()})
    from azella_automation.tools.registry import ToolRegistry
    from azella_automation.tools.builtin import register_builtin
    rt.tools = ToolRegistry()
    register_builtin(rt.tools, rt)
    result = await rt.workflows.run('daily_briefing', 'owner')
    assert 'Calendar' in result['sections'] and 'overlaps' in result['briefing']
    t = rt.submit(OWNER, 'x')
    rt.tasks.set_status(t['id'], 'succeeded', result='done')
    report = await rt.workflows.run('weekly_report', 'owner')
    assert report['tasks'] == 1


async def test_backup_workflow_creates_verifiable_archive(make_runtime):
    rt = make_runtime()
    await rt.memory.remember(__import__('azella_modules.memory', fromlist=['Scope']).Scope('owner', 'personal', 'default'), 'Back me up')
    result = await rt.workflows.run('backup', 'owner')
    from azella_cli.backup import verify_backup
    from pathlib import Path
    manifest = verify_backup(Path(result['backup']))
    assert any(name.endswith('automation.db') for name in manifest['files'])
