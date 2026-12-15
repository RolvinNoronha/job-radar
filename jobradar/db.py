"""Database backend abstraction: SQLite locally, PostgreSQL (Supabase) in production.

Callers pass SQLite-style `?` queries and get rows that support both
dict-key (`row["col"]`) and positional (`row[0]`) access as well as `dict(row)`.
When `DATABASE_URL` / `SUPABASE_DB_URL` / `JOBRADAR_DB_URL` (or `database_url`
in config.yaml) points to PostgreSQL, connections are pooled and reused across
requests and background threads.
"""
from __future__ import annotations

import os
import queue
import re
import sqlite3
import threading
import time
import weakref
from pathlib import Path
from urllib.parse import urlparse


def resolve_db_target(root: Path | str = ".", cfg: dict | None = None) -> str | Path:
    """Return a PostgreSQL DSN when configured, otherwise the local SQLite path."""
    for env_key in ("JOBRADAR_DB_URL", "SUPABASE_DB_URL", "DATABASE_URL"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return val
    cfg_url = ((cfg or {}).get("database_url") or "").strip()
    if cfg_url:
        return cfg_url
    return Path(root) / "jobradar.db"


def is_postgres(target: str | Path) -> bool:
    return isinstance(target, str) and target.startswith(("postgres://", "postgresql://"))


def _translate_sql(sql: str, has_params: bool) -> str:
    """Convert SQLite `?` placeholders to PostgreSQL `%s` outside quotes.

    When `has_params` is True, literal `%` characters (e.g. inside `LIKE` patterns
    or strings) are doubled to `%%` so psycopg treats only placeholders as params.
    """
    out: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    while i < n:
        ch = sql[i]
        if in_single:
            out.append("%%" if ch == "%" and has_params else ch)
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    out.append("'")
                    i += 1
                else:
                    in_single = False
        elif in_double:
            out.append("%%" if ch == "%" and has_params else ch)
            if ch == '"':
                if i + 1 < n and sql[i + 1] == '"':
                    out.append('"')
                    i += 1
                else:
                    in_double = False
        else:
            if ch == "'":
                in_single = True
                out.append(ch)
            elif ch == '"':
                in_double = True
                out.append(ch)
            elif ch == "?":
                out.append("%s")
            elif ch == "%" and has_params:
                out.append("%%")
            else:
                out.append(ch)
        i += 1
    return "".join(out)


def _split_statements(script: str) -> list[str]:
    """Split a SQL script on semicolons outside string literals and line comments."""
    stmts: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(script)
    in_single = False
    in_double = False
    while i < n:
        ch = script[i]
        if not in_single and not in_double and script[i:i + 2] == "--":
            end = script.find("\n", i)
            if end == -1:
                break
            i = end + 1
            continue
        if in_single:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and script[i + 1] == "'":
                    buf.append("'")
                    i += 1
                else:
                    in_single = False
        elif in_double:
            buf.append(ch)
            if ch == '"':
                in_double = False
        else:
            if ch == "'":
                in_single = True
                buf.append(ch)
            elif ch == '"':
                in_double = True
                buf.append(ch)
            elif ch == ";":
                stmt = "".join(buf).strip()
                if stmt:
                    stmts.append(stmt)
                buf.clear()
                i += 1
                continue
            else:
                buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


class PgRow:
    """Row mimicking sqlite3.Row: supports row['col'], row[0], dict(row), list(row)."""
    __slots__ = ("_cols", "_vals", "_map")

    def __init__(self, cols: tuple[str, ...], vals: tuple):
        self._cols = cols
        self._vals = vals
        self._map = dict(zip(cols, vals))

    def keys(self) -> tuple[str, ...]:
        return self._cols

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return self._vals[key]
        return self._map[key]

    def __iter__(self):
        return iter(self._vals)

    def __len__(self) -> int:
        return len(self._vals)

    def __repr__(self) -> str:
        return f"PgRow({self._map!r})"


class PgCursor:
    """Lightweight cursor wrapper returning PgRow instances."""

    def __init__(self, cur):
        self._cur = cur
        self._cols: tuple[str, ...] = (
            tuple(d.name if hasattr(d, "name") else d[0] for d in cur.description)
            if cur.description else ()
        )
        self.lastrowid = None

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    def _wrap(self, row) -> PgRow | None:
        if row is None:
            return None
        if isinstance(row, PgRow):
            return row
        return PgRow(self._cols, tuple(row))

    def fetchone(self) -> PgRow | None:
        return self._wrap(self._cur.fetchone())

    def fetchall(self) -> list[PgRow]:
        return [self._wrap(r) for r in self._cur.fetchall()]

    def __iter__(self):
        for r in self._cur:
            yield self._wrap(r)


_POOLS: dict[str, queue.LifoQueue] = {}
_POOL_LOCK = threading.Lock()


def _pool_for(dsn: str) -> queue.LifoQueue:
    with _POOL_LOCK:
        pool = _POOLS.get(dsn)
        if pool is None:
            pool = queue.LifoQueue(maxsize=16)
            _POOLS[dsn] = pool
        return pool


def _open_pg_raw(dsn: str):
    try:
        import psycopg
    except ImportError as exc:
        raise RuntimeError(
            "PostgreSQL support requires psycopg. Install it with: pip install 'psycopg[binary]>=3.2'"
        ) from exc

    parsed = urlparse(dsn)
    host = (parsed.hostname or "").lower()
    kwargs: dict = {"prepare_threshold": None}
    if "sslmode=" not in dsn and host not in ("localhost", "127.0.0.1", "::1", ""):
        kwargs["sslmode"] = "require"
    return psycopg.connect(dsn, **kwargs)


def _acquire_pg(dsn: str):
    pool = _pool_for(dsn)
    while True:
        try:
            conn, last_used = pool.get_nowait()
        except queue.Empty:
            return _open_pg_raw(dsn)
        try:
            if getattr(conn, "closed", False):
                continue
            # Clear any leftover failed/open transaction before handing out.
            conn.rollback()
            if time.time() - last_used > 60:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                conn.rollback()
            return conn
        except Exception:  # noqa: BLE001 - stale socket, open a fresh one
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def _release_pg(dsn: str, conn) -> None:
    if conn is None or getattr(conn, "closed", False):
        return
    try:
        conn.rollback()
        _pool_for(dsn).put_nowait((conn, time.time()))
    except Exception:  # noqa: BLE001 - pool full or dead socket
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


class PgCompatConn:
    """sqlite3.Connection-compatible wrapper over a pooled psycopg connection."""
    dialect = "postgres"

    def __init__(self, dsn: str, raw_conn=None):
        self.dsn = dsn
        self._conn = raw_conn if raw_conn is not None else _acquire_pg(dsn)
        self._closed = False
        self._finalizer = weakref.finalize(self, _release_pg, dsn, self._conn)

    def _raw(self):
        if self._closed or getattr(self._conn, "closed", False):
            self._conn = _acquire_pg(self.dsn)
            self._closed = False
            self._finalizer = weakref.finalize(self, _release_pg, self.dsn, self._conn)
        return self._conn

    def execute(self, sql: str, params=()):
        conn = self._raw()
        p = tuple(params) if params is not None else ()
        pg_sql = _translate_sql(sql, has_params=bool(p))
        cur = conn.cursor()
        try:
            cur.execute(pg_sql, p or None)
        except Exception:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise
        return PgCursor(cur)

    def executemany(self, sql: str, seq_of_params):
        rows = list(seq_of_params)
        if not rows:
            return None
        conn = self._raw()
        pg_sql = _translate_sql(sql, has_params=True)
        cur = conn.cursor()
        try:
            cur.executemany(pg_sql, rows)
        except Exception:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise
        return PgCursor(cur)

    def executescript(self, script: str) -> None:
        conn = self._raw()
        for stmt in _split_statements(script):
            with conn.cursor() as cur:
                cur.execute(stmt)

    def commit(self) -> None:
        if not self._closed and self._conn is not None:
            self._conn.commit()

    def rollback(self) -> None:
        if not self._closed and self._conn is not None:
            self._conn.rollback()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._finalizer.detach()
            _release_pg(self.dsn, self._conn)
            self._conn = None


def connect(target: str | Path) -> sqlite3.Connection | PgCompatConn:
    """Open a SQLite or PostgreSQL connection depending on `target`."""
    if is_postgres(target):
        return PgCompatConn(str(target))
    conn = sqlite3.connect(str(target), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn
