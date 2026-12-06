"""Tamper-evident audit log: every entry stores the hash of the previous one."""
from __future__ import annotations

import hashlib
import json
import threading

from azella_modules.common.db import Database, new_id, now
from azella_modules.security.secrets import redact

_lock = threading.Lock()


class AuditLog:
    def __init__(self, db: Database):
        self.db = db
        db.executescript('''CREATE TABLE IF NOT EXISTS audit_log (
            seq INTEGER PRIMARY KEY, id TEXT NOT NULL, ts REAL NOT NULL, actor TEXT NOT NULL,
            action TEXT NOT NULL, target TEXT NOT NULL, outcome TEXT NOT NULL, details TEXT NOT NULL,
            prev_hash TEXT NOT NULL, hash TEXT NOT NULL)''')

    def record(self, actor: str, action: str, target: str = '', outcome: str = 'ok', details: dict | None = None) -> str:
        payload = redact(json.dumps(details or {}, ensure_ascii=False, sort_keys=True, default=str))[:8000]
        entry_id = new_id('aud_')
        with _lock, self.db.connect() as conn:
            row = conn.execute(self.db.sql('SELECT seq, hash FROM audit_log ORDER BY seq DESC LIMIT 1')).fetchone()
            seq = (row[0] + 1) if row else 1
            prev = row[1] if row else '0' * 64
            ts = now()
            digest = hashlib.sha256(json.dumps([seq, entry_id, ts, actor, action, target, outcome, payload, prev]).encode()).hexdigest()
            conn.execute(self.db.sql('INSERT INTO audit_log(seq,id,ts,actor,action,target,outcome,details,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?,?,?)'),
                         (seq, entry_id, ts, actor, action, target, outcome, payload, prev, digest))
        return entry_id

    def list(self, limit: int = 100, actor: str | None = None, action: str | None = None) -> list[dict]:
        clauses, params = [], []
        if actor:
            clauses.append('actor=?'); params.append(actor)
        if action:
            clauses.append('action LIKE ?'); params.append(action.rstrip('*') + '%')
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        rows = self.db.query(f'SELECT * FROM audit_log {where} ORDER BY seq DESC LIMIT ?', (*params, min(limit, 1000)))
        for r in rows:
            r['details'] = json.loads(r['details'])
        return rows

    def verify(self) -> tuple[bool, int | None]:
        """Return (ok, first_bad_seq)."""
        prev = '0' * 64
        for r in self.db.query('SELECT * FROM audit_log ORDER BY seq'):
            expected = hashlib.sha256(json.dumps([r['seq'], r['id'], r['ts'], r['actor'], r['action'], r['target'],
                                                  r['outcome'], r['details'], prev]).encode()).hexdigest()
            if r['prev_hash'] != prev or r['hash'] != expected:
                return False, r['seq']
            prev = r['hash']
        return True, None
