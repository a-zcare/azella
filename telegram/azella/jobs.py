"""Durable SQLite jobs; payloads contain IDs/options, never credentials.

Irreversible external handlers need provider idempotency. They default to uncertain
when a lease expires so a restart never blindly repeats a publication or charge.
"""
import asyncio
from contextlib import contextmanager
import inspect
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time

TERMINAL = ('succeeded', 'failed', 'cancelled', 'uncertain')
DDL = '''CREATE TABLE IF NOT EXISTS durable_jobs(
 id INTEGER PRIMARY KEY,kind TEXT NOT NULL,idempotency_key TEXT NOT NULL,payload TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','running','succeeded','failed','cancelled','uncertain')),
 retry_safe INTEGER NOT NULL DEFAULT 0,attempts INTEGER NOT NULL DEFAULT 0,max_attempts INTEGER NOT NULL,
 available REAL NOT NULL,lease_until REAL,lease_token TEXT,cancel_requested INTEGER NOT NULL DEFAULT 0,
 created REAL NOT NULL,updated REAL NOT NULL,result TEXT,error TEXT,UNIQUE(kind,idempotency_key));
 CREATE INDEX IF NOT EXISTS durable_jobs_ready ON durable_jobs(status,available,id);
 CREATE INDEX IF NOT EXISTS durable_jobs_leases ON durable_jobs(status,lease_until);'''


def queue_path(database):
    return Path(os.getenv('AZELLA_JOB_DATABASE') or str(database) + '.jobs.sqlite3')


def _json(value):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    if len(text.encode()) > 65536:
        raise ValueError('Job metadata exceeds 64 KiB; store records separately')
    return text


class JobQueue:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise ValueError('Queue database cannot be a symlink')
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        self.path.chmod(0o600)
        with self._db() as db:
            db.executescript(DDL)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA busy_timeout=5000')
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def enqueue(self, kind, key, payload=None, *, retry_safe=False, max_attempts=3, available=None):
        if not isinstance(kind, str) or not 1 <= len(kind) <= 80 or not isinstance(key, str) or not 1 <= len(key) <= 256:
            raise ValueError('Invalid job kind or idempotency key')
        if type(max_attempts) is not int or not 1 <= max_attempts <= 20:
            raise ValueError('Attempts must be 1–20')
        encoded = _json({} if payload is None else payload)
        now = time.time()
        with self._db() as db:
            existing = db.execute('SELECT id,payload FROM durable_jobs WHERE kind=? AND idempotency_key=?', (kind, key)).fetchone()
            if existing:
                if existing['payload'] != encoded:
                    raise ValueError('Idempotency key already belongs to another payload')
                return existing['id']
            return db.execute('''INSERT INTO durable_jobs(kind,idempotency_key,payload,retry_safe,max_attempts,available,created,updated)
                 VALUES(?,?,?,?,?,?,?,?)''', (kind, key, encoded, int(retry_safe), max_attempts, now if available is None else float(available), now, now)).lastrowid

    @staticmethod
    def _decode(row):
        if not row:
            return None
        value = dict(row)
        value['payload'] = json.loads(value['payload'])
        if value['result'] is not None:
            value['result'] = json.loads(value['result'])
        return value

    def claim(self, kinds, *, lease_seconds=120):
        kinds = tuple(kinds)
        if not kinds:
            return None
        if not 5 <= lease_seconds <= 3600:
            raise ValueError('Lease must be 5–3600 seconds')
        now = time.time()
        with self._db() as db:
            db.execute('''UPDATE durable_jobs SET status=CASE
                WHEN retry_safe=0 THEN 'uncertain'
                WHEN cancel_requested=1 THEN 'cancelled'
                WHEN attempts>=max_attempts THEN 'failed' ELSE 'queued' END,
                lease_until=NULL,lease_token=NULL,updated=?,error='LeaseExpired'
                WHERE status='running' AND lease_until<=?''', (now, now))
            row = db.execute('SELECT * FROM durable_jobs WHERE status=\'queued\' AND available<=? AND kind IN (' + ','.join('?' for _ in kinds) + ') ORDER BY available,id LIMIT 1', (now, *kinds)).fetchone()
            if row is None:
                return None
            token = secrets.token_hex(24)
            db.execute("UPDATE durable_jobs SET status='running',attempts=attempts+1,lease_token=?,lease_until=?,updated=? WHERE id=?", (token, now + lease_seconds, now, row['id']))
            return self._decode(db.execute('SELECT * FROM durable_jobs WHERE id=?', (row['id'],)).fetchone())

    def renew(self, ident, token, *, lease_seconds=120):
        if not 5 <= lease_seconds <= 3600:
            raise ValueError('Lease must be 5–3600 seconds')
        now = time.time()
        with self._db() as db:
            return bool(db.execute("UPDATE durable_jobs SET lease_until=?,updated=? WHERE id=? AND lease_token=? AND status='running' AND lease_until>?", (now + lease_seconds, now, ident, token, now)).rowcount)

    def complete(self, ident, token, result=None):
        encoded = _json(result)
        with self._db() as db:
            return bool(db.execute("UPDATE durable_jobs SET status='succeeded',result=?,lease_token=NULL,lease_until=NULL,updated=? WHERE id=? AND lease_token=? AND status='running' AND lease_until>?", (encoded, time.time(), ident, token, time.time())).rowcount)

    def fail(self, ident, token, error):
        label = type(error).__name__ if isinstance(error, BaseException) else 'JobFailed'
        now = time.time()
        with self._db() as db:
            row = db.execute("SELECT * FROM durable_jobs WHERE id=? AND lease_token=? AND status='running' AND lease_until>?", (ident, token, now)).fetchone()
            if row is None:
                return False
            # Cancellation cannot prove that a non-idempotent external side effect did not happen.
            state = 'uncertain' if not row['retry_safe'] else 'cancelled' if row['cancel_requested'] else 'queued' if row['attempts'] < row['max_attempts'] else 'failed'
            delay = min(3600, 5 * 2 ** (row['attempts'] - 1))
            db.execute('UPDATE durable_jobs SET status=?,error=?,available=?,lease_token=NULL,lease_until=NULL,updated=? WHERE id=?', (state, label, now + delay, now, ident))
            return True

    def cancel(self, ident):
        with self._db() as db:
            return bool(db.execute("UPDATE durable_jobs SET cancel_requested=1,status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END,updated=? WHERE id=? AND status IN ('queued','running')", (time.time(), ident)).rowcount)

    def defer(self, ident, token, seconds=60):
        """A paused admission never consumes an execution attempt."""
        with self._db() as db:
            return bool(db.execute("UPDATE durable_jobs SET status=CASE WHEN cancel_requested=1 THEN 'cancelled' ELSE 'queued' END,available=?,attempts=MAX(0,attempts-1),lease_token=NULL,lease_until=NULL,updated=? WHERE id=? AND lease_token=? AND status='running' AND lease_until>?",(time.time()+max(1,seconds),time.time(),ident,token,time.time())).rowcount)

    def cancellation_requested(self, ident, token):
        with self._db() as db:
            row = db.execute("SELECT cancel_requested FROM durable_jobs WHERE id=? AND lease_token=? AND status='running' AND lease_until>?", (ident, token, time.time())).fetchone()
            return row is None or bool(row['cancel_requested'])

    def get(self, ident):
        with self._db() as db:
            return self._decode(db.execute('SELECT * FROM durable_jobs WHERE id=?', (ident,)).fetchone())

    def summary(self):
        with self._db() as db:
            return {row['status']: row['count'] for row in db.execute('SELECT status,count(*) AS count FROM durable_jobs GROUP BY status')}

    def list(self, *, limit=50, status=None):
        if type(limit) is not int or not 1 <= limit <= 200 or status not in (None, 'queued', 'running', *TERMINAL):
            raise ValueError('Invalid job filter')
        with self._db() as db:
            query = 'SELECT * FROM durable_jobs' + (' WHERE status=?' if status else '') + ' ORDER BY id DESC LIMIT ?'
            return [self._decode(row) for row in db.execute(query, (status, limit) if status else (limit,))]


async def run_one(queue, handlers, *, lease_seconds=120, allowed=None):
    """Execute only registered handlers and renew leases while work is running."""
    job = await asyncio.to_thread(queue.claim, handlers, lease_seconds=lease_seconds)
    if job is None:
        return False
    if (allowed is not None and not await allowed(job['kind'])) or await asyncio.to_thread(queue.cancellation_requested,job['id'],job['lease_token']):
        await asyncio.to_thread(queue.defer,job['id'],job['lease_token'])
        return False
    async def heartbeat():
        while True:
            await asyncio.sleep(lease_seconds / 3)
            if not await asyncio.to_thread(queue.renew, job['id'], job['lease_token'], lease_seconds=lease_seconds):
                return
    beat = asyncio.create_task(heartbeat())
    try:
        handler = handlers[job['kind']]
        if inspect.iscoroutinefunction(handler):
            result = await handler(job)
        else:
            result = await asyncio.to_thread(handler, job)
        await asyncio.to_thread(queue.complete, job['id'], job['lease_token'], result)
    except asyncio.CancelledError:
        # A thread may still be working; leave its lease to avoid early retry.
        raise
    except Exception as exc:
        await asyncio.to_thread(queue.fail, job['id'], job['lease_token'], exc)
    finally:
        beat.cancel()
        await asyncio.gather(beat, return_exceptions=True)
    return True


async def worker(queue, handlers, *, concurrency=1, allowed=None, interval=2):
    if type(concurrency) is not int or not 1 <= concurrency <= 4 or interval < .1:
        raise ValueError('Queue concurrency must be 1–4')
    async def consume():
        import logging
        failures=0
        while True:
            try:
                permitted = handlers if allowed is None else {kind: handler for kind, handler in handlers.items() if await allowed(kind)}
                ran=await run_one(queue, permitted, allowed=allowed)
                failures=0
                if not ran:await asyncio.sleep(interval)
            except asyncio.CancelledError:raise
            except Exception as exc:
                # Transient storage/admission errors must not permanently kill
                # every consumer. Existing leases still fence interrupted work.
                logging.getLogger('azella.jobs').warning('job_worker_iteration_failed %s',type(exc).__name__)
                failures+=1
                await asyncio.sleep(min(60,interval*2**min(failures,5)))
    tasks = [asyncio.create_task(consume()) for _ in range(concurrency)]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def inspect_queue(path):
    """Read-only health inspection never creates a queue or runs migrations."""
    path=Path(path)
    if not path.is_file():return {}
    with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=1) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='durable_jobs'").fetchone():return {}
        return dict(db.execute('SELECT status,count(*) FROM durable_jobs GROUP BY status'))
