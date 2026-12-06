"""Durable task queue with history, leases, cancellation and restart recovery."""
from __future__ import annotations

import json
import os
import socket

from azella_modules.common.db import Database, new_id, now

STATUSES = ('queued', 'running', 'waiting_approval', 'succeeded', 'failed', 'cancelled')
FINAL = {'succeeded', 'failed', 'cancelled'}
WORKER_ID = f'{socket.gethostname()}:{os.getpid()}'


class TaskStore:
    def __init__(self, db: Database):
        self.db = db
        db.executescript('''
        CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY, principal TEXT NOT NULL, workspace TEXT NOT NULL, is_owner INTEGER NOT NULL,
            scopes TEXT NOT NULL, via TEXT, channel TEXT NOT NULL, conversation_id TEXT, kind TEXT NOT NULL,
            title TEXT NOT NULL, input TEXT NOT NULL, status TEXT NOT NULL, result TEXT, error TEXT,
            state TEXT NOT NULL DEFAULT '{}', attempts INTEGER NOT NULL DEFAULT 0, not_before REAL NOT NULL,
            cancel_requested INTEGER NOT NULL DEFAULT 0, lease_owner TEXT, lease_until REAL,
            created_at REAL NOT NULL, updated_at REAL NOT NULL, finished_at REAL);
        CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status, not_before);
        CREATE INDEX IF NOT EXISTS tasks_principal ON tasks(principal, created_at);
        CREATE TABLE IF NOT EXISTS task_events (
            id TEXT PRIMARY KEY, task_id TEXT NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS task_events_task ON task_events(task_id, ts);
        ''')

    def create(self, principal, text: str, *, kind: str = 'assistant', channel: str = 'api', conversation_id: str | None = None,
               title: str | None = None, state: dict | None = None) -> dict:
        text = (text or '').strip()
        if not text:
            raise ValueError('Task input is empty')
        if len(text) > 8000:
            raise ValueError('Task input is limited to 8000 characters')
        task = {'id': new_id('tsk_'), 'principal': principal.id, 'workspace': principal.workspace,
                'is_owner': int(principal.is_owner), 'scopes': ','.join(sorted(principal.scopes)), 'via': principal.via,
                'channel': channel, 'conversation_id': conversation_id, 'kind': kind,
                'title': (title or text.splitlines()[0])[:120], 'input': text, 'status': 'queued', 'result': None,
                'error': None, 'state': json.dumps(state or {}), 'attempts': 0, 'not_before': now(),
                'cancel_requested': 0, 'lease_owner': None, 'lease_until': None, 'created_at': now(),
                'updated_at': now(), 'finished_at': None}
        self.db.execute(f'INSERT INTO tasks({",".join(task)}) VALUES({",".join("?" * len(task))})', tuple(task.values()))
        self.event(task['id'], 'created', {'channel': channel, 'kind': kind})
        return self.get(task['id'])

    def get(self, task_id: str) -> dict | None:
        row = self.db.one('SELECT * FROM tasks WHERE id=?', (task_id,))
        if row:
            row['state'] = json.loads(row['state'])
        return row

    def list(self, principal: str | None = None, status: str | None = None, limit: int = 50) -> list[dict]:
        clauses, params = [], []
        if principal:
            clauses.append('principal=?'); params.append(principal)
        if status:
            clauses.append('status=?'); params.append(status)
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        return self.db.query(f'SELECT id, principal, workspace, channel, kind, title, status, result, error, attempts, '
                             f'created_at, updated_at, finished_at FROM tasks {where} ORDER BY created_at DESC LIMIT ?',
                             (*params, min(limit, 500)))

    def events(self, task_id: str) -> list[dict]:
        rows = self.db.query('SELECT ts, kind, data FROM task_events WHERE task_id=? ORDER BY ts, id', (task_id,))
        for r in rows:
            r['data'] = json.loads(r['data'])
        return rows

    def event(self, task_id: str, kind: str, data: dict | None = None) -> None:
        from azella_modules.security.secrets import redact
        payload = redact(json.dumps(data or {}, ensure_ascii=False, default=str))[:20000]
        self.db.execute('INSERT INTO task_events VALUES(?,?,?,?,?)', (new_id('evt_'), task_id, now(), kind, payload))

    def conversation(self, principal: str, conversation_id: str, limit: int = 6) -> list[dict]:
        rows = self.db.query("SELECT input, result FROM tasks WHERE principal=? AND conversation_id=? AND status='succeeded' "
                             'ORDER BY created_at DESC LIMIT ?', (principal, conversation_id, limit))
        return list(reversed(rows))

    # -- worker side -------------------------------------------------------
    def recover(self) -> int:
        """Requeue tasks whose worker died (lease expired) — e.g. after a power cut."""
        return self.db.execute("UPDATE tasks SET status='queued', lease_owner=NULL, lease_until=NULL, updated_at=? "
                               "WHERE status='running' AND (lease_until IS NULL OR lease_until < ?)", (now(), now()))

    def claim(self, lease_seconds: float = 120, worker: str = WORKER_ID) -> dict | None:
        candidate = self.db.one("SELECT id FROM tasks WHERE status='queued' AND not_before <= ? ORDER BY created_at LIMIT 1", (now(),))
        if not candidate:
            return None
        claimed = self.db.execute("UPDATE tasks SET status='running', lease_owner=?, lease_until=?, attempts=attempts+1, updated_at=? "
                                  "WHERE id=? AND status='queued'", (worker, now() + lease_seconds, now(), candidate['id']))
        if not claimed:
            return None
        self.event(candidate['id'], 'started', {'worker': worker})
        return self.get(candidate['id'])

    def renew(self, task_id: str, lease_seconds: float = 120, worker: str = WORKER_ID) -> None:
        self.db.execute('UPDATE tasks SET lease_until=? WHERE id=? AND lease_owner=?', (now() + lease_seconds, task_id, worker))

    def save_state(self, task_id: str, state: dict) -> None:
        self.db.execute('UPDATE tasks SET state=?, updated_at=? WHERE id=?', (json.dumps(state, default=str), now(), task_id))

    def set_status(self, task_id: str, status: str, *, result: str | None = None, error: str | None = None,
                   not_before: float | None = None) -> None:
        assert status in STATUSES
        finished = now() if status in FINAL else None
        self.db.execute('UPDATE tasks SET status=?, result=COALESCE(?, result), error=?, not_before=COALESCE(?, not_before), '
                        'lease_owner=NULL, lease_until=NULL, updated_at=?, finished_at=? WHERE id=?',
                        (status, result, error, not_before, now(), finished, task_id))
        self.event(task_id, status, {'result': (result or '')[:500], 'error': error})

    def request_cancel(self, task_id: str, principal) -> dict:
        task = self.get(task_id)
        if task is None or (task['principal'] != principal.id and not principal.is_owner):
            raise KeyError(task_id)
        if task['status'] in FINAL:
            return task
        if task['status'] in ('queued', 'waiting_approval'):
            self.db.execute("UPDATE tasks SET cancel_requested=1 WHERE id=?", (task_id,))
            self.set_status(task_id, 'cancelled', error='Cancelled by user')
            self.db.execute("UPDATE approvals SET status='rejected', decided_by=?, decided_at=? WHERE task_id=? AND status='pending'",
                            (principal.id, now(), task_id))
        else:
            self.db.execute('UPDATE tasks SET cancel_requested=1, updated_at=? WHERE id=?', (now(), task_id))
            self.event(task_id, 'cancel_requested', {'by': principal.id})
        return self.get(task_id)

    def cancel_requested(self, task_id: str) -> bool:
        row = self.db.one('SELECT cancel_requested FROM tasks WHERE id=?', (task_id,))
        return bool(row and row['cancel_requested'])

    def counts(self) -> dict:
        return {r['status']: r['n'] for r in self.db.query('SELECT status, COUNT(*) AS n FROM tasks GROUP BY status')}

    def completed_since(self, since: float, principal: str | None = None) -> list[dict]:
        extra, params = '', [since]
        if principal:
            extra, params = ' AND principal=?', [since, principal]
        return self.db.query(f"SELECT id, title, status, result, finished_at FROM tasks WHERE finished_at >= ?{extra} "
                             'ORDER BY finished_at', tuple(params))
