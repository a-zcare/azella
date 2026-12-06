"""Approvals bound to one exact action.

An approval covers a single tool call: the tool name and the canonical JSON of
its arguments (recipient, content, dates...) are hashed into ``digest``. It
expires after ``ttl`` seconds and can be used once. Any change to the
arguments produces a different digest, so it needs a new approval.
"""
from __future__ import annotations

import hashlib
import json

from azella_modules.common.db import Database, new_id, now


class ApprovalError(PermissionError):
    pass


def action_digest(tool: str, arguments: dict) -> str:
    canonical = json.dumps({'tool': tool, 'arguments': arguments}, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(canonical.encode()).hexdigest()


def describe(tool: str, arguments: dict) -> str:
    parts = []
    for key, value in arguments.items():
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        parts.append(f'{key}: {text[:400]}')
    return f'{tool}\n' + '\n'.join(parts)


class ApprovalStore:
    def __init__(self, db: Database):
        self.db = db
        db.executescript('''CREATE TABLE IF NOT EXISTS approvals (
            id TEXT PRIMARY KEY, task_id TEXT, principal TEXT NOT NULL, tool TEXT NOT NULL, arguments TEXT NOT NULL,
            digest TEXT NOT NULL, summary TEXT NOT NULL, risk TEXT NOT NULL, status TEXT NOT NULL,
            created_at REAL NOT NULL, expires_at REAL NOT NULL, decided_by TEXT, decided_at REAL, used_at REAL)''')

    def create(self, task_id: str | None, principal: str, tool: str, arguments: dict, risk: str, ttl: int = 900) -> dict:
        approval = {'id': new_id('apr_'), 'task_id': task_id, 'principal': principal, 'tool': tool,
                    'arguments': json.dumps(arguments, ensure_ascii=False, sort_keys=True),
                    'digest': action_digest(tool, arguments), 'summary': describe(tool, arguments), 'risk': risk,
                    'status': 'pending', 'created_at': now(), 'expires_at': now() + ttl,
                    'decided_by': None, 'decided_at': None, 'used_at': None}
        self.db.execute(f'INSERT INTO approvals({",".join(approval)}) VALUES({",".join("?" * len(approval))})', tuple(approval.values()))
        return self.get(approval['id'])

    def get(self, approval_id: str) -> dict | None:
        row = self.db.one('SELECT * FROM approvals WHERE id=?', (approval_id,))
        if row:
            row['arguments'] = json.loads(row['arguments'])
            if row['status'] == 'pending' and row['expires_at'] < now():
                row['status'] = 'expired'
        return row

    def list(self, status: str | None = 'pending', principal: str | None = None, limit: int = 100) -> list[dict]:
        self.expire()
        clauses, params = [], []
        if status:
            clauses.append('status=?'); params.append(status)
        if principal:
            clauses.append('principal=?'); params.append(principal)
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        rows = self.db.query(f'SELECT * FROM approvals {where} ORDER BY created_at DESC LIMIT ?', (*params, limit))
        for r in rows:
            r['arguments'] = json.loads(r['arguments'])
        return rows

    def expire(self) -> int:
        return self.db.execute("UPDATE approvals SET status='expired' WHERE status='pending' AND expires_at < ?", (now(),))

    def decide(self, approval_id: str, approver, approve: bool, digest: str | None = None) -> dict:
        """``approver`` is a Principal. Only the owner may approve; anyone with the
        approvals scope may reject their own pending actions."""
        row = self.get(approval_id)
        if row is None:
            raise ApprovalError('Unknown approval')
        if row['status'] != 'pending':
            raise ApprovalError(f'Approval is {row["status"]}')
        if digest is not None and digest != row['digest']:
            raise ApprovalError('The action changed after it was shown; review the new request')
        if approve and not approver.is_owner:
            raise ApprovalError('Only the owner can approve actions')
        if not approve and not (approver.is_owner or approver.id == row['principal']):
            raise ApprovalError('Not allowed to decide this approval')
        status = 'approved' if approve else 'rejected'
        changed = self.db.execute('UPDATE approvals SET status=?, decided_by=?, decided_at=? WHERE id=? AND status=?',
                                  (status, approver.id, now(), approval_id, 'pending'))
        if not changed:
            raise ApprovalError('Approval was decided concurrently')
        return self.get(approval_id)

    def consume(self, approval_id: str, tool: str, arguments: dict) -> None:
        """Mark an approved action as executed; refuses mismatched or reused approvals."""
        row = self.get(approval_id)
        if row is None or row['status'] != 'approved':
            raise ApprovalError('Action is not approved')
        if row['digest'] != action_digest(tool, arguments):
            raise ApprovalError('Approved action does not match the requested action')
        if not self.db.execute("UPDATE approvals SET status='used', used_at=? WHERE id=? AND status='approved'", (now(), approval_id)):
            raise ApprovalError('Approval was already used')
