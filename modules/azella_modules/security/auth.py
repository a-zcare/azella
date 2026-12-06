"""API tokens, principals, scopes and allowlists.

Tokens are random 32-byte values shown once; only a SHA-256 digest is stored.
A principal is ``kind:id`` (``owner``, ``user:telegram:123``, ``service:telegram-bot``).
Service accounts may act for a user (``X-Azella-On-Behalf-Of``) only when they
carry the ``delegate`` scope, and only for users permitted by the allowlist.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass, field

from azella_modules.common.db import Database, new_id, now

ALL_SCOPES = frozenset({
    'assistant', 'tasks', 'approvals', 'memory', 'knowledge', 'scheduler', 'models',
    'integrations', 'admin', 'audit', 'delegate', 'notifications',
})


@dataclass(frozen=True)
class Principal:
    id: str
    scopes: frozenset[str] = field(default_factory=frozenset)
    workspace: str = 'personal'
    is_owner: bool = False
    via: str | None = None  # service account that delegated, if any

    def can(self, scope: str) -> bool:
        return self.is_owner or 'admin' in self.scopes or scope in self.scopes


class AuthError(PermissionError):
    pass


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class TokenStore:
    def __init__(self, db: Database):
        self.db = db
        db.executescript('''
        CREATE TABLE IF NOT EXISTS api_tokens (
            id TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE, principal TEXT NOT NULL,
            scopes TEXT NOT NULL, workspace TEXT NOT NULL, owner INTEGER NOT NULL DEFAULT 0,
            label TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, expires_at REAL,
            revoked_at REAL, last_used_at REAL);
        CREATE TABLE IF NOT EXISTS user_allowlist (
            principal TEXT PRIMARY KEY, workspace TEXT NOT NULL, scopes TEXT NOT NULL,
            added_at REAL NOT NULL);
        ''')

    def issue(self, principal: str, scopes: set[str] | frozenset[str], *, workspace: str = 'personal',
              owner: bool = False, label: str = '', ttl_seconds: float | None = None) -> tuple[str, str]:
        unknown = set(scopes) - ALL_SCOPES
        if unknown:
            raise ValueError(f'Unknown scopes: {sorted(unknown)}')
        token = 'azt_' + secrets.token_urlsafe(32)
        token_id = new_id('tok_')
        self.db.execute('INSERT INTO api_tokens(id,digest,principal,scopes,workspace,owner,label,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)',
                        (token_id, _digest(token), principal, ','.join(sorted(scopes)), workspace, int(owner), label,
                         now(), now() + ttl_seconds if ttl_seconds else None))
        return token_id, token

    def revoke(self, token_id: str) -> bool:
        return self.db.execute('UPDATE api_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL', (now(), token_id)) > 0

    def list(self) -> list[dict]:
        return self.db.query('SELECT id,principal,scopes,workspace,owner,label,created_at,expires_at,revoked_at,last_used_at FROM api_tokens ORDER BY created_at')

    def authenticate(self, token: str | None) -> Principal:
        if not token or not token.startswith('azt_'):
            raise AuthError('Missing or malformed token')
        row = self.db.one('SELECT * FROM api_tokens WHERE digest=?', (_digest(token),))
        if not row or not hmac.compare_digest(row['digest'], _digest(token)):
            raise AuthError('Unknown token')
        if row['revoked_at'] is not None:
            raise AuthError('Token revoked')
        if row['expires_at'] is not None and row['expires_at'] < now():
            raise AuthError('Token expired')
        self.db.execute('UPDATE api_tokens SET last_used_at=? WHERE id=?', (now(), row['id']))
        scopes = frozenset(s for s in row['scopes'].split(',') if s)
        return Principal(row['principal'], scopes, row['workspace'], bool(row['owner']))

    # --- user allowlist used for delegated (bot) access -------------------
    def allow_user(self, principal: str, *, workspace: str = 'public', scopes: set[str] | None = None) -> None:
        scopes = scopes or {'assistant', 'tasks'}
        unknown = set(scopes) - ALL_SCOPES
        if unknown or 'admin' in scopes or 'delegate' in scopes:
            raise ValueError('Allowlisted users cannot receive admin or delegate scopes')
        self.db.execute('DELETE FROM user_allowlist WHERE principal=?', (principal,))
        self.db.execute('INSERT INTO user_allowlist(principal,workspace,scopes,added_at) VALUES(?,?,?,?)',
                        (principal, workspace, ','.join(sorted(scopes)), now()))

    def disallow_user(self, principal: str) -> bool:
        return self.db.execute('DELETE FROM user_allowlist WHERE principal=?', (principal,)) > 0

    def allowed_users(self) -> list[dict]:
        return self.db.query('SELECT * FROM user_allowlist ORDER BY principal')

    def delegate(self, service: Principal, on_behalf_of: str, owner_ids: set[str]) -> Principal:
        """Resolve the effective principal when a bot acts for one of its users."""
        if 'delegate' not in service.scopes:
            raise AuthError('Service account cannot act on behalf of users')
        if on_behalf_of in owner_ids:
            # The owner keeps owner rights through the bot only when the service
            # account itself is allowed to reach the owner's private workspace.
            return Principal(on_behalf_of, service.scopes - {'delegate', 'admin'}, service.workspace,
                             is_owner=service.workspace != 'public', via=service.id)
        row = self.db.one('SELECT * FROM user_allowlist WHERE principal=?', (on_behalf_of,))
        if not row:
            raise AuthError('User is not on the allowlist')
        scopes = frozenset(s for s in row['scopes'].split(',') if s) & service.scopes
        return Principal(on_behalf_of, scopes, row['workspace'], False, via=service.id)


def owner_ids_from_env() -> set[str]:
    raw = os.getenv('AZELLA_OWNER_PRINCIPALS', '')
    return {p.strip() for p in raw.split(',') if p.strip()}
