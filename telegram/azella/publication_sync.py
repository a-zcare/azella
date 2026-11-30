"""Explicit edits of known existing bot publications; never sends or deletes.

Transport kind is supplied only after an operator verifies the existing Telegram
message. Telegram has no arbitrary message-read API; this evidence cannot be
inferred from legacy SQLite rows. Uncertain edits require manual reconciliation.
"""
import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3

from azella_core.catalog import encoded, fingerprint
from azella.permissions import PermissionService, Role
from azella.templates import registry


class PublicationSyncError(ValueError):
    pass


DDL = (
    '''CREATE TABLE IF NOT EXISTS publication_sync (
        chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, item_id INTEGER NOT NULL,
        topic_id INTEGER, kind TEXT NOT NULL CHECK(kind IN ('text','photo')),
        digest TEXT NOT NULL, snapshot TEXT NOT NULL, rendered TEXT NOT NULL,
        template_version TEXT NOT NULL, status TEXT NOT NULL
        CHECK(status IN ('pending','editing','synced','uncertain')),
        actor_id INTEGER NOT NULL, evidence TEXT NOT NULL,
        PRIMARY KEY(chat_id,message_id))''',
    '''CREATE TABLE IF NOT EXISTS publication_sync_audit (
        id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
        actor_id INTEGER NOT NULL, action TEXT NOT NULL, digest TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP)''',
)


class PublicationSync:
    def __init__(self, database, *, owner_id, admins=(), allowed_chats=()):
        self.path = Path(database).resolve(strict=True)
        self.permissions = PermissionService(self.path, owner_id, admins)
        self.allowed_chats = frozenset(allowed_chats)
        if any(type(chat) is not int or chat >= 0 for chat in self.allowed_chats):
            raise PublicationSyncError('Only explicitly configured group IDs are allowed')

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def initialize(self):
        """Additive schema, invoked only by an explicitly enabled maintenance flow."""
        with self._db() as db:
            for statement in DDL:
                db.execute(statement)

    def _authorize(self, actor_id, chat_id):
        if type(actor_id) is not int or actor_id <= 0 or chat_id not in self.allowed_chats:
            raise PermissionError('Publication scope is not authorized')
        if self.permissions.role(actor_id, chat_id) < Role.ADMIN:
            raise PermissionError('Catalog administrator required')

    @staticmethod
    def _source(db, chat_id, message_id, topic_id):
        row = db.execute('''SELECT p.item_id,p.chat_id,p.message_id,p.topic_id,i.category,i.title,i.payload
            FROM publications p JOIN items i ON i.id=p.item_id
            WHERE p.chat_id=? AND p.message_id=?''', (chat_id, message_id)).fetchone()
        if row is None or row['topic_id'] != topic_id:
            raise PublicationSyncError('Existing publication/topic mapping does not match')
        return dict(row)

    @staticmethod
    def _audit(db, row, actor, action):
        db.execute('INSERT INTO publication_sync_audit(chat_id,message_id,actor_id,action,digest) VALUES(?,?,?,?,?)',
                   (row['chat_id'], row['message_id'], actor, action, row['digest']))

    @staticmethod
    def _entry(db, chat_id, message_id):
        row = db.execute('SELECT * FROM publication_sync WHERE chat_id=? AND message_id=?', (chat_id, message_id)).fetchone()
        if row is None:
            raise PublicationSyncError('Create and review a preview first')
        return dict(row)

    def preview(self, *, actor_id, chat_id, message_id, topic_id, kind, evidence):
        self._authorize(actor_id, chat_id)
        if type(message_id) is not int or message_id <= 0 or kind not in {'text', 'photo'}:
            raise PublicationSyncError('Known message ID and verified text/photo kind required')
        if topic_id is not None and (type(topic_id) is not int or topic_id <= 0):
            raise PublicationSyncError('Invalid topic ID')
        if not isinstance(evidence, str) or not 8 <= len(evidence.strip()) <= 500:
            raise PublicationSyncError('Describe how existing message kind/topic were verified')
        with self._db() as db:
            source = self._source(db, chat_id, message_id, topic_id)
            payload = json.loads(source['payload'])
            rendered = registry.render(source['category'], payload | {'title': source['title']})
            # Conservative HTML length limit; no truncation of catalog facts.
            if len(rendered.encode('utf-16-le')) // 2 > (1024 if kind == 'photo' else 4096):
                raise PublicationSyncError('Rendered card exceeds Telegram transport limit')
            digest = fingerprint({'source': source, 'kind': kind, 'rendered': rendered, 'template': registry.version})
            existing = db.execute('SELECT * FROM publication_sync WHERE chat_id=? AND message_id=?', (chat_id, message_id)).fetchone()
            if existing:
                if existing['status'] in {'editing', 'uncertain'}:
                    raise PublicationSyncError('Reconcile the previous uncertain/in-progress edit first')
                if existing['digest'] == digest and existing['actor_id'] == actor_id:
                    return dict(existing)
            db.execute('''INSERT INTO publication_sync VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(chat_id,message_id) DO UPDATE SET item_id=excluded.item_id,topic_id=excluded.topic_id,
                kind=excluded.kind,digest=excluded.digest,snapshot=excluded.snapshot,rendered=excluded.rendered,
                template_version=excluded.template_version,status='pending',actor_id=excluded.actor_id,evidence=excluded.evidence''',
                (chat_id, message_id, source['item_id'], topic_id, kind, digest, encoded(source), rendered,
                 registry.version, 'pending', actor_id, evidence.strip()))
            row = self._entry(db, chat_id, message_id)
            self._audit(db, row, actor_id, 'preview')
            return row

    def status(self, *, actor_id, chat_id, message_id):
        self._authorize(actor_id, chat_id)
        with self._db() as db:
            return self._entry(db, chat_id, message_id)

    def _claim(self, actor_id, chat_id, message_id, digest):
        self._authorize(actor_id, chat_id)
        with self._db() as db:
            row = self._entry(db, chat_id, message_id)
            if row['digest'] != digest or row['actor_id'] != actor_id:
                raise PublicationSyncError('Preview digest or actor mismatch')
            source = self._source(db, chat_id, message_id, row['topic_id'])
            if encoded(source) != row['snapshot']:
                raise PublicationSyncError('Catalog or publication changed; review a new preview')
            if row['status'] == 'synced':
                return row
            if row['status'] != 'pending':
                raise PublicationSyncError('Edit requires manual reconciliation')
            db.execute("UPDATE publication_sync SET status='editing' WHERE chat_id=? AND message_id=?", (chat_id, message_id))
            self._audit(db, row, actor_id, 'editing')
            return row

    def _finish(self, row, state):
        with self._db() as db:
            current = self._entry(db, row['chat_id'], row['message_id'])
            if current['digest'] != row['digest'] or current['status'] != 'editing':
                raise PublicationSyncError('Edit claim changed unexpectedly')
            db.execute('UPDATE publication_sync SET status=? WHERE chat_id=? AND message_id=?',
                       (state, row['chat_id'], row['message_id']))
            self._audit(db, row, row['actor_id'], state)

    async def apply(self, bot, *, actor_id, chat_id, message_id, digest, confirmed=False, timeout=20):
        if confirmed is not True:
            raise PublicationSyncError('Explicit reviewed-preview confirmation required')
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < timeout <= 60:
            raise PublicationSyncError('Timeout must be between zero and 60 seconds')
        row = await asyncio.to_thread(self._claim, actor_id, chat_id, message_id, digest)
        if row['status'] == 'synced':
            return 'synced'
        try:
            async with asyncio.timeout(timeout):
                if row['kind'] == 'text':
                    await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=row['rendered'], parse_mode='HTML')
                else:
                    # Preserve the existing photo: no inferred image replacement.
                    await bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=row['rendered'], parse_mode='HTML')
        except BaseException:
            await asyncio.shield(asyncio.to_thread(self._finish, row, 'uncertain'))
            raise
        await asyncio.to_thread(self._finish, row, 'synced')
        return 'synced'

    def reconcile(self, *, actor_id, chat_id, message_id, digest, outcome, evidence, confirmed=False):
        """Operator verifies Telegram externally; retry only unlocks a new confirmed edit.

        Persisted editing after a crash is deliberately treated as uncertain here.
        Never call while the original process can still finish the edit.
        """
        self._authorize(actor_id, chat_id)
        if confirmed is not True or outcome not in {'synced', 'retry'}:
            raise PublicationSyncError('Explicit reconciliation outcome required')
        if not isinstance(evidence, str) or not 8 <= len(evidence.strip()) <= 500:
            raise PublicationSyncError('Manual Telegram verification evidence required')
        with self._db() as db:
            row = self._entry(db, chat_id, message_id)
            if row['digest'] != digest or row['status'] not in {'editing', 'uncertain'}:
                raise PublicationSyncError('Reconciliation digest/state mismatch')
            state = 'synced' if outcome == 'synced' else 'pending'
            db.execute('UPDATE publication_sync SET status=?,actor_id=?,evidence=? WHERE chat_id=? AND message_id=?',
                       (state, actor_id, evidence.strip(), chat_id, message_id))
            self._audit(db, row, actor_id, 'reconcile_' + outcome)
        return state
