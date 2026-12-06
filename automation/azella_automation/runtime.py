"""Builds every Automation component from settings and runs the worker loops."""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from azella_modules.ai_gateway import Gateway, from_config
from azella_modules.common.db import Database
from azella_modules.knowledge import KnowledgeBase
from azella_modules.memory import MemoryStore
from azella_modules.notifications import Notifier
from azella_modules.security.audit import AuditLog
from azella_modules.security.auth import Principal, TokenStore, owner_ids_from_env
from azella_modules.security.sandbox import PathPolicy
from azella_modules.voice import VoiceConfig, VoiceService

from azella_automation.agents.assistant import Assistant
from azella_automation.approvals.store import ApprovalStore
from azella_automation.config import Settings
from azella_automation.policies.engine import Policy
from azella_automation.scheduler.engine import JobStore, Scheduler
from azella_automation.tasks import TaskStore
from azella_automation.tools.builtin import register_builtin
from azella_automation.tools.registry import ToolContext, ToolRegistry
from azella_automation.workflows.engine import WorkflowEngine

log = logging.getLogger('azella.automation')


def _integrations_available() -> bool:
    try:
        import azella_integrations  # noqa: F401
        return True
    except ImportError:
        return False


class Runtime:
    def __init__(self, settings: Settings, gateway: Gateway | None = None, connectors: dict | None = None):
        self.settings = settings
        self.db = Database(settings.database_url)
        self.audit = AuditLog(self.db)
        self.tokens = TokenStore(self.db)
        self.owner_ids = owner_ids_from_env()
        self.gateway = gateway or from_config(settings.ai, self.db)
        self.policy = Policy.from_config(settings.policy)
        self.tasks = TaskStore(self.db)
        self.approvals = ApprovalStore(self.db)
        self.jobs = JobStore(self.db)
        self.notifier = Notifier(self.db)
        self.memory = MemoryStore(self.db, self._memory_embedder(), 'gateway') if settings.module_enabled('memory') else None
        self.knowledge = None
        if settings.module_enabled('knowledge'):
            roots = list(self.policy.filesystem_roots) + list(settings.raw.get('knowledge', {}).get('roots', []))
            roots += [r for r in os.getenv('AZELLA_KNOWLEDGE_ROOTS', '').split(os.pathsep) if r.strip()]
            self.knowledge = KnowledgeBase(self.db, PathPolicy.from_strings(roots, self.policy.filesystem_read_only),
                                           self._knowledge_embedder(), 'gateway',
                                           ocr=bool(settings.raw.get('knowledge', {}).get('ocr', True)))
        voice_cfg = VoiceConfig.from_env()
        for k, v in settings.voice.items():
            if hasattr(voice_cfg, k):
                setattr(voice_cfg, k, v)
        self.voice = VoiceService(voice_cfg, self.gateway) if settings.module_enabled('voice') else None
        self.connectors = connectors if connectors is not None else self._build_connectors()
        self.web = self.connectors.get('web')
        self.workflows = WorkflowEngine(self)
        self.tools = ToolRegistry()
        register_builtin(self.tools, self)
        self.mcp_clients: list = []
        self.assistant = Assistant(self)
        self.scheduler = Scheduler(self.jobs, self.run_job)
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()

    # -- construction helpers ------------------------------------------------
    def _memory_embedder(self):
        mode = self.settings.raw.get('memory', {}).get('embeddings', 'local')
        if mode == 'off' or not self.gateway.routes.get('embed'):
            return None

        async def embed(texts):
            return (await self.gateway.embed(texts, 'personal', local_only=(mode == 'local')))[1]
        return embed

    def _knowledge_embedder(self):
        if not self.gateway.routes.get('embed'):
            return None

        async def embed(texts, ws):
            return (await self.gateway.embed(texts, ws.data_class, local_only=not ws.cloud_ai, providers=ws.providers))[1]
        return embed

    def _build_connectors(self) -> dict:
        out: dict = {}
        if self.policy.filesystem_roots and _integrations_available():
            from azella_integrations.services import FilesystemConnector
            trash = self.settings.raw.get('policy', {}).get('files_trash_dir')
            out['filesystem'] = FilesystemConnector(PathPolicy.from_strings(self.policy.filesystem_roots, self.policy.filesystem_read_only),
                                                    Path(trash).expanduser() if trash else None)
        if not _integrations_available():
            return out
        from azella_integrations import services
        env = os.environ
        if self.settings.module_enabled('web'):
            out['web'] = services.WebMonitor(self.db, allow_private=bool(self.settings.integrations.get('web_allow_private', False)))
        if env.get('GITHUB_TOKEN'):
            out['github'] = services.GitHubConnector(env['GITHUB_TOKEN'])
        n8n = services.N8nConnector()
        if n8n.webhooks:
            out['n8n'] = n8n
        out.update(self._mail_calendar())
        return out

    def _mail_calendar(self) -> dict:
        env, out = os.environ, {}
        from azella_integrations import calendar, mail
        choice_mail = self.settings.integrations.get('mail', 'auto')
        choice_cal = self.settings.integrations.get('calendar', 'auto')
        google = microsoft = None
        try:
            from azella_modules.security.crypto import TokenVault
            from azella_integrations.oauth import GOOGLE, MICROSOFT, OAuthClient
            vault = TokenVault(self.db)
            if env.get('GOOGLE_OAUTH_CLIENT_ID'):
                g = OAuthClient(GOOGLE, vault)
                google = g if g.connected() else None
            if env.get('MS_GRAPH_CLIENT_ID'):
                m = OAuthClient(MICROSOFT, vault)
                microsoft = m if m.connected() else None
        except Exception as exc:  # missing key file permissions, crypto not installed...
            log.warning('OAuth connectors unavailable: %s', exc)
        imap = None
        if env.get('AZELLA_IMAP_HOST') and env.get('AZELLA_IMAP_USER'):
            imap = mail.ImapConnector(mail.ImapSettings(env['AZELLA_IMAP_HOST'], env['AZELLA_IMAP_USER'], env.get('AZELLA_IMAP_PASSWORD', ''),
                                                        int(env.get('AZELLA_IMAP_PORT', 993)), env.get('SMTP_HOST', ''),
                                                        int(env.get('SMTP_PORT', 587)), env.get('SMTP_FROM', '')))
        mail_options = {'gmail': google and mail.GmailConnector(google), 'outlook': microsoft and mail.GraphMailConnector(microsoft),
                        'imap': imap}
        cal_options = {'google': google and calendar.GoogleCalendarConnector(google),
                       'outlook': microsoft and calendar.GraphCalendarConnector(microsoft),
                       'caldav': env.get('AZELLA_CALDAV_URL') and calendar.CalDAVConnector(
                           env['AZELLA_CALDAV_URL'], env.get('AZELLA_CALDAV_USER', ''), env.get('AZELLA_CALDAV_PASSWORD', ''))}
        pick = lambda options, choice: options.get(choice) if choice != 'auto' else next((v for v in options.values() if v), None)
        if (m := pick(mail_options, choice_mail)):
            out['mail'] = m
        if (c := pick(cal_options, choice_cal)):
            out['calendar'] = c
        return out

    # -- operations used by the API and bots ------------------------------------
    def principal_for(self, token: str | None, on_behalf_of: str | None = None) -> Principal:
        principal = self.tokens.authenticate(token)
        if on_behalf_of:
            principal = self.tokens.delegate(principal, on_behalf_of, self.owner_ids)
        return principal

    def submit(self, principal: Principal, text: str, channel: str = 'api', conversation_id: str | None = None) -> dict:
        task = self.tasks.create(principal, text, channel=channel, conversation_id=conversation_id)
        self.audit.record(principal.id, 'task.create', task['id'], details={'channel': channel})
        self._wake.set()
        return task

    def decide_approval(self, approval_id: str, principal: Principal, approve: bool, digest: str | None = None) -> dict:
        approval = self.approvals.decide(approval_id, principal, approve, digest)
        self.audit.record(principal.id, 'approval.' + ('approve' if approve else 'reject'), approval['tool'],
                          details={'approval': approval_id, 'task': approval['task_id']})
        if approval['task_id']:
            task = self.tasks.get(approval['task_id'])
            if task and task['status'] == 'waiting_approval':
                self.tasks.set_status(task['id'], 'queued')
                self._wake.set()
        return approval

    async def notify_approval(self, approval: dict, task: dict) -> None:
        await self.notifier.send('Approval needed', f'{approval["summary"]}\n\nApprove with /approve {approval["id"]}',
                                 user='owner', level='warning', source=f'task:{task["id"]}')
        if task['principal'] not in self.owner_ids and task['principal'] != 'owner':
            await self.notifier.send('Waiting for the owner', 'Your request needs the owner\'s approval.', user=task['principal'],
                                     source=f'task:{task["id"]}', deliver=False)

    async def run_job(self, job: dict) -> dict:
        action = job['action']
        principal = Principal(job['principal'], frozenset({'admin'}) if job['principal'] in self.owner_ids or job['principal'] == 'owner'
                              else frozenset({'assistant', 'tasks', 'memory', 'scheduler', 'knowledge'}),
                              job['workspace'], job['principal'] in self.owner_ids or job['principal'] == 'owner')
        if action['type'] in ('workflow', 'builtin', 'tool') and not principal.is_owner:
            raise PermissionError('Only the owner can schedule workflows and tool actions')
        if action['type'] == 'reminder':
            return await self.notifier.send('Reminder', action['text'], user=job['principal'], source=f'job:{job["id"]}',
                                            deliver=principal.is_owner)
        if action['type'] == 'assistant':
            task = self.tasks.create(principal, action['prompt'], channel='scheduler', title=job['name'])
            self._wake.set()
            return {'task': task['id']}
        if action['type'] == 'workflow':
            return await self.workflows.run(action['name'], job['principal'])
        if action['type'] == 'tool':
            tool = self.tools.get(action['tool'])
            if tool is None:
                raise KeyError(f'Tool {action["tool"]} is not available')
            decision = self.policy.decide(tool, principal)
            if decision.action == 'deny':
                raise PermissionError(decision.reason)
            if decision.action == 'approve':
                approval = self.approvals.create(None, principal.id, tool.name, action.get('args', {}), tool.risk, self.policy.approval_ttl)
                await self.notifier.send('Scheduled action needs approval', approval['summary'], user=principal.id, level='warning',
                                         source=f'job:{job["id"]}')
                return {'approval': approval['id']}
            result = await self.tools.call(tool.name, ToolContext(principal, self, None, principal.workspace), action.get('args', {}))
            notify = action.get('notify', 'never')
            if notify == 'always' or (notify == 'on_change' and isinstance(result, dict) and result.get('changed')) \
                    or (notify == 'on_condition' and isinstance(result, dict) and result.get('condition_met')):
                body = result.get('diff') or str(result)[:1500] if isinstance(result, dict) else str(result)[:1500]
                await self.notifier.send(job['name'], body, user=principal.id, source=f'job:{job["id"]}')
            return result if isinstance(result, dict) else {'result': str(result)[:2000]}
        if action['type'] == 'builtin':
            return await self.workflows.run(action['name'], job['principal'])
        raise ValueError(f'Unknown action {action["type"]}')

    async def worker(self, slots: int | None = None) -> None:
        """Process queued tasks with at most ``slots`` running at once."""
        slots = slots or self.settings.max_parallel_tasks
        self.tasks.recover()
        running: set[asyncio.Task] = set()
        while not self._stop.is_set():
            while len(running) < slots:
                task = self.tasks.claim()
                if not task:
                    break
                running.add(asyncio.create_task(self._run_task(task)))
            self._wake.clear()
            waiters = [asyncio.create_task(self._wake.wait()), asyncio.create_task(self._stop.wait())]
            done, _ = await asyncio.wait(waiters + list(running), timeout=5, return_when=asyncio.FIRST_COMPLETED)
            for w in waiters:
                w.cancel()
            running = {t for t in running if not t.done()}
        for t in running:
            t.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    async def _run_task(self, task: dict) -> None:
        async def keepalive():
            while True:
                await asyncio.sleep(40)
                self.tasks.renew(task['id'])
        ka = asyncio.create_task(keepalive())
        try:
            await self.assistant.run(task)
        except asyncio.CancelledError:
            raise  # lease expires; another start picks it up again
        except Exception as exc:
            log.exception('Task %s crashed', task['id'])
            self.tasks.set_status(task['id'], 'failed', error=f'Internal error: {type(exc).__name__}')
        finally:
            ka.cancel()

    async def run_until_done(self, task_id: str, timeout: float = 60) -> dict:
        """Drive one task synchronously (CLI and tests)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            task = self.tasks.get(task_id)
            if task['status'] in ('succeeded', 'failed', 'cancelled', 'waiting_approval'):
                return task
            claimed = self.tasks.claim()
            if claimed:
                await self.assistant.run(claimed)
            else:
                await asyncio.sleep(0.05)
        return self.tasks.get(task_id)

    async def start_mcp_clients(self) -> None:
        from azella_automation.mcp import register_mcp_servers
        self.mcp_clients = await register_mcp_servers(self)

    def stop(self) -> None:
        self._stop.set()
        self.scheduler.stop()

    async def close(self) -> None:
        self.stop()
        for client in self.mcp_clients:
            await client.close()
        await self.gateway.aclose()

    def modules_status(self) -> dict:
        return {
            'ai_gateway': {'installed': True, 'providers': len(self.gateway.providers)},
            'memory': {'installed': self.memory is not None},
            'knowledge': {'installed': self.knowledge is not None},
            'voice': {'installed': self.voice is not None, **(self.voice.capabilities() if self.voice else {})},
            'scheduler': {'installed': True},
            'notifications': {'installed': True, 'channels': sorted(self.notifier.channels)},
            'integrations': {'installed': _integrations_available(), 'connected': sorted(self.connectors)},
            'mcp': {'installed': True, 'servers': len(self.mcp_clients)},
        }
