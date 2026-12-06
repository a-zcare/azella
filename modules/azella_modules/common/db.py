"""Small SQL layer shared by Azella modules.

SQLite is the default (no server needed). PostgreSQL is supported for the
modules that declare it, through psycopg (``azella-modules[postgres]``).
Statements are written with ``?`` placeholders and translated for psycopg.
Connections are short-lived, so stores are safe to call from worker threads.
"""
from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from collections.abc import Iterable, Iterator
from urllib.parse import urlsplit


def new_id(prefix: str = '') -> str:
    return prefix + uuid.uuid4().hex[:20]


def now() -> float:
    return time.time()


class Database:
    """A database URL: ``sqlite:///abs/path.db``, a plain path, or ``postgresql://``."""

    def __init__(self, url: str | os.PathLike[str]):
        url = str(url)
        if url.startswith(('postgresql://', 'postgres://')):
            self.kind = 'postgres'
            self.url = url
            self.path = None
        else:
            if url.startswith('sqlite:///'):
                url = url[len('sqlite:///'):]  # sqlite:////abs/path → /abs/path
            elif url.startswith('sqlite://'):
                raise ValueError('Use sqlite:///path for SQLite databases')
            self.kind = 'sqlite'
            self.path = Path(url).expanduser()
            self.url = str(self.path)
            if str(self.path) != ':memory:':
                self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._memory_conn: sqlite3.Connection | None = None

    def __repr__(self) -> str:  # never print credentials embedded in a URL
        if self.kind == 'postgres':
            parts = urlsplit(self.url)
            return f'Database(postgresql://{parts.hostname or ""}/{parts.path.lstrip("/")})'
        return f'Database({self.url!r})'

    @property
    def fts(self) -> bool:
        return self.kind == 'sqlite' and _sqlite_has_fts5()

    def sql(self, statement: str) -> str:
        if self.kind == 'postgres':
            return statement.replace('?', '%s')
        return statement

    @contextlib.contextmanager
    def connect(self) -> Iterator[Any]:
        if self.kind == 'postgres':
            try:
                import psycopg
            except ImportError as exc:  # pragma: no cover - depends on extras
                raise RuntimeError('Install azella-modules[postgres] for PostgreSQL') from exc
            with psycopg.connect(self.url) as conn:
                yield conn
            return
        if str(self.path) == ':memory:':
            with self._lock:
                if self._memory_conn is None:
                    self._memory_conn = sqlite3.connect(':memory:', check_same_thread=False)
                    self._memory_conn.row_factory = sqlite3.Row
                conn = self._memory_conn
                try:
                    yield conn
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            return
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA busy_timeout=30000')
            conn.execute('PRAGMA foreign_keys=ON')
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def execute(self, statement: str, params: Iterable[Any] = ()) -> int:
        with self.connect() as conn:
            cur = conn.execute(self.sql(statement), tuple(params))
            return cur.rowcount

    def executescript(self, script: str) -> None:
        with self.connect() as conn:
            if self.kind == 'sqlite':
                conn.executescript(script)
            else:
                for statement in [s.strip() for s in script.split(';') if s.strip()]:
                    conn.execute(statement)

    def query(self, statement: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self.connect() as conn:
            cur = conn.execute(self.sql(statement), tuple(params))
            if cur.description is None:
                return []
            names = [d[0] for d in cur.description]
            return [dict(zip(names, row, strict=False)) for row in cur.fetchall()]

    def one(self, statement: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        rows = self.query(statement, params)
        return rows[0] if rows else None

    def backup_to(self, destination: Path) -> None:
        """Consistent online copy of a SQLite database."""
        if self.kind != 'sqlite':
            raise RuntimeError('Use pg_dump for PostgreSQL backups')
        destination.parent.mkdir(parents=True, exist_ok=True)
        src = sqlite3.connect(self.path)
        dst = sqlite3.connect(destination)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()


_FTS5: bool | None = None


def _sqlite_has_fts5() -> bool:
    global _FTS5
    if _FTS5 is None:
        conn = sqlite3.connect(':memory:')
        try:
            conn.execute('CREATE VIRTUAL TABLE t USING fts5(x)')
            _FTS5 = True
        except sqlite3.OperationalError:
            _FTS5 = False
        finally:
            conn.close()
    return _FTS5


def fts_query(text: str) -> str:
    """Turn free text into a safe FTS5 query (quoted prefix terms joined by OR)."""
    terms = [''.join(ch for ch in word if ch.isalnum()) for word in text.split()]
    terms = [t for t in terms if t][:12]
    return ' OR '.join(f'"{t}"*' for t in terms)


def data_dir() -> Path:
    """The private data directory of this Azella instance."""
    root = Path(os.getenv('AZELLA_DATA_DIR', Path(os.getenv('AZELLA_HOME', Path.home() / '.azella')) / 'data'))
    root.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(root, 0o700)
    return root
