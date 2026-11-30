"""Offline, restartable catalog reformat jobs. Never edits Telegram publications.

The caller must authorize its actor before invoking this maintenance API. A plan
is immutable; confirmation is bound to its digest. No provider/network calls occur.
"""
from contextlib import contextmanager
import difflib
import json
import os
from pathlib import Path
import sqlite3
import uuid

from azella_core.catalog import duplicate, encoded, fingerprint
from azella.media import MediaError, photo_for
from azella.templates import registry


class ReformatError(ValueError):
    pass


DDL = (
    '''CREATE TABLE IF NOT EXISTS reformat_jobs (
        id TEXT PRIMARY KEY, status TEXT NOT NULL, digest TEXT NOT NULL,
        backup TEXT, actor_id INTEGER NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP)''',
    '''CREATE UNIQUE INDEX IF NOT EXISTS reformat_one_active ON reformat_jobs((1))
        WHERE status IN ('preview','running','paused')''',
    '''CREATE TABLE IF NOT EXISTS reformat_entries (
        job_id TEXT NOT NULL REFERENCES reformat_jobs(id), item_id INTEGER NOT NULL,
        category TEXT NOT NULL, base_title TEXT NOT NULL, base_payload TEXT NOT NULL,
        proposed TEXT NOT NULL, status TEXT NOT NULL, issues TEXT NOT NULL,
        PRIMARY KEY(job_id,item_id))''',
    '''CREATE TABLE IF NOT EXISTS reformat_audit (
        id INTEGER PRIMARY KEY, job_id TEXT NOT NULL, actor_id INTEGER NOT NULL,
        action TEXT NOT NULL, details TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP)''',
)


class CatalogReformatter:
    def __init__(self, database, *, media_dir=None):
        self.path = Path(database).resolve(strict=True)
        self.media_dir = media_dir
        with self._db() as db:
            for sql in DDL:
                db.execute(sql)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _job(db, job_id):
        row = db.execute('SELECT * FROM reformat_jobs WHERE id=?', (job_id,)).fetchone()
        if row is None:
            raise ReformatError('Unknown reformat job')
        return row

    @staticmethod
    def _audit(db, job, action, details=None):
        db.execute('INSERT INTO reformat_audit(job_id,actor_id,action,details) VALUES(?,?,?,?)',
                   (job['id'], job['actor_id'], action, encoded(details or {})))

    def analyze(self, *, actor_id):
        if type(actor_id) is not int or actor_id <= 0:
            raise ReformatError('An authorized actor ID is required')
        with self._db() as db:
            if db.execute("SELECT 1 FROM reformat_jobs WHERE status IN ('preview','running','paused')").fetchone():
                raise ReformatError('Another reformat job is active')
            rows = list(db.execute('SELECT id,category,title,payload FROM items ORDER BY id'))
            decoded = {}
            for row in rows:
                try:
                    value = json.loads(row['payload'])
                    if isinstance(value, dict):
                        decoded[row['id']] = value | {'category': row['category'], 'title': row['title']}
                except (ValueError, TypeError):
                    pass
            plan = []
            for row in rows:
                issues, proposed = [], row['payload']
                try:
                    payload = registry.prepare(row['category'], json.loads(row['payload']), row['title'])
                    photo_for(payload, self.media_dir)
                    proposed = encoded(payload)
                    if any(other_id != row['id'] and duplicate(payload, other)
                           for other_id, other in decoded.items()):
                        issues.append('duplicate_identity')
                except (ValueError, TypeError, MediaError, OSError) as exc:
                    issues.append('invalid_record_or_media:' + type(exc).__name__)
                status = 'blocked' if issues else ('pending' if proposed != row['payload'] or json.loads(proposed)['title'] != row['title'] else 'unchanged')
                plan.append((row['id'], row['category'], row['title'], row['payload'], proposed, status, encoded(issues)))
            job_id, digest = uuid.uuid4().hex, fingerprint(plan)
            db.execute('INSERT INTO reformat_jobs(id,status,digest,actor_id) VALUES(?,?,?,?)', (job_id, 'preview', digest, actor_id))
            db.executemany('INSERT INTO reformat_entries VALUES(?,?,?,?,?,?,?,?)', [(job_id, *entry) for entry in plan])
            self._audit(db, self._job(db, job_id), 'analyzed', {'records': len(plan)})
        return self.report(job_id)

    def preview(self, job_id):
        with self._db() as db:
            self._job(db, job_id)
            return [dict(row) | {'diff': '\n'.join(difflib.unified_diff(
                row['base_payload'].splitlines(), row['proposed'].splitlines(), fromfile='before', tofile='after', lineterm=''))}
                for row in db.execute('SELECT * FROM reformat_entries WHERE job_id=? ORDER BY item_id', (job_id,))]

    def report(self, job_id):
        with self._db() as db:
            job = dict(self._job(db, job_id))
            job['counts'] = dict(db.execute('SELECT status,COUNT(*) FROM reformat_entries WHERE job_id=? GROUP BY status', (job_id,)))
            return job

    def confirm(self, job_id, *, digest, confirmed=False):
        if confirmed is not True:
            raise ReformatError('Explicit confirmation is required')
        with self._db() as db:
            job = self._job(db, job_id)
            if digest != job['digest']:
                raise ReformatError('Preview digest mismatch')
            if job['status'] != 'preview':
                raise ReformatError('Only a preview can be confirmed')
            if db.execute("SELECT 1 FROM reformat_entries WHERE job_id=? AND status='blocked'", (job_id,)).fetchone():
                raise ReformatError('Resolve blocked records and create a new preview')
        # Backup API on a separate, committed reader. No write lock during backup.
        backup_dir = self.path.parent / 'backups'
        if backup_dir.is_symlink():
            raise ReformatError('Backup directory cannot be a symlink')
        backup_dir.mkdir(mode=0o700, exist_ok=True)
        backup = backup_dir / (self.path.name + '.reformat-' + job_id + '.sqlite3')
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        try:
            with sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True) as src, sqlite3.connect(backup) as dest:
                src.backup(dest)
                if dest.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                    raise ReformatError('Backup verification failed')
            with self._db() as db:
                job = self._job(db, job_id)
                if job['status'] != 'preview':
                    raise ReformatError('Job state changed during backup')
                db.execute("UPDATE reformat_jobs SET status='running',backup=? WHERE id=?", (str(backup), job_id))
                self._audit(db, job, 'confirmed', {'backup': str(backup), 'digest': digest})
        except BaseException:
            # Preserve backup artifacts for diagnosis; never overwrite another file.
            raise
        return self.report(job_id)

    def batch(self, job_id, *, limit=50):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ReformatError('Batch size must be between 1 and 1000')
        with self._db() as db:
            job = self._job(db, job_id)
            if job['status'] == 'completed':
                return self._counts(db, job_id)
            if job['status'] != 'running':
                raise ReformatError('Job must be running')
            rows = list(db.execute("SELECT * FROM reformat_entries WHERE job_id=? AND status='pending' ORDER BY item_id LIMIT ?", (job_id, limit)))
            for entry in rows:
                current = db.execute('SELECT category,title,payload FROM items WHERE id=?', (entry['item_id'],)).fetchone()
                if current is None or tuple(current) != (entry['category'], entry['base_title'], entry['base_payload']):
                    db.execute("UPDATE reformat_entries SET status='conflict' WHERE job_id=? AND item_id=?", (job_id, entry['item_id']))
                    self._audit(db, job, 'conflict', {'item_id': entry['item_id']})
                    continue
                # Recheck duplicates against live data before each mutation.
                proposed = json.loads(entry['proposed'])
                if any(duplicate(proposed, json.loads(other['payload']) | {'category': other['category'], 'title': other['title']})
                       for other in db.execute('SELECT category,title,payload FROM items WHERE id!=?', (entry['item_id'],))):
                    db.execute("UPDATE reformat_entries SET status='conflict' WHERE job_id=? AND item_id=?", (job_id, entry['item_id']))
                    self._audit(db, job, 'conflict', {'item_id': entry['item_id'], 'reason': 'duplicate'})
                    continue
                db.execute('UPDATE items SET title=?,payload=? WHERE id=?', (proposed['title'], entry['proposed'], entry['item_id']))
                db.execute("UPDATE reformat_entries SET status='applied' WHERE job_id=? AND item_id=?", (job_id, entry['item_id']))
                self._audit(db, job, 'applied', {'item_id': entry['item_id']})
            if not db.execute("SELECT 1 FROM reformat_entries WHERE job_id=? AND status='pending'", (job_id,)).fetchone():
                db.execute("UPDATE reformat_jobs SET status=? WHERE id=?", ('needs_review' if self._counts(db, job_id).get('conflict') else 'completed', job_id))
            return self._counts(db, job_id)

    @staticmethod
    def _counts(db, job_id):
        return dict(db.execute('SELECT status,COUNT(*) FROM reformat_entries WHERE job_id=? GROUP BY status', (job_id,)))

    def control(self, job_id, action):
        transitions = {'pause': ('running', 'paused'), 'resume': ('paused', 'running')}
        with self._db() as db:
            job = self._job(db, job_id)
            if action == 'cancel' and job['status'] in {'preview', 'running', 'paused', 'needs_review'}:
                target = 'cancelled'
            elif action in transitions and job['status'] == transitions[action][0]:
                target = transitions[action][1]
            else:
                raise ReformatError('Invalid job transition')
            db.execute('UPDATE reformat_jobs SET status=? WHERE id=?', (target, job_id))
            self._audit(db, job, action)
        return self.report(job_id)

    def rollback(self, job_id, *, confirmed=False):
        """Restore only this job's applied values; preserve concurrent user edits."""
        if confirmed is not True:
            raise ReformatError('Explicit rollback confirmation is required')
        with self._db() as db:
            job = self._job(db, job_id)
            if job['status'] not in {'completed', 'cancelled', 'needs_review', 'rolled_back'}:
                raise ReformatError('Stop the job before rollback')
            for entry in db.execute("SELECT * FROM reformat_entries WHERE job_id=? AND status='applied'", (job_id,)).fetchall():
                proposed = json.loads(entry['proposed'])
                cur = db.execute('UPDATE items SET title=?,payload=? WHERE id=? AND category=? AND title=? AND payload=?',
                    (entry['base_title'], entry['base_payload'], entry['item_id'], entry['category'], proposed['title'], entry['proposed']))
                status = 'rolled_back' if cur.rowcount else 'rollback_conflict'
                db.execute('UPDATE reformat_entries SET status=? WHERE job_id=? AND item_id=?', (status, job_id, entry['item_id']))
                self._audit(db, job, status, {'item_id': entry['item_id']})
            db.execute("UPDATE reformat_jobs SET status='rolled_back' WHERE id=?", (job_id,))
        return self.report(job_id)
