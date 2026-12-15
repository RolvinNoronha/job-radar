"""Tests for 7-day job pruning during scans and PostgreSQL/Supabase DB adapter."""
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jobradar.budget import Budget
from jobradar.db import PgCompatConn, PgRow, _translate_sql, is_postgres, resolve_db_target
from jobradar.main import cmd_scan
from jobradar.store import Store


def _job(jid, posted_at=None, company="Acme"):
    return {
        "id": jid,
        "company": company,
        "title": f"Backend Engineer {jid}",
        "url": f"https://acme.com/jobs/{jid}",
        "location": "Bengaluru, India",
        "source": "greenhouse",
        "posted_at": posted_at,
        "description": "Node.js PostgreSQL backend services " * 10,
        "domain": "acme.com",
    }


def test_prune_old_jobs():
    tmp = Path(tempfile.mkdtemp()) / "prune.db"
    s = Store(tmp)
    now = time.time()
    eight_days_ago = now - 8 * 86400
    two_days_ago = now - 2 * 86400

    s.upsert([
        _job("old_posted", posted_at=eight_days_ago),
        _job("old_seen", posted_at=None),
        _job("fresh_posted", posted_at=two_days_ago),
        _job("queued_old", posted_at=eight_days_ago),
        _job("applied_old", posted_at=eight_days_ago),
    ])
    # Backdate first_seen on old_seen so it is > 7 days old even without posted_at.
    s.db.execute("UPDATE jobs SET first_seen = ? WHERE id = 'old_seen'", (eight_days_ago,))
    s.db.commit()

    # Keep active queue item, and record an applied job in application history.
    s.enqueue("queued_old")
    s.set_job_status("applied_old", "applied")

    deleted = s.prune_old_jobs(7)
    assert deleted == 3, f"expected 3 deleted (old_posted, old_seen, applied_old), got {deleted}"

    remaining = {r["id"] for r in s.db.execute("SELECT id FROM jobs")}
    assert remaining == {"fresh_posted", "queued_old"}, remaining

    # Application history row for applied_old must remain intact!
    apps = {a["job_id"]: a["status"] for a in s.applications()}
    assert apps["applied_old"] == "applied"
    assert apps["queued_old"] == "queued"
    s.close()
    print("prune_old_jobs PASS")


def test_scan_prunes_older_than_7_days():
    import jobradar.main as m
    import jobradar.web.server as srv

    tmp = Path(tempfile.mkdtemp()) / "scan_prune.db"
    s = Store(tmp)
    now = time.time()
    s.upsert([
        _job("stale1", posted_at=now - 9 * 86400),
        _job("stale2", posted_at=None),
    ])
    s.db.execute("UPDATE jobs SET first_seen = ? WHERE id = 'stale2'", (now - 10 * 86400,))
    s.db.commit()

    real_fetch = m.sources.fetch_company
    real_discover = m.sources.discover
    try:
        m.sources.fetch_company = lambda entry: ([_job("fresh1", posted_at=now - 86400)], None)
        m.sources.discover = lambda q, n: ([], [])
        cfg = {
            "companies": [{"name": "Acme", "board": "greenhouse", "slug": "acme"}],
            "discovery": {"enabled": False},
            "filters": {},
            "llm": {"provider": "none"},
            "prune_after_days": 7,
        }
        got = cmd_scan(cfg, s, quiet=True)
        assert got["pruned"] == 2, got
        ids = {r["id"] for r in s.db.execute("SELECT id FROM jobs")}
        assert ids == {"fresh1"}, ids

        # Also verify web UI SSE scan prunes >7 day old jobs automatically.
        s.upsert([_job("web_stale", posted_at=now - 12 * 86400)])
        real_srv_cfg, real_srv_store = srv.cfg, srv.store
        try:
            srv.cfg = lambda: cfg
            srv.store = lambda: Store(tmp)
            events = []
            for chunk in srv._scan_events(limit=10):
                for line in chunk.splitlines():
                    if line.startswith("data: "):
                        events.append(json.loads(line[6:]))
            done = [e for e in events if e["type"] == "done"][0]
            assert done["pruned"] >= 1, events
            ids_after = {r["id"] for r in Store(tmp).db.execute("SELECT id FROM jobs")}
            assert "web_stale" not in ids_after, ids_after
            assert "fresh1" in ids_after, ids_after
        finally:
            srv.cfg, srv.store = real_srv_cfg, real_srv_store
    finally:
        m.sources.fetch_company = real_fetch
        m.sources.discover = real_discover
        s.close()
    print("scan auto-prune PASS")


def test_db_abstraction_and_pg_compat():
    # resolve_db_target priority
    saved = {k: os.environ.pop(k, None) for k in ("JOBRADAR_DB_URL", "SUPABASE_DB_URL", "DATABASE_URL")}
    try:
        assert resolve_db_target("/app", {}) == Path("/app/jobradar.db")
        assert resolve_db_target("/app", {"database_url": "postgresql://u:p@host/db"}) == "postgresql://u:p@host/db"
        os.environ["DATABASE_URL"] = "postgresql://env1/db"
        assert resolve_db_target("/app", {}) == "postgresql://env1/db"
        os.environ["SUPABASE_DB_URL"] = "postgresql://supa/db"
        assert resolve_db_target("/app", {}) == "postgresql://supa/db"
        assert is_postgres("postgresql://supa/db")
        assert not is_postgres(Path("/app/jobradar.db"))
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v

    # SQL translation
    assert _translate_sql("SELECT * FROM jobs WHERE id = ? AND title LIKE '%?%'", True) == \
        "SELECT * FROM jobs WHERE id = %s AND title LIKE '%%?%%'"
    assert _translate_sql("SELECT COUNT(*) FROM jobs WHERE title LIKE '%react%'", False) == \
        "SELECT COUNT(*) FROM jobs WHERE title LIKE '%react%'"

    # PgRow semantics
    r = PgRow(("id", "score"), ("j1", 8))
    assert r["id"] == "j1" and r[1] == 8 and dict(r) == {"id": "j1", "score": 8} and list(r) == ["j1", 8]

    # Exercise PgCompatConn + Store + Budget against an in-memory SQLite connection
    # wrapped to behave like psycopg (using %s -> ? back-translation) so every
    # Postgres query path (PG_SCHEMA, RETURNING id, CASE WHEN, Budget) is verified.
    raw_sqlite = sqlite3.connect(":memory:")

    class FakePgCursor:
        def __init__(self, conn):
            self._conn = conn
            self._cur = None
            self.description = None
            self.rowcount = 0

        def execute(self, sql, params=None):
            # Rewrite PG-only DDL/RETURNING just for the in-memory SQLite fake driver
            s = sql.replace("SERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
            s = s.replace("DOUBLE PRECISION", "REAL")
            s = s.replace("BIGINT", "INTEGER")
            # Restore %s -> ? and %% -> % for sqlite execution
            s = s.replace("%s", "?").replace("%%", "%")
            self._cur = self._conn.execute(s, params or ())
            self.description = self._cur.description
            self.rowcount = self._cur.rowcount

        def executemany(self, sql, seq):
            s = sql.replace("%s", "?").replace("%%", "%")
            self._cur = self._conn.executemany(s, seq)
            self.rowcount = self._cur.rowcount

        def fetchone(self):
            return self._cur.fetchone() if self._cur else None

        def fetchall(self):
            return self._cur.fetchall() if self._cur else []

        def __iter__(self):
            return iter(self._cur) if self._cur else iter(())

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    class FakePgConn:
        closed = False

        def cursor(self):
            return FakePgCursor(raw_sqlite)

        def commit(self):
            raw_sqlite.commit()

        def rollback(self):
            raw_sqlite.rollback()

        def close(self):
            pass

    import jobradar.db as db_mod
    import jobradar.store as store_mod

    orig_connect = store_mod.connect
    orig_is_pg = store_mod.is_postgres
    try:
        dsn = "postgresql://fake-test-host/postgres"
        store_mod.is_postgres = lambda t: t == dsn
        store_mod.connect = lambda t: PgCompatConn(dsn, raw_conn=FakePgConn())
        pg_store = Store(dsn)
        assert pg_store._is_pg is True
        assert len(pg_store.upsert([_job("p1")])) == 1
        cid = pg_store.start_crawl("web", 1, 0, 1)
        assert cid == 1
        app_id = pg_store.set_job_status("p1", "applied")
        assert app_id == 1
        assert pg_store.stats() == {"total": 1, "open": 1}
        b = Budget(pg_store.db, 100000)
        b.record(500)
        assert b.used() == 500
    finally:
        store_mod.connect = orig_connect
        store_mod.is_postgres = orig_is_pg
    print("db abstraction and pg compat PASS")


test_prune_old_jobs()
test_scan_prunes_older_than_7_days()
test_db_abstraction_and_pg_compat()
