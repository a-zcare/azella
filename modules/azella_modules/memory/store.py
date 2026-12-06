"""Azella Memory: long-term personal memory with full-text and semantic search.

Every record belongs to (instance, workspace, user). Queries always filter on
all three, so users, workspaces and Azella instances never see each other's
memories. Content that looks like a credential is refused.
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from collections.abc import Awaitable, Callable

from azella_modules.common.db import Database, fts_query, new_id, now
from azella_modules.security.secrets import find_secrets

KINDS = ('profile', 'fact', 'preference', 'conversation', 'task', 'project', 'document', 'reminder',
         'temporary', 'long_term')
DEFAULT_TTL = {'temporary': 24 * 3600, 'conversation': 90 * 24 * 3600}
MAX_CONTENT = 4000

Embedder = Callable[[list[str]], Awaitable[list[list[float]]]]


class SecretRejected(ValueError):
    pass


class MemoryDisabled(PermissionError):
    pass


@dataclass(frozen=True)
class Scope:
    user: str
    workspace: str = 'personal'
    instance: str = ''

    def resolved(self) -> Scope:
        return Scope(self.user, self.workspace, self.instance or os.getenv('AZELLA_INSTANCE_ID', 'default'))


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class MemoryStore:
    def __init__(self, db: Database, embedder: Embedder | None = None, embedding_model: str = ''):
        self.db = db
        self.embedder = embedder
        self.embedding_model = embedding_model
        self.migrate()

    def migrate(self) -> None:
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS memories (
            id TEXT PRIMARY KEY, instance TEXT NOT NULL, workspace TEXT NOT NULL, user_id TEXT NOT NULL,
            kind TEXT NOT NULL, content TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
            confirmed INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL,
            expires_at REAL, embedding TEXT, embedding_model TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS memories_scope ON memories(instance, workspace, user_id, kind);
        CREATE TABLE IF NOT EXISTS memory_settings (
            instance TEXT NOT NULL, workspace TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL,
            updated_at REAL NOT NULL, PRIMARY KEY (instance, workspace, user_id));
        ''')
        if self.db.fts:
            self.db.executescript('CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(id UNINDEXED, content, tags, tokenize="unicode61 remove_diacritics 2")')

    # -- settings ------------------------------------------------------------
    def enabled(self, scope: Scope) -> bool:
        s = scope.resolved()
        row = self.db.one('SELECT enabled FROM memory_settings WHERE instance=? AND workspace=? AND user_id=?',
                          (s.instance, s.workspace, s.user))
        return True if row is None else bool(row['enabled'])

    def set_enabled(self, scope: Scope, enabled: bool) -> None:
        s = scope.resolved()
        self.db.execute('DELETE FROM memory_settings WHERE instance=? AND workspace=? AND user_id=?', (s.instance, s.workspace, s.user))
        self.db.execute('INSERT INTO memory_settings VALUES(?,?,?,?,?)', (s.instance, s.workspace, s.user, int(enabled), now()))

    # -- write ---------------------------------------------------------------
    async def remember(self, scope: Scope, content: str, kind: str = 'fact', *, tags: list[str] | None = None,
                       source: str = '', confirmed: bool = False, ttl: float | None = None) -> dict:
        s = scope.resolved()
        if kind not in KINDS:
            raise ValueError(f'Unknown memory kind {kind!r}')
        content = (content or '').strip()
        if not content:
            raise ValueError('Memory content is empty')
        if len(content) > MAX_CONTENT:
            raise ValueError(f'Memory content is limited to {MAX_CONTENT} characters')
        found = find_secrets(content + ' ' + ' '.join(tags or []))
        if found:
            raise SecretRejected('Memory looks like it contains a secret (' + ', '.join(found) + '); it was not saved.')
        if not self.enabled(s):
            raise MemoryDisabled('Memory saving is turned off for this user and workspace.')
        ttl = ttl if ttl is not None else DEFAULT_TTL.get(kind)
        embedding = await self._embed(content)
        item = {'id': new_id('mem_'), 'instance': s.instance, 'workspace': s.workspace, 'user_id': s.user, 'kind': kind,
                'content': content, 'tags': ','.join(t.strip() for t in tags or [] if t.strip()), 'source': source[:200],
                'confirmed': int(confirmed), 'created_at': now(), 'updated_at': now(),
                'expires_at': now() + ttl if ttl else None,
                'embedding': json.dumps(embedding) if embedding else None,
                'embedding_model': self.embedding_model if embedding else ''}
        cols = ','.join(item)
        self.db.execute(f'INSERT INTO memories({cols}) VALUES({",".join("?" * len(item))})', tuple(item.values()))
        if self.db.fts:
            self.db.execute('INSERT INTO memories_fts(id, content, tags) VALUES(?,?,?)', (item['id'], content, item['tags']))
        return self._public(item)

    async def update(self, scope: Scope, memory_id: str, *, content: str | None = None, tags: list[str] | None = None,
                     confirmed: bool | None = None, kind: str | None = None) -> dict:
        current = self.get(scope, memory_id)
        if current is None:
            raise KeyError(memory_id)
        new_content = (content if content is not None else current['content']).strip()
        new_tags = ','.join(tags) if tags is not None else current['tags']
        if find_secrets(new_content + ' ' + new_tags):
            raise SecretRejected('Updated memory looks like it contains a secret; it was not saved.')
        if kind is not None and kind not in KINDS:
            raise ValueError(f'Unknown memory kind {kind!r}')
        embedding = await self._embed(new_content) if content is not None else None
        s = scope.resolved()
        self.db.execute('UPDATE memories SET content=?, tags=?, confirmed=?, kind=?, updated_at=?, '
                        'embedding=COALESCE(?, embedding) WHERE id=? AND instance=? AND workspace=? AND user_id=?',
                        (new_content, new_tags, int(confirmed if confirmed is not None else current['confirmed']),
                         kind or current['kind'], now(), json.dumps(embedding) if embedding else None,
                         memory_id, s.instance, s.workspace, s.user))
        if self.db.fts:
            self.db.execute('DELETE FROM memories_fts WHERE id=?', (memory_id,))
            self.db.execute('INSERT INTO memories_fts(id, content, tags) VALUES(?,?,?)', (memory_id, new_content, new_tags))
        return self.get(scope, memory_id)

    def delete(self, scope: Scope, memory_id: str) -> bool:
        s = scope.resolved()
        deleted = self.db.execute('DELETE FROM memories WHERE id=? AND instance=? AND workspace=? AND user_id=?',
                                  (memory_id, s.instance, s.workspace, s.user)) > 0
        if deleted and self.db.fts:
            self.db.execute('DELETE FROM memories_fts WHERE id=?', (memory_id,))
        return deleted

    def forget_all(self, scope: Scope, kind: str | None = None) -> int:
        s = scope.resolved()
        ids = [r['id'] for r in self.list(s, kind=kind, limit=100000)]
        for memory_id in ids:
            self.delete(s, memory_id)
        return len(ids)

    def purge_expired(self) -> int:
        rows = self.db.query('SELECT id FROM memories WHERE expires_at IS NOT NULL AND expires_at < ?', (now(),))
        for r in rows:
            self.db.execute('DELETE FROM memories WHERE id=?', (r['id'],))
            if self.db.fts:
                self.db.execute('DELETE FROM memories_fts WHERE id=?', (r['id'],))
        return len(rows)

    # -- read ----------------------------------------------------------------
    def get(self, scope: Scope, memory_id: str) -> dict | None:
        s = scope.resolved()
        row = self.db.one('SELECT * FROM memories WHERE id=? AND instance=? AND workspace=? AND user_id=?',
                          (memory_id, s.instance, s.workspace, s.user))
        return self._public(row) if row else None

    def list(self, scope: Scope, kind: str | None = None, limit: int = 100, offset: int = 0) -> list[dict]:
        s = scope.resolved()
        params: list = [s.instance, s.workspace, s.user, now()]
        extra = ''
        if kind:
            extra = ' AND kind=?'
            params.append(kind)
        rows = self.db.query('SELECT * FROM memories WHERE instance=? AND workspace=? AND user_id=? '
                             f'AND (expires_at IS NULL OR expires_at > ?){extra} ORDER BY updated_at DESC LIMIT ? OFFSET ?',
                             (*params, limit, offset))
        return [self._public(r) for r in rows]

    async def search(self, scope: Scope, query: str, limit: int = 8, kinds: list[str] | None = None,
                     semantic: bool = True) -> list[dict]:
        s = scope.resolved()
        scored: dict[str, tuple[float, dict]] = {}
        for rank, row in enumerate(self._text_search(s, query, limit * 3)):
            scored[row['id']] = (1.0 / (1 + rank), row)
        if semantic and self.embedder:
            qv = await self._embed(query)
            if qv:
                rows = self.db.query('SELECT * FROM memories WHERE instance=? AND workspace=? AND user_id=? AND embedding IS NOT NULL '
                                     'AND embedding_model=? AND (expires_at IS NULL OR expires_at > ?) ORDER BY updated_at DESC LIMIT 5000',
                                     (s.instance, s.workspace, s.user, self.embedding_model, now()))
                for row in rows:
                    sim = _cosine(qv, json.loads(row['embedding']))
                    if sim > 0.2:
                        prev = scored.get(row['id'], (0.0, row))[0]
                        scored[row['id']] = (prev + sim, row)
        results = sorted(scored.values(), key=lambda x: x[0], reverse=True)
        out = []
        for score, row in results:
            if kinds and row['kind'] not in kinds:
                continue
            item = self._public(row)
            item['score'] = round(score, 4)
            out.append(item)
            if len(out) >= limit:
                break
        return out

    def _text_search(self, s: Scope, query: str, limit: int) -> list[dict]:
        if self.db.kind == 'postgres':
            return self.db.query("SELECT * FROM memories WHERE instance=? AND workspace=? AND user_id=? "
                                 "AND (expires_at IS NULL OR expires_at > ?) AND to_tsvector('simple', content || ' ' || tags) "
                                 "@@ plainto_tsquery('simple', ?) ORDER BY ts_rank(to_tsvector('simple', content || ' ' || tags), "
                                 "plainto_tsquery('simple', ?)) DESC LIMIT ?", (s.instance, s.workspace, s.user, now(), query, query, limit))
        if self.db.fts:
            q = fts_query(query)
            if not q:
                return []
            return self.db.query('SELECT m.* FROM memories_fts f JOIN memories m ON m.id=f.id WHERE memories_fts MATCH ? '
                                 'AND m.instance=? AND m.workspace=? AND m.user_id=? AND (m.expires_at IS NULL OR m.expires_at > ?) '
                                 'ORDER BY bm25(memories_fts) LIMIT ?', (q, s.instance, s.workspace, s.user, now(), limit))
        terms = [t for t in query.lower().split() if t][:6]
        if not terms:
            return []
        clause = ' OR '.join('LOWER(content) LIKE ?' for _ in terms)
        return self.db.query(f'SELECT * FROM memories WHERE instance=? AND workspace=? AND user_id=? AND ({clause}) LIMIT ?',
                             (s.instance, s.workspace, s.user, *[f'%{t}%' for t in terms], limit))

    def export(self, scope: Scope) -> dict:
        s = scope.resolved()
        return {'format': 'azella-memory-export/1', 'exported_at': now(), 'instance': s.instance,
                'workspace': s.workspace, 'user': s.user, 'enabled': self.enabled(s),
                'memories': self.list(s, limit=1_000_000)}

    async def import_(self, scope: Scope, data: dict) -> int:
        if data.get('format') != 'azella-memory-export/1':
            raise ValueError('Unsupported memory export format')
        count = 0
        for m in data.get('memories', []):
            await self.remember(scope, m['content'], m.get('kind', 'fact'), tags=[t for t in m.get('tags', '').split(',') if t],
                                source=m.get('source', 'import'), confirmed=bool(m.get('confirmed')))
            count += 1
        return count

    def stats(self) -> dict:
        rows = self.db.query('SELECT kind, COUNT(*) AS n FROM memories GROUP BY kind')
        return {r['kind']: r['n'] for r in rows}

    async def _embed(self, text: str) -> list[float] | None:
        if not self.embedder:
            return None
        try:
            vectors = await self.embedder([text])
            return vectors[0] if vectors else None
        except Exception:
            return None  # semantic search degrades to full-text when embeddings fail

    @staticmethod
    def _public(row: dict) -> dict:
        item = {k: v for k, v in dict(row).items() if k not in ('embedding',)}
        item['confirmed'] = bool(item.get('confirmed'))
        return item
