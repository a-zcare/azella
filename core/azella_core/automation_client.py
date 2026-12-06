"""Client for the Azella Automation API, shared by the Telegram and Discord bots.

The bots authenticate with a service-account token (``AZELLA_AUTOMATION_TOKEN``)
and act for the chatting user through ``X-Azella-On-Behalf-Of``. The server
decides what that user may do: the owner (``AZELLA_OWNER_PRINCIPALS``) gets
the private workspace only when the token's workspace is not ``public``;
everybody else needs an allowlist entry and sees only their own data.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import httpx


class AutomationError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class AutomationSettings:
    url: str
    token: str
    timeout: float = 30.0

    @classmethod
    def from_env(cls, env: dict | None = None) -> AutomationSettings | None:
        env = os.environ if env is None else env
        url, token = env.get('AZELLA_AUTOMATION_URL', '').strip(), env.get('AZELLA_AUTOMATION_TOKEN', '').strip()
        if not url or not token:
            return None
        return cls(url.rstrip('/'), token, float(env.get('AZELLA_AUTOMATION_TIMEOUT', 30)))


class AutomationClient:
    def __init__(self, settings: AutomationSettings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self._client = client or httpx.AsyncClient(timeout=settings.timeout)

    async def close(self) -> None:
        await self._client.aclose()

    async def request(self, method: str, path: str, user: str | None = None, *, json: Any = None,
                      params: dict | None = None, data: bytes | None = None, headers: dict | None = None,
                      timeout: float | None = None) -> Any:
        h = {'Authorization': f'Bearer {self.settings.token}', **(headers or {})}
        if user:
            h['X-Azella-On-Behalf-Of'] = user
        try:
            r = await self._client.request(method, self.settings.url + path, json=json, params=params, content=data, headers=h,
                                           timeout=timeout or self.settings.timeout)
        except httpx.HTTPError as exc:
            raise AutomationError(0, f'Automation service unreachable ({type(exc).__name__})') from exc
        if r.status_code >= 400:
            try:
                message = r.json().get('error', r.text)
            except ValueError:
                message = r.text
            raise AutomationError(r.status_code, str(message)[:500])
        if r.headers.get('content-type', '').startswith('application/json'):
            return r.json()
        return r.content

    # -- convenience wrappers -------------------------------------------------------
    async def status(self, user: str) -> dict:
        return await self.request('GET', '/api/v1/status', user)

    async def ask(self, user: str, message: str, *, channel: str, conversation_id: str | None = None, wait: float = 60) -> dict:
        return await self.request('POST', '/api/v1/assistant', user, json={'message': message, 'channel': channel,
                                  'conversation_id': conversation_id, 'wait': wait}, timeout=wait + 15)

    async def task(self, user: str, task_id: str) -> dict:
        return await self.request('GET', f'/api/v1/tasks/{task_id}', user)

    async def tasks(self, user: str, limit: int = 10) -> list[dict]:
        return await self.request('GET', '/api/v1/tasks', user, params={'limit': limit})

    async def cancel(self, user: str, task_id: str) -> dict:
        return await self.request('POST', f'/api/v1/tasks/{task_id}/cancel', user)

    async def approvals(self, user: str) -> list[dict]:
        return await self.request('GET', '/api/v1/approvals', user)

    async def decide(self, user: str, approval_id: str, approve: bool, digest: str | None = None) -> dict:
        return await self.request('POST', f'/api/v1/approvals/{approval_id}', user,
                                  json={'decision': 'approve' if approve else 'reject', 'digest': digest})

    async def memory(self, user: str, query: str | None = None) -> Any:
        return await self.request('GET', '/api/v1/memory', user, params={'q': query} if query else None)

    async def remember(self, user: str, content: str) -> dict:
        return await self.request('POST', '/api/v1/memory', user, json={'content': content})

    async def forget(self, user: str, memory_id: str) -> Any:
        return await self.request('DELETE', f'/api/v1/memory/{memory_id}', user)

    async def memory_enabled(self, user: str, enabled: bool) -> Any:
        return await self.request('PUT', '/api/v1/memory/settings', user, json={'enabled': enabled})

    async def knowledge_ask(self, user: str, question: str) -> dict:
        return await self.request('POST', '/api/v1/knowledge/ask', user, json={'question': question}, timeout=120)

    async def knowledge_search(self, user: str, query: str) -> list[dict]:
        return await self.request('GET', '/api/v1/knowledge/search', user, params={'q': query})

    async def jobs(self, user: str) -> list[dict]:
        return await self.request('GET', '/api/v1/scheduler/jobs', user)

    async def remind(self, user: str, when: str, text: str) -> dict:
        kind = 'cron' if len(when.split()) == 5 or when.startswith('@') else 'once'
        return await self.request('POST', '/api/v1/scheduler/jobs', user, json={
            'name': text[:60], 'kind': kind, 'spec': when, 'action': {'type': 'reminder', 'text': text}})

    async def cancel_job(self, user: str, job_id: str) -> Any:
        return await self.request('DELETE', f'/api/v1/scheduler/jobs/{job_id}', user)

    async def models(self, user: str) -> dict:
        return await self.request('GET', '/api/v1/models', user)

    async def mail(self, user: str, query: str = '') -> Any:
        return await self.request('GET', '/api/v1/mail', user, params={'q': query} if query else None)

    async def calendar(self, user: str, days: int = 1) -> Any:
        return await self.request('GET', '/api/v1/calendar', user, params={'days': days})

    async def transcribe(self, user: str, audio: bytes, filename: str = 'voice.ogg') -> dict:
        return await self.request('POST', '/api/v1/voice/transcribe', user, data=audio,
                                  headers={'Content-Type': 'audio/ogg' if filename.endswith('.ogg') else 'application/octet-stream'}, timeout=180)

    async def relay_pending(self, platform: str) -> list[dict]:
        return await self.request('GET', f'/api/v1/relay/{platform}')

    async def relay_done(self, platform: str, notification_id: str) -> Any:
        return await self.request('POST', f'/api/v1/relay/{platform}/{notification_id}')


def format_task(task: dict) -> str:
    """Plain-text rendering shared by both bots."""
    status = task.get('status')
    if status == 'succeeded':
        return (task.get('result') or '').strip() or 'Done.'
    if status == 'waiting_approval':
        lines = ['Approval needed before I continue:']
        for a in task.get('approvals', []):
            lines.append(f'• {a["summary"]}\n  /approve {a["id"]}   /reject {a["id"]}')
        return '\n'.join(lines)
    if status == 'failed':
        return f'Task {task["id"]} failed: {task.get("error") or "unknown error"}'
    if status == 'cancelled':
        return f'Task {task["id"]} was cancelled.'
    note = f' ({task["error"]})' if task.get('error') else ''
    return f'Working on it in the background: task {task["id"]} is {status}{note}. Check with /tasks {task["id"]}.'
