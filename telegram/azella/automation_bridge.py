"""Telegram commands for Azella Automation (optional).

Enabled when ``AZELLA_AUTOMATION_URL`` and ``AZELLA_AUTOMATION_TOKEN`` are set.
The router is included after every existing handler, so the bot's own
``/ask``, ``/cancel``, ``/settings``, ``/documents``, ``/reminders`` and other
commands keep working exactly as before. Automation commands only answer in
private chats: personal data never appears in groups.

Commands: /assistant /tasks /approve /reject /memory /kb /jobs /mail /calendar
/models /status. Reply ``/assistant`` to a voice message to dictate a request.
"""
from __future__ import annotations

import asyncio
import io
import logging

from aiogram import Router
from aiogram.filters import Command, CommandObject

from azella_core.automation_client import AutomationClient, AutomationError, AutomationSettings, format_task

log = logging.getLogger('azella.automation_bridge')
COMMANDS = {
    'assistant': 'Personal assistant (Automation)',
    'tasks': 'Background tasks: list, show, cancel',
    'approve': 'Approve a pending action',
    'reject': 'Reject a pending action',
    'memory': 'What the assistant remembers about you',
    'kb': 'Ask your documents (knowledge base)',
    'jobs': 'Scheduled reminders and jobs',
    'mail': 'Mail summary (owner)',
    'calendar': 'Calendar for the next days (owner)',
    'models': 'AI models and limits',
    'status': 'Automation service status',
}
MAX_VOICE_BYTES = 10 * 1024 * 1024
TELEGRAM_LIMIT = 4000


def principal(message) -> str:
    return f'user:telegram:{message.from_user.id}'


def chunks(text: str, size: int = TELEGRAM_LIMIT) -> list[str]:
    text = text or '—'
    return [text[i:i + size] for i in range(0, len(text), size)]


async def say(message, text: str) -> None:
    for part in chunks(text):
        await message.answer(part, parse_mode=None, disable_web_page_preview=True)


def explain(exc: AutomationError) -> str:
    if exc.status == 0:
        return 'The Automation service is not reachable right now. Your request was not sent; try again later.'
    if exc.status in (401, 403):
        return 'You do not have access to this Automation feature. Ask the owner to add you to the allowlist.'
    if exc.status == 404:
        return 'Not found, or this module is not installed on the server.'
    if exc.status == 503:
        return 'No AI model is available at the moment. The request can be retried later.'
    return f'Automation error: {exc.message}'


def build_router(client: AutomationClient) -> Router:
    router = Router(name='automation_bridge')

    def private_only(handler):
        async def wrapper(message, command: CommandObject | None = None, **kw):
            if message.chat.type != 'private' or message.from_user is None:
                await message.answer('Automation commands work only in a private chat with the bot.', parse_mode=None)
                return
            try:
                await handler(message, (command.args or '').strip() if command else '')
            except AutomationError as exc:
                await say(message, explain(exc))
        wrapper.__name__ = handler.__name__
        return wrapper

    @router.message(Command('assistant'))
    @private_only
    async def assistant(message, text):
        voice = message.reply_to_message.voice if message.reply_to_message else None
        if voice and not text:
            if voice.file_size and voice.file_size > MAX_VOICE_BYTES:
                await say(message, 'The voice message is too long.')
                return
            buf = io.BytesIO()
            await message.bot.download(voice.file_id, destination=buf)
            result = await client.transcribe(principal(message), buf.getvalue())
            text = result.get('text', '').strip()
            await say(message, f'🎙 {text}' if text else 'I could not recognise any speech.')
        if not text:
            await say(message, 'Usage: /assistant <request>\nExample: /assistant what is on my calendar tomorrow?\n'
                               'Reply /assistant to a voice message to dictate.')
            return
        await message.bot.send_chat_action(message.chat.id, 'typing')
        task = await client.ask(principal(message), text, channel='telegram', conversation_id=f'telegram:{message.chat.id}')
        await say(message, format_task(task))

    @router.message(Command('tasks'))
    @private_only
    async def tasks(message, args):
        user = principal(message)
        parts = args.split()
        if len(parts) == 2 and parts[0] == 'cancel':
            task = await client.cancel(user, parts[1])
            await say(message, f'Task {task["id"]}: {task["status"]}')
        elif len(parts) == 1:
            await say(message, format_task(await client.task(user, parts[0])))
        else:
            items = await client.tasks(user, 10)
            if not items:
                await say(message, 'No tasks yet.')
                return
            lines = [f'{t["id"]} · {t["status"]} · {t["title"][:60]}' for t in items]
            await say(message, 'Recent tasks:\n' + '\n'.join(lines) + '\n\n/tasks <id> · /tasks cancel <id>')

    async def decide(message, args, approve: bool):
        user = principal(message)
        if not args:
            pending = await client.approvals(user)
            if not pending:
                await say(message, 'Nothing is waiting for approval.')
                return
            await say(message, '\n\n'.join(f'{a["id"]}\n{a["summary"]}' for a in pending) + '\n\n/approve <id> · /reject <id>')
            return
        pending = {a['id']: a for a in await client.approvals(user)}
        if args not in pending:
            await say(message, 'This approval does not exist, has expired or was already decided.')
            return
        await client.decide(user, args, approve, pending[args]['digest'])
        await say(message, ('Approved: ' if approve else 'Rejected: ') + pending[args]['summary'])

    @router.message(Command('approve'))
    @private_only
    async def approve(message, args):
        await decide(message, args, True)

    @router.message(Command('reject'))
    @private_only
    async def reject(message, args):
        await decide(message, args, False)

    @router.message(Command('memory'))
    @private_only
    async def memory(message, args):
        user = principal(message)
        cmd, _, rest = args.partition(' ')
        if cmd == 'add' and rest:
            item = await client.remember(user, rest)
            await say(message, f'Remembered ({item["id"]}).')
        elif cmd in ('forget', 'delete') and rest:
            await client.forget(user, rest.strip())
            await say(message, 'Deleted.')
        elif cmd in ('off', 'on'):
            await client.memory_enabled(user, cmd == 'on')
            await say(message, 'Memory is ' + ('on.' if cmd == 'on' else 'off. Nothing new will be remembered.'))
        elif cmd == 'search' and rest:
            hits = await client.memory(user, rest)
            await say(message, '\n'.join(f'{h["id"]} · {h["content"]}' for h in hits) or 'Nothing found.')
        else:
            data = await client.memory(user)
            items = data.get('items', [])
            head = 'Memory is ' + ('on' if data.get('enabled', True) else 'off') + f'. {len(items)} item(s):\n'
            body = '\n'.join(f'{m["id"]} · {m["content"][:120]}' for m in items[:30])
            await say(message, head + body + '\n\n/memory add <text> · /memory forget <id> · /memory search <q> · /memory off|on')

    @router.message(Command('kb'))
    @private_only
    async def kb(message, args):
        if not args:
            await say(message, 'Usage: /kb <question about your documents>')
            return
        await message.bot.send_chat_action(message.chat.id, 'typing')
        result = await client.knowledge_ask(principal(message), args)
        sources = '\n'.join(f'[{c["n"]}] {c["title"]}' + (f' p.{c["page"]}' if c.get('page') else '') for c in result.get('citations', []))
        await say(message, result.get('answer', '') + (f'\n\nSources:\n{sources}' if sources else ''))

    @router.message(Command('jobs'))
    @private_only
    async def jobs(message, args):
        user = principal(message)
        cmd, _, rest = args.partition(' ')
        if cmd == 'add' and '|' in rest:
            when, text = (x.strip() for x in rest.split('|', 1))
            job = await client.remind(user, when, text)
            import datetime as _dt
            nxt = job.get('next_run')
            when_text = _dt.datetime.fromtimestamp(nxt).strftime('%Y-%m-%d %H:%M') if nxt else '—'
            await say(message, f'Scheduled {job["id"]}: next run {when_text} (server time)')
        elif cmd in ('cancel', 'delete') and rest:
            await client.cancel_job(user, rest.strip())
            await say(message, 'Cancelled.')
        else:
            items = await client.jobs(user)
            lines = [f'{j["id"]} · {j["kind"]} {j["spec"]} · {j["name"]}' for j in items]
            await say(message, ('\n'.join(lines) or 'No scheduled jobs.') +
                      '\n\n/jobs add <when> | <text>  (when: +2h, 2027-01-15T09:00 or cron "0 8 * * *")\n/jobs cancel <id>')

    @router.message(Command('mail'))
    @private_only
    async def mail(message, args):
        items = await client.mail(principal(message), args)
        lines = [f'{"● " if m.get("unread") else ""}{m["from"][:40]} — {m["subject"][:80]} [{m.get("class", "")}]' for m in items[:15]]
        await say(message, '\n'.join(lines) or 'No messages.')

    @router.message(Command('calendar'))
    @private_only
    async def calendar(message, args):
        days = int(args) if args.isdigit() else 1
        data = await client.calendar(principal(message), min(days, 31))
        await say(message, data.get('agenda') or 'No events.')

    @router.message(Command('models'))
    @private_only
    async def models(message, args):
        data = await client.models(principal(message))
        lines = []
        for p in data.get('providers', []):
            state = 'cooling down' if p.get('cooling_down') else ('on' if p.get('enabled', True) else 'off')
            lines.append(f'{p["name"]}: {p.get("kind")} · {"local" if p.get("local") else "cloud"} · {state}')
        today = data.get('usage', {}).get('today') or {}
        if today:
            lines.append(f'Today: {today.get("requests", 0)} requests, ~${today.get("cost", 0):.4f}')
        if data.get('budget_block'):
            lines.append(f'⚠ {data["budget_block"]}')
        routes = data.get('routes', {})
        await say(message, '\n'.join(lines) + ('\n\nRoutes: ' + ', '.join(f'{k} → {" > ".join(v)}' for k, v in routes.items()) if routes else ''))

    @router.message(Command('status'))
    @private_only
    async def status(message, args):
        data = await client.status(principal(message))
        p = data['principal']
        text = f'Azella Automation {data.get("version")}\nYou: {p["id"]} ({"owner" if p["owner"] else p["workspace"]})'
        if p['owner'] and 'tasks' in data:
            text += f'\nTasks: {data["tasks"]}\nApprovals pending: {data.get("approvals_pending")}\nJobs: {data.get("jobs")}'
            mods = data.get('modules', {})
            text += '\nModules: ' + ', '.join(f'{k}{"" if v.get("enabled") else " (off)"}' for k, v in mods.items())
        await say(message, text)

    return router


async def relay_worker(bot, client: AutomationClient, interval: float = 30) -> None:
    """Deliver stored notifications (reminders, task results) to Telegram users."""
    while True:
        try:
            for n in await client.relay_pending('telegram'):
                chat_id = int(n['user_id'].rsplit(':', 1)[1])
                try:
                    await bot.send_message(chat_id, f'{n["title"]}\n\n{n["body"]}'.strip()[:TELEGRAM_LIMIT], parse_mode=None)
                except Exception as exc:  # user blocked the bot etc.: mark relayed, do not retry forever
                    log.warning('relay to a user failed: %s', type(exc).__name__)
                await client.relay_done('telegram', n['id'])
        except AutomationError as exc:
            log.debug('relay unavailable: %s', exc.status)
        except (ValueError, KeyError, IndexError) as exc:
            log.warning('relay payload rejected: %s', type(exc).__name__)
        await asyncio.sleep(interval)


def install(dp, tasks: list, bot) -> AutomationClient | None:
    """Include the router and start the relay worker when configured."""
    settings = AutomationSettings.from_env()
    if settings is None:
        return None
    client = AutomationClient(settings)
    dp.include_router(build_router(client))
    tasks.append(asyncio.create_task(relay_worker(bot, client), name='automation-relay'))
    log.info('Automation bridge enabled')
    return client
