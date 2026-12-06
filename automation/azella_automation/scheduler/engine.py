"""Azella Scheduler: one-off, interval and cron jobs that survive restarts.

* Each job stores its next run time (UTC epoch) in the database.
* A run is claimed with a conditional UPDATE (lease), so two scheduler
  processes never execute the same slot twice.
* After downtime a missed slot runs once (catch-up), never as a burst.
* Failures are retried with exponential backoff up to ``max_retries``; then the
  job continues on its normal schedule. Every run is recorded.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
from dataclasses import dataclass
from collections.abc import Awaitable, Callable
from zoneinfo import ZoneInfo

from azella_modules.common.db import Database, new_id, now

from azella_automation.tasks import WORKER_ID

log = logging.getLogger('azella.scheduler')
UTC = dt.UTC
MONTHS = {m: i for i, m in enumerate(['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'], 1)}
DAYS = {d: i for i, d in enumerate(['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'])}
ALIASES = {'@hourly': '0 * * * *', '@daily': '0 0 * * *', '@midnight': '0 0 * * *', '@weekly': '0 0 * * 0',
           '@monthly': '0 0 1 * *', '@yearly': '0 0 1 1 *', '@annually': '0 0 1 1 *'}


class CronError(ValueError):
    pass


def _field(spec: str, lo: int, hi: int, names: dict[str, int] | None = None) -> set[int]:
    values: set[int] = set()
    for part in spec.lower().split(','):
        step = 1
        if '/' in part:
            part, step_s = part.split('/', 1)
            if not step_s.isdigit() or int(step_s) < 1:
                raise CronError(f'Bad step in {spec!r}')
            step = int(step_s)
        if part in ('*', ''):
            start, end = lo, hi
        elif '-' in part:
            a, b = part.split('-', 1)
            start, end = _value(a, names), _value(b, names)
        else:
            start = _value(part, names)
            end = hi if step > 1 else start
        if not (lo <= start <= hi and lo <= end <= hi) or start > end:
            raise CronError(f'Value out of range in {spec!r}')
        values.update(range(start, end + 1, step))
    return values


def _value(token: str, names: dict[str, int] | None) -> int:
    if names and token in names:
        return names[token]
    if not token.isdigit():
        raise CronError(f'Bad cron value {token!r}')
    return int(token)


@dataclass(frozen=True)
class Cron:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    dom_any: bool
    dow_any: bool

    @classmethod
    def parse(cls, expr: str) -> Cron:
        expr = ALIASES.get(expr.strip().lower(), expr.strip())
        parts = expr.split()
        if len(parts) != 5:
            raise CronError('Cron needs five fields: minute hour day month weekday')
        dow = _field(parts[4], 0, 7, DAYS)
        if 7 in dow:
            dow = (dow - {7}) | {0}
        return cls(frozenset(_field(parts[0], 0, 59)), frozenset(_field(parts[1], 0, 23)), frozenset(_field(parts[2], 1, 31)),
                   frozenset(_field(parts[3], 1, 12, MONTHS)), frozenset(dow), parts[2] in ('*', '?'), parts[4] in ('*', '?'))

    def _day_ok(self, d: dt.date) -> bool:
        if d.month not in self.months:
            return False
        dom_ok = d.day in self.days
        dow_ok = (d.isoweekday() % 7) in self.weekdays
        if self.dom_any and self.dow_any:
            return True
        if self.dom_any:
            return dow_ok
        if self.dow_any:
            return dom_ok
        return dom_ok or dow_ok  # standard cron: either restriction matches

    def next_after(self, after: dt.datetime, tz: str = 'UTC') -> dt.datetime:
        zone = ZoneInfo(tz)
        local = after.astimezone(zone).replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
        day = local.date()
        for _ in range(366 * 5):
            if self._day_ok(day):
                for hour in sorted(self.hours):
                    for minute in sorted(self.minutes):
                        candidate = dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
                        if candidate < local:
                            continue
                        # Skip non-existent local times in a DST gap.
                        roundtrip = candidate.astimezone(UTC).astimezone(zone)
                        if (roundtrip.hour, roundtrip.minute) != (hour, minute):
                            continue
                        return candidate.astimezone(UTC)
            day += dt.timedelta(days=1)
            local = dt.datetime(day.year, day.month, day.day, tzinfo=zone)
        raise CronError('Cron expression never fires')


def parse_when(value: str, tz: str = 'UTC') -> float:
    """ISO datetime (local to ``tz`` when naive) or relative ``+30m`` / ``+2h`` / ``+1d``."""
    value = value.strip()
    if value.startswith('+') and value[-1] in 'smhd' and value[1:-1].isdigit():
        mult = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[value[-1]]
        return now() + int(value[1:-1]) * mult
    parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(tz))
    return parsed.timestamp()


def next_run(kind: str, spec: str, tz: str, after: float) -> float | None:
    if kind == 'once':
        return None
    if kind == 'interval':
        seconds = int(spec)
        if seconds < 60:
            raise ValueError('Intervals must be at least 60 seconds')
        return after + seconds
    if kind == 'cron':
        return Cron.parse(spec).next_after(dt.datetime.fromtimestamp(after, UTC), tz).timestamp()
    raise ValueError(f'Unknown schedule kind {kind}')


ACTION_TYPES = ('assistant', 'tool', 'reminder', 'workflow', 'builtin')
Runner = Callable[[dict], Awaitable[dict]]


class JobStore:
    def __init__(self, db: Database):
        self.db = db
        db.executescript('''
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, principal TEXT NOT NULL, workspace TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL,
            spec TEXT NOT NULL, timezone TEXT NOT NULL, action TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
            next_run REAL, retries INTEGER NOT NULL DEFAULT 0, max_retries INTEGER NOT NULL DEFAULT 3,
            last_run REAL, last_status TEXT, lease_owner TEXT, lease_until REAL, created_at REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS jobs_due ON jobs(enabled, next_run);
        CREATE TABLE IF NOT EXISTS job_runs (
            id TEXT PRIMARY KEY, job_id TEXT NOT NULL, started_at REAL NOT NULL, finished_at REAL,
            status TEXT NOT NULL, output TEXT, error TEXT);
        CREATE INDEX IF NOT EXISTS job_runs_job ON job_runs(job_id, started_at);
        ''')

    def create(self, principal: str, workspace: str, name: str, kind: str, spec: str, action: dict,
               timezone: str = 'UTC', max_retries: int = 3) -> dict:
        ZoneInfo(timezone)  # validates
        if action.get('type') not in ACTION_TYPES:
            raise ValueError(f'Action type must be one of {ACTION_TYPES}')
        if kind == 'once':
            first = parse_when(spec, timezone)
        else:
            first = next_run(kind, spec, timezone, now())
        job = {'id': new_id('job_'), 'principal': principal, 'workspace': workspace, 'name': name[:120], 'kind': kind,
               'spec': spec, 'timezone': timezone, 'action': json.dumps(action, ensure_ascii=False), 'enabled': 1,
               'next_run': first, 'retries': 0, 'max_retries': max_retries, 'last_run': None, 'last_status': None,
               'lease_owner': None, 'lease_until': None, 'created_at': now()}
        self.db.execute(f'INSERT INTO jobs({",".join(job)}) VALUES({",".join("?" * len(job))})', tuple(job.values()))
        return self.get(job['id'])

    def get(self, job_id: str) -> dict | None:
        row = self.db.one('SELECT * FROM jobs WHERE id=?', (job_id,))
        if row:
            row['action'] = json.loads(row['action'])
        return row

    def list(self, principal: str | None = None, include_disabled: bool = True) -> list[dict]:
        clauses, params = [], []
        if principal:
            clauses.append('principal=?'); params.append(principal)
        if not include_disabled:
            clauses.append('enabled=1')
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        rows = self.db.query(f'SELECT * FROM jobs {where} ORDER BY next_run IS NULL, next_run', tuple(params))
        for r in rows:
            r['action'] = json.loads(r['action'])
        return rows

    def set_enabled(self, job_id: str, enabled: bool) -> bool:
        job = self.get(job_id)
        if not job:
            return False
        nxt = job['next_run']
        if enabled and job['kind'] != 'once' and (nxt is None or nxt < now()):
            nxt = next_run(job['kind'], job['spec'], job['timezone'], now())
        return self.db.execute('UPDATE jobs SET enabled=?, next_run=? WHERE id=?', (int(enabled), nxt, job_id)) > 0

    def delete(self, job_id: str) -> bool:
        return self.db.execute('DELETE FROM jobs WHERE id=?', (job_id,)) > 0

    def runs(self, job_id: str, limit: int = 20) -> list[dict]:
        return self.db.query('SELECT * FROM job_runs WHERE job_id=? ORDER BY started_at DESC LIMIT ?', (job_id, limit))

    def run_now(self, job_id: str) -> bool:
        return self.db.execute('UPDATE jobs SET next_run=?, enabled=1 WHERE id=?', (now(), job_id)) > 0

    def claim_due(self, lease: float = 300, worker: str = WORKER_ID, limit: int = 10) -> list[dict]:
        due = self.db.query('SELECT id FROM jobs WHERE enabled=1 AND next_run IS NOT NULL AND next_run <= ? '
                            'AND (lease_until IS NULL OR lease_until < ?) ORDER BY next_run LIMIT ?', (now(), now(), limit))
        claimed = []
        for row in due:
            ok = self.db.execute('UPDATE jobs SET lease_owner=?, lease_until=? WHERE id=? AND enabled=1 AND next_run <= ? '
                                 'AND (lease_until IS NULL OR lease_until < ?)', (worker, now() + lease, row['id'], now(), now()))
            if ok:
                claimed.append(self.get(row['id']))
        return claimed

    def finish(self, job: dict, ok: bool, output: str = '', error: str = '', run_id: str | None = None) -> None:
        t = now()
        if ok or job['retries'] >= job['max_retries']:
            retries = 0
            nxt = None if job['kind'] == 'once' else next_run(job['kind'], job['spec'], job['timezone'], t)
        else:
            retries = job['retries'] + 1
            nxt = t + min(3600, 60 * (2 ** (retries - 1)))
        enabled = 0 if (job['kind'] == 'once' and nxt is None) else 1
        self.db.execute('UPDATE jobs SET next_run=?, retries=?, last_run=?, last_status=?, lease_owner=NULL, lease_until=NULL, '
                        'enabled=? WHERE id=?', (nxt, retries, t, 'ok' if ok else 'failed', enabled, job['id']))
        if run_id:
            self.db.execute('UPDATE job_runs SET finished_at=?, status=?, output=?, error=? WHERE id=?',
                            (t, 'ok' if ok else 'failed', output[:4000], error[:2000], run_id))

    def start_run(self, job_id: str) -> str:
        run_id = new_id('run_')
        self.db.execute('INSERT INTO job_runs VALUES(?,?,?,?,?,?,?)', (run_id, job_id, now(), None, 'running', None, None))
        return run_id

    def recover(self) -> int:
        """Close runs left 'running' by a crash so history stays truthful."""
        return self.db.execute("UPDATE job_runs SET status='interrupted', finished_at=? WHERE status='running'", (now(),))


class Scheduler:
    def __init__(self, store: JobStore, runner: Runner, poll_seconds: float = 15):
        self.store = store
        self.runner = runner
        self.poll_seconds = poll_seconds
        self._stop = asyncio.Event()

    async def tick(self) -> int:
        jobs = self.store.claim_due()
        for job in jobs:
            run_id = self.store.start_run(job['id'])
            try:
                result = await self.runner(job)
                self.store.finish(job, True, json.dumps(result, ensure_ascii=False, default=str), run_id=run_id)
            except Exception as exc:
                log.warning('Job %s failed: %s', job['id'], type(exc).__name__)
                self.store.finish(job, False, error=f'{type(exc).__name__}: {exc}', run_id=run_id)
        return len(jobs)

    async def run(self) -> None:
        self.store.recover()
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception('Scheduler tick failed')
            try:
                await asyncio.wait_for(self._stop.wait(), self.poll_seconds)
            except TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()
