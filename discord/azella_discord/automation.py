"""Discord slash commands for Azella Automation (optional).

Enabled when ``AZELLA_AUTOMATION_URL`` and ``AZELLA_AUTOMATION_TOKEN`` are set.
Existing commands (/ask, /memory, /settings, /search ...) are untouched; the
Automation commands use names that do not collide with them. Replies are
ephemeral and personal commands work only in direct messages.
"""
from __future__ import annotations

import asyncio
import logging

import discord
from discord import app_commands

from azella_core.automation_client import AutomationClient, AutomationError, AutomationSettings, format_task

log = logging.getLogger('azella.discord.automation')
LIMIT = 1900
NAMES = ('assistant', 'tasks', 'approve', 'reject', 'memories', 'documents', 'reminders', 'mail', 'calendar', 'models', 'status')


def principal(i: discord.Interaction) -> str:
    return f'user:discord:{i.user.id}'


def explain(exc: AutomationError) -> str:
    if exc.status == 0:
        return 'The Automation service is not reachable right now. Nothing was sent; try again later.'
    if exc.status in (401, 403):
        return 'You do not have access to this Automation feature.'
    if exc.status == 404:
        return 'Not found, or this module is not installed on the server.'
    if exc.status == 503:
        return 'No AI model is available at the moment.'
    return f'Automation error: {exc.message}'


async def reply(i: discord.Interaction, text: str) -> None:
    text = text or '—'
    parts = [text[k:k + LIMIT] for k in range(0, len(text), LIMIT)][:5]
    for part in parts:
        await i.followup.send(part, ephemeral=True)


def register(tree: app_commands.CommandTree, client: AutomationClient, existing: set[str]) -> list[str]:
    """Add commands whose names are free; returns the names that were added."""
    added: list[str] = []

    def command(name: str, description: str):
        def wrap(fn):
            if name in existing:
                log.info('skipping /%s: name already used by an existing command', name)
                return fn

            async def handler(i: discord.Interaction, **kw):
                await i.response.defer(ephemeral=True, thinking=True)
                if i.guild_id is not None:
                    await i.followup.send('Use this command in a direct message with the bot.', ephemeral=True)
                    return
                try:
                    await fn(i, **kw)
                except AutomationError as exc:
                    await i.followup.send(explain(exc), ephemeral=True)
            handler.__name__ = fn.__name__
            handler.__dict__.update(fn.__dict__)  # keeps @app_commands.choices/describe metadata
            handler.__signature__ = __import__('inspect').signature(fn)
            tree.command(name=name, description=description)(handler)
            added.append(name)
            return fn
        return wrap

    @command('assistant', 'Ask your personal assistant (Automation)')
    async def assistant(i: discord.Interaction, request: app_commands.Range[str, 1, 2000]):
        task = await client.ask(principal(i), request, channel='discord', conversation_id=f'discord:{i.channel_id}', wait=60)
        await reply(i, format_task(task))

    @command('tasks', 'Background tasks: list, show or cancel')
    async def tasks(i: discord.Interaction, task_id: str = '', cancel: bool = False):
        user = principal(i)
        if task_id and cancel:
            t = await client.cancel(user, task_id)
            await reply(i, f'Task {t["id"]}: {t["status"]}')
        elif task_id:
            await reply(i, format_task(await client.task(user, task_id)))
        else:
            items = await client.tasks(user, 10)
            await reply(i, '\n'.join(f'`{t["id"]}` · {t["status"]} · {t["title"][:60]}' for t in items) or 'No tasks yet.')

    async def decide(i, approval_id: str, approve: bool):
        user = principal(i)
        pending = {a['id']: a for a in await client.approvals(user)}
        if not approval_id:
            await reply(i, '\n\n'.join(f'`{a["id"]}`\n{a["summary"]}' for a in pending.values()) or 'Nothing is waiting for approval.')
            return
        if approval_id not in pending:
            await reply(i, 'This approval does not exist, has expired or was already decided.')
            return
        await client.decide(user, approval_id, approve, pending[approval_id]['digest'])
        await reply(i, ('Approved: ' if approve else 'Rejected: ') + pending[approval_id]['summary'])

    @command('approve', 'Approve a pending action')
    async def approve(i: discord.Interaction, approval_id: str = ''):
        await decide(i, approval_id, True)

    @command('reject', 'Reject a pending action')
    async def reject(i: discord.Interaction, approval_id: str = ''):
        await decide(i, approval_id, False)

    @command('memories', 'What the assistant remembers about you')
    @app_commands.choices(action=[app_commands.Choice(name=n, value=n) for n in ('list', 'add', 'search', 'forget', 'off', 'on')])
    async def memories(i: discord.Interaction, action: str = 'list', text: str = ''):
        user = principal(i)
        if action == 'add' and text:
            await reply(i, f'Remembered (`{(await client.remember(user, text))["id"]}`).')
        elif action == 'search' and text:
            await reply(i, '\n'.join(f'`{h["id"]}` {h["content"]}' for h in await client.memory(user, text)) or 'Nothing found.')
        elif action == 'forget' and text:
            await client.forget(user, text.strip())
            await reply(i, 'Deleted.')
        elif action in ('on', 'off'):
            await client.memory_enabled(user, action == 'on')
            await reply(i, f'Memory is {action}.')
        else:
            data = await client.memory(user)
            await reply(i, '\n'.join(f'`{m["id"]}` {m["content"][:120]}' for m in data.get('items', [])[:30]) or 'Nothing remembered.')

    @command('documents', 'Ask your documents (knowledge base)')
    async def documents(i: discord.Interaction, question: app_commands.Range[str, 1, 1000]):
        result = await client.knowledge_ask(principal(i), question)
        sources = '\n'.join(f'[{c["n"]}] {c["title"]}' + (f' p.{c["page"]}' if c.get('page') else '') for c in result.get('citations', []))
        await reply(i, result.get('answer', '') + (f'\n\nSources:\n{sources}' if sources else ''))

    @command('reminders', 'Create, list or cancel reminders')
    async def reminders(i: discord.Interaction, when: str = '', text: str = '', cancel_id: str = ''):
        user = principal(i)
        if cancel_id:
            await client.cancel_job(user, cancel_id)
            await reply(i, 'Cancelled.')
        elif when and text:
            job = await client.remind(user, when, text)
            await reply(i, f'Scheduled `{job["id"]}` ({job["kind"]} {job["spec"]}).')
        else:
            items = await client.jobs(user)
            await reply(i, '\n'.join(f'`{j["id"]}` {j["kind"]} {j["spec"]} · {j["name"]}' for j in items) or
                        'No reminders. Example: when="+2h" text="Call the bank" or when="0 8 * * mon-fri".')

    @command('mail', 'Mail summary (owner)')
    async def mail(i: discord.Interaction, query: str = ''):
        items = await client.mail(principal(i), query)
        await reply(i, '\n'.join(f'{"● " if m.get("unread") else ""}{m["from"][:40]} — {m["subject"][:80]}' for m in items[:15]) or 'No messages.')

    @command('calendar', 'Calendar for the next days (owner)')
    async def calendar(i: discord.Interaction, days: app_commands.Range[int, 1, 31] = 1):
        await reply(i, (await client.calendar(principal(i), days)).get('agenda') or 'No events.')

    @command('models', 'AI models and usage')
    async def models(i: discord.Interaction):
        data = await client.models(principal(i))
        lines = [f'{p["name"]}: {p["kind"]} · {"local" if p.get("local") else "cloud"}' + (' · cooling down' if p.get('cooling_down') else '')
                 for p in data.get('providers', [])]
        await reply(i, '\n'.join(lines) or 'No models configured.')

    @command('status', 'Automation service status')
    async def status(i: discord.Interaction):
        data = await client.status(principal(i))
        p = data['principal']
        text = f'Azella Automation {data.get("version")} · you: {p["id"]} ({"owner" if p["owner"] else p["workspace"]})'
        if p['owner'] and 'tasks' in data:
            text += f'\nTasks: {data["tasks"]} · approvals pending: {data.get("approvals_pending")} · jobs: {data.get("jobs")}'
        await reply(i, text)

    return added


async def relay_worker(bot: discord.Client, client: AutomationClient, interval: float = 30) -> None:
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            for n in await client.relay_pending('discord'):
                try:
                    user = await bot.fetch_user(int(n['user_id'].rsplit(':', 1)[1]))
                    await user.send(f'**{n["title"]}**\n{n["body"]}'[:LIMIT])
                except (discord.HTTPException, ValueError, IndexError) as exc:
                    log.warning('relay to a user failed: %s', type(exc).__name__)
                await client.relay_done('discord', n['id'])
        except AutomationError as exc:
            log.debug('relay unavailable: %s', exc.status)
        await asyncio.sleep(interval)


def install(bot) -> AutomationClient | None:
    settings = AutomationSettings.from_env()
    if settings is None:
        return None
    client = AutomationClient(settings)
    existing = {c.name for c in bot.tree.get_commands()}
    added = register(bot.tree, client, existing)
    log.info('Automation commands: %s', ', '.join(added))
    return client
