"""Built-in tools. Each is registered only when its module/connector is available."""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import shlex
import shutil
from zoneinfo import ZoneInfo

from azella_modules.memory import KINDS, Scope

from azella_automation.tools.registry import Tool, ToolContext, ToolRegistry, b, i, obj, s


def _scope(ctx: ToolContext) -> Scope:
    return Scope(ctx.principal.id, ctx.workspace, ctx.runtime.settings.instance_id)


def _parse_dt(value: str, tz: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=ZoneInfo(tz))


def register_builtin(reg: ToolRegistry, rt) -> None:
    tz = rt.settings.timezone

    reg.register(Tool('time_now', 'Current date and time in the owner time zone.', obj(),
                      lambda ctx, a: dt.datetime.now(ZoneInfo(tz)).isoformat(), owner_only=False))

    def tasks_list(ctx, a):
        return [{k: t[k] for k in ('id', 'title', 'status', 'created_at')} for t in
                rt.tasks.list(principal=ctx.principal.id, status=a.get('status'), limit=a.get('limit', 10))]
    reg.register(Tool('tasks_list', 'List my recent assistant tasks and their status.',
                      obj(status=s('Filter by status', enum=['queued', 'running', 'waiting_approval', 'succeeded', 'failed', 'cancelled']),
                          limit=i('Max items', minimum=1, maximum=50)), tasks_list, scope='tasks', owner_only=False))

    # -- memory ----------------------------------------------------------------
    if rt.memory is not None:
        async def memory_search(ctx, a):
            return await rt.memory.search(_scope(ctx), a['query'], a.get('limit', 5))
        reg.register(Tool('memory_search', 'Search long-term memory about the user (facts, preferences, projects).',
                          obj(['query'], query=s('What to look for'), limit=i('Max results', minimum=1, maximum=20)),
                          memory_search, scope='memory', owner_only=False))

        async def memory_save(ctx, a):
            m = await rt.memory.remember(_scope(ctx), a['content'], a.get('kind', 'fact'), tags=a.get('tags', []),
                                         source=f'task:{ctx.task_id}', confirmed=a.get('confirmed', False))
            return {'saved': m['id'], 'kind': m['kind']}
        reg.register(Tool('memory_save', 'Save a fact, preference or note the user wants remembered. Never store passwords or keys.',
                          obj(['content'], content=s('What to remember', maxLength=4000),
                              kind=s('Memory type', enum=list(KINDS)), tags={'type': 'array', 'items': s('tag')},
                              confirmed=b('The user explicitly confirmed this fact')),
                          memory_save, risk='write', scope='memory', owner_only=False))

        def memory_forget(ctx, a):
            return {'deleted': rt.memory.delete(_scope(ctx), a['memory_id'])}
        reg.register(Tool('memory_forget', 'Delete one memory by id.', obj(['memory_id'], memory_id=s('Memory id')),
                          memory_forget, risk='write', scope='memory', approval=True))

    # -- knowledge -----------------------------------------------------------
    if rt.knowledge is not None:
        def ws_for(ctx, requested):
            if not ctx.principal.is_owner:
                return ctx.workspace  # non-owners are pinned to their workspace (e.g. public)
            return requested or ctx.workspace

        async def knowledge_search(ctx, a):
            hits = await rt.knowledge.search(ws_for(ctx, a.get('workspace')), a['query'], a.get('limit', 5))
            return [{'title': h['title'], 'file': h['ref'], 'page': h['page'], 'text': h['text'][:1500]} for h in hits]
        reg.register(Tool('knowledge_search', 'Search indexed documents. Returns passages with file and page for citation.',
                          obj(['query'], query=s('Search text'), workspace=s('Knowledge workspace, e.g. personal, legal, finance'),
                              limit=i('Max passages', minimum=1, maximum=12)),
                          knowledge_search, scope='knowledge', owner_only=False, untrusted_output=True))

        async def knowledge_ask(ctx, a):
            return await rt.knowledge.ask(ws_for(ctx, a.get('workspace')), a['question'], rt.gateway, ctx.principal.id)
        reg.register(Tool('knowledge_ask', 'Answer a question from indexed documents with numbered citations.',
                          obj(['question'], question=s('Question'), workspace=s('Knowledge workspace')),
                          knowledge_ask, scope='knowledge', owner_only=False, untrusted_output=True))

        async def knowledge_sync(ctx, a):
            return await rt.knowledge.sync(a.get('workspace'))
        reg.register(Tool('knowledge_sync', 'Re-scan document folders and update the index.',
                          obj(workspace=s('Workspace (all when omitted)')), knowledge_sync, risk='write', scope='knowledge'))

    # -- scheduler & reminders -------------------------------------------------
    def schedule_create(ctx, a):
        action = {'type': a['action_type']}
        if a['action_type'] == 'assistant':
            action['prompt'] = a.get('prompt') or a['name']
        elif a['action_type'] == 'reminder':
            action['text'] = a.get('prompt') or a['name']
        elif a['action_type'] == 'workflow':
            action['name'] = a.get('workflow', '')
        job = rt.jobs.create(ctx.principal.id, ctx.workspace, a['name'], a['kind'], a['spec'], action,
                             a.get('timezone') or tz)
        return {'job_id': job['id'], 'next_run': _fmt_ts(job['next_run'], job['timezone'])}
    reg.register(Tool('schedule_create',
                      'Create a scheduled job. kind=cron uses 5-field cron (e.g. "0 8 * * *" = every day 08:00); '
                      'kind=interval uses seconds; kind=once uses an ISO time or "+30m". action_type assistant runs the prompt '
                      'as a new assistant task (it can use tools); reminder sends the text as a notification; '
                      'workflow runs a named workflow such as daily_briefing or weekly_report.',
                      obj(['name', 'kind', 'spec', 'action_type'], name=s('Short name'), kind=s('Schedule type', enum=['once', 'interval', 'cron']),
                          spec=s('Cron expression, seconds, or time'), timezone=s('IANA time zone'),
                          action_type=s('What runs', enum=['assistant', 'reminder', 'workflow']),
                          prompt=s('Assistant prompt or reminder text'), workflow=s('Workflow name')),
                      schedule_create, risk='write', scope='scheduler'))

    def reminder_create(ctx, a):
        job = rt.jobs.create(ctx.principal.id, ctx.workspace, 'Reminder: ' + a['text'][:60], 'once', a['when'],
                             {'type': 'reminder', 'text': a['text']}, a.get('timezone') or tz, max_retries=5)
        return {'reminder_id': job['id'], 'at': _fmt_ts(job['next_run'], job['timezone'])}
    reg.register(Tool('reminder_create', 'Remind the user at a time (ISO datetime in the owner time zone, or relative like +2h).',
                      obj(['text', 'when'], text=s('Reminder text', maxLength=500), when=s('When'), timezone=s('IANA time zone')),
                      reminder_create, risk='write', scope='scheduler', owner_only=False))

    def schedule_list(ctx, a):
        return [{'id': j['id'], 'name': j['name'], 'kind': j['kind'], 'spec': j['spec'], 'enabled': bool(j['enabled']),
                 'next_run': _fmt_ts(j['next_run'], j['timezone']), 'last_status': j['last_status']}
                for j in rt.jobs.list(ctx.principal.id)]
    reg.register(Tool('schedule_list', 'List scheduled jobs and reminders.', obj(), schedule_list, scope='scheduler'))

    def schedule_cancel(ctx, a):
        job = rt.jobs.get(a['job_id'])
        if not job or job['principal'] != ctx.principal.id:
            raise PermissionError('No such job')
        return {'cancelled': rt.jobs.delete(a['job_id'])}
    reg.register(Tool('schedule_cancel', 'Cancel a scheduled job or reminder.', obj(['job_id'], job_id=s('Job id')),
                      schedule_cancel, risk='write', scope='scheduler'))

    async def notify_send(ctx, a):
        return await rt.notifier.send(a['title'], a.get('body', ''), user=ctx.principal.id, source=f'task:{ctx.task_id}')
    reg.register(Tool('notify_send', "Send a notification to the owner's own configured channels.",
                      obj(['title'], title=s('Title', maxLength=200), body=s('Body', maxLength=3500)),
                      notify_send, risk='write', scope='notifications'))

    reg.register(Tool('workflow_run', 'Run a named workflow (daily_briefing, weekly_report, backup, knowledge_sync or one from config).',
                      obj(['name'], name=s('Workflow name')),
                      lambda ctx, a: rt.workflows.run(a['name'], ctx.principal.id), risk='write', scope='scheduler'))

    # -- web -------------------------------------------------------------------
    if rt.web is not None:
        async def web_check(ctx, a):
            return await rt.web.check(a['url'], a.get('contains'))
        reg.register(Tool('web_check', 'Fetch a public web page or feed and report whether it changed since the last check. '
                                       'Does not log in or bypass CAPTCHAs.',
                          obj(['url'], url=s('http(s) URL'), contains=s('Optional text whose presence should be reported')),
                          web_check, untrusted_output=True))

    # -- files -----------------------------------------------------------------
    fs = rt.connectors.get('filesystem')
    if fs is not None:
        reg.register(Tool('files_list', 'List files in the allowed folders.', obj(path=s('Folder'), pattern=s('Glob, e.g. *.pdf')),
                          lambda ctx, a: fs.list(a.get('path', '.'), a.get('pattern', '*'))))
        reg.register(Tool('files_read', 'Read a text file from the allowed folders.', obj(['path'], path=s('File path')),
                          lambda ctx, a: fs.read_text(a['path']), untrusted_output=True))
        reg.register(Tool('files_write', 'Create or overwrite a text file in the allowed folders.',
                          obj(['path', 'content'], path=s('File path'), content=s('Text', maxLength=200000), overwrite=b('Replace existing')),
                          lambda ctx, a: fs.write_text(a['path'], a['content'], a.get('overwrite', False)), risk='write', approval=True))
        reg.register(Tool('files_move', 'Move or rename a file inside the allowed folders.',
                          obj(['source', 'destination'], source=s('From'), destination=s('To')),
                          lambda ctx, a: fs.move(a['source'], a['destination']), risk='write', approval=True))
        if fs.trash_dir is not None:
            reg.register(Tool('files_trash', 'Move a file to the Azella trash folder (recoverable).', obj(['path'], path=s('File')),
                              lambda ctx, a: fs.trash(a['path']), risk='destructive'))

    # -- mail ------------------------------------------------------------------
    mail = rt.connectors.get('mail')
    if mail is not None:
        async def mail_search(ctx, a):
            from azella_integrations.mail import classify
            found = await mail.search(a.get('query', ''), a.get('limit', 10))
            return [{'id': m.id, 'from': m.sender, 'subject': m.subject, 'date': m.date, 'snippet': m.snippet,
                     'unread': m.unread, 'class': classify(m), 'attachments': len(m.attachments)} for m in found]
        reg.register(Tool('mail_search', f'Search the mailbox ({mail.kind}). Gmail syntax works for Gmail.',
                          obj(query=s('Search query'), limit=i('Max messages', minimum=1, maximum=50)),
                          mail_search, scope='integrations', untrusted_output=True))

        async def mail_read(ctx, a):
            m = await mail.get(a['message_id'])
            return {'id': m.id, 'from': m.sender, 'to': m.to, 'subject': m.subject, 'date': m.date, 'body': m.body[:8000],
                    'attachments': m.attachments}
        reg.register(Tool('mail_read', 'Read one e-mail with its attachments list.', obj(['message_id'], message_id=s('Message id')),
                          mail_read, scope='integrations', untrusted_output=True))

        async def mail_draft(ctx, a):
            return await mail.create_draft(a['to'], a['subject'], a['body'], a.get('cc', ''), a.get('reply_to_id', ''))
        reg.register(Tool('mail_draft', 'Prepare a draft e-mail (not sent).',
                          obj(['to', 'subject', 'body'], to=s('Recipients, comma separated'), subject=s('Subject'),
                              body=s('Body', maxLength=20000), cc=s('Cc'), reply_to_id=s('Message id to reply to')),
                          mail_draft, risk='write', scope='integrations'))

        async def mail_send_draft(ctx, a):
            return await mail.send_draft(a['draft_id'])
        reg.register(Tool('mail_send_draft', 'Send a previously prepared draft. Always requires approval.',
                          obj(['draft_id', 'to', 'subject'], draft_id=s('Draft id'), to=s('Recipients, for the approval record'),
                              subject=s('Subject, for the approval record')),
                          mail_send_draft, risk='external', scope='integrations'))

        if hasattr(mail, 'trash'):
            async def mail_trash(ctx, a):
                return await mail.trash(a['message_id'])
            reg.register(Tool('mail_trash', 'Move an e-mail to the trash. Always requires approval.',
                              obj(['message_id'], message_id=s('Message id')), mail_trash, risk='destructive', scope='integrations'))

        if rt.knowledge is not None and hasattr(mail, 'attachment'):
            async def mail_index_attachments(ctx, a):
                m = await mail.get(a['message_id'])
                done = []
                for att in m.attachments:
                    if not att.get('id'):
                        continue
                    data = await mail.attachment(m.id, att['id'])
                    try:
                        doc = await rt.knowledge.index_bytes(a.get('workspace', 'personal'), f'mail:{m.id}#{att["filename"]}',
                                                             att['filename'], data)
                        done.append({'file': att['filename'], 'document_id': doc['id']})
                    except Exception as exc:
                        done.append({'file': att['filename'], 'error': str(exc)[:200]})
                return done
            reg.register(Tool('mail_index_attachments', 'Add an e-mail\'s attachments to a knowledge workspace for search and analysis.',
                              obj(['message_id'], message_id=s('Message id'), workspace=s('Knowledge workspace')),
                              mail_index_attachments, risk='write', scope='integrations'))

    # -- calendar ----------------------------------------------------------------
    cal = rt.connectors.get('calendar')
    if cal is not None:
        from azella_integrations.calendar import Event, conflicts, daily_agenda

        async def calendar_list(ctx, a):
            start = _parse_dt(a['start'], tz) if a.get('start') else dt.datetime.now(ZoneInfo(tz)).replace(hour=0, minute=0, second=0, microsecond=0)
            end = _parse_dt(a['end'], tz) if a.get('end') else start + dt.timedelta(days=a.get('days', 1))
            events = await cal.list_events(start, end)
            return {'agenda': daily_agenda(events, tz), 'events': [e.to_dict() for e in events]}
        reg.register(Tool('calendar_list', 'List calendar events with a readable agenda and conflicts.',
                          obj(start=s('ISO start (default today)'), end=s('ISO end'), days=i('Days from start', minimum=1, maximum=31)),
                          calendar_list, scope='integrations', untrusted_output=True))

        async def calendar_create(ctx, a):
            start, end = _parse_dt(a['start'], tz), _parse_dt(a['end'], tz)
            if end <= start:
                raise ValueError('End must be after start')
            clashes = conflicts(await cal.list_events(start - dt.timedelta(hours=12), end + dt.timedelta(hours=12)),
                                Event('new', a['title'], start, end))
            event = await cal.create_event(a['title'], start, end, a.get('location', ''), a.get('description', ''), a.get('attendees'))
            return {'created': event.to_dict(), 'conflicts_with': [b_.title for _, b_ in clashes]}
        reg.register(Tool('calendar_create', 'Create a calendar event. Requires approval.',
                          obj(['title', 'start', 'end'], title=s('Title'), start=s('ISO start'), end=s('ISO end'),
                              location=s('Location'), description=s('Description'),
                              attendees={'type': 'array', 'items': s('E-mail'), 'maxItems': 50}),
                          calendar_create, risk='write', scope='integrations', approval=True))

        async def calendar_update(ctx, a):
            changes = {k: v for k, v in a.items() if k != 'event_id'}
            for k in ('start', 'end'):
                if k in changes:
                    changes[k] = _parse_dt(changes[k], tz)
            return (await cal.update_event(a['event_id'], **changes)).to_dict()
        reg.register(Tool('calendar_update', 'Change a calendar event. Requires approval.',
                          obj(['event_id'], event_id=s('Event id'), title=s('Title'), start=s('ISO start'), end=s('ISO end'),
                              location=s('Location')),
                          calendar_update, risk='write', scope='integrations', approval=True))
        reg.register(Tool('calendar_delete', 'Delete a calendar event. Requires approval.', obj(['event_id'], event_id=s('Event id')),
                          lambda ctx, a: cal.delete_event(a['event_id']), risk='destructive', scope='integrations'))

    # -- GitHub ------------------------------------------------------------------
    gh = rt.connectors.get('github')
    if gh is not None:
        reg.register(Tool('github_notifications', 'List my unread GitHub notifications.', obj(limit=i('Max', minimum=1, maximum=50)),
                          lambda ctx, a: gh.notifications(a.get('limit', 20)), scope='integrations', untrusted_output=True))
        reg.register(Tool('github_issues', 'List issues and pull requests of a repository (owner/name).',
                          obj(['repo'], repo=s('owner/name'), state=s('State', enum=['open', 'closed', 'all'])),
                          lambda ctx, a: gh.issues(a['repo'], a.get('state', 'open')), scope='integrations', untrusted_output=True))
        reg.register(Tool('github_workflow_runs', 'Show recent GitHub Actions runs of a repository.', obj(['repo'], repo=s('owner/name')),
                          lambda ctx, a: gh.workflow_runs(a['repo']), scope='integrations'))
        reg.register(Tool('github_create_issue', 'Create a GitHub issue. Requires approval.',
                          obj(['repo', 'title'], repo=s('owner/name'), title=s('Title'), body=s('Body', maxLength=20000)),
                          lambda ctx, a: gh.create_issue(a['repo'], a['title'], a.get('body', '')), risk='external', scope='integrations'))
        reg.register(Tool('github_comment', 'Comment on a GitHub issue or PR. Requires approval.',
                          obj(['repo', 'number', 'body'], repo=s('owner/name'), number=i('Issue number', minimum=1), body=s('Comment')),
                          lambda ctx, a: gh.comment(a['repo'], a['number'], a['body']), risk='external', scope='integrations'))

    n8n = rt.connectors.get('n8n')
    if n8n is not None and n8n.webhooks:
        reg.register(Tool('n8n_trigger', f'Trigger an n8n workflow: {", ".join(sorted(n8n.webhooks))}. Requires approval.',
                          obj(['workflow'], workflow=s('Workflow', enum=sorted(n8n.webhooks)),
                              payload={'type': 'object', 'additionalProperties': True}),
                          lambda ctx, a: n8n.trigger(a['workflow'], a.get('payload', {})), risk='external', scope='integrations'))

    # -- shell (disabled unless an allowlist is configured) ------------------------
    if rt.policy.shell_allowlist:
        allowed = set(rt.policy.shell_allowlist)

        async def shell_run(ctx, a):
            argv = shlex.split(a['command'])
            if not argv or argv[0] not in allowed:
                raise PermissionError(f'Command not in allowlist: {", ".join(sorted(allowed))}')
            exe = shutil.which(argv[0])
            if not exe:
                raise FileNotFoundError(argv[0])
            cwd = rt.connectors['filesystem'].policy.resolve(a.get('cwd', '.')) if 'filesystem' in rt.connectors else None
            proc = await asyncio.create_subprocess_exec(exe, *argv[1:], cwd=cwd, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.STDOUT, env={'PATH': os.environ.get('PATH', ''), 'LANG': 'C.UTF-8'})
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), 60)
            except TimeoutError:
                proc.kill()
                raise
            return {'exit_code': proc.returncode, 'output': out.decode(errors='replace')[-8000:]}
        reg.register(Tool('shell_run', 'Run one allowlisted command (no shell features). Requires approval.',
                          obj(['command'], command=s('Command line'), cwd=s('Working folder inside allowed folders')),
                          shell_run, risk='system', scope='admin'))


def _fmt_ts(ts: float | None, tz: str) -> str | None:
    if ts is None:
        return None
    return dt.datetime.fromtimestamp(ts, ZoneInfo(tz)).isoformat(timespec='minutes')
