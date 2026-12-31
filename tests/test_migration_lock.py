"""Two services migrating one database at once (``docker compose up`` starts both) end with one upgraded database.

The Postgres race runs against ``AI_AUDIT_TEST_PG_URL`` (CI's migrations workflow) and skips without it.
"""
from __future__ import annotations

import fcntl
import os
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from auditor import bootstrap_db

ROOT = Path(__file__).resolve().parents[1]
PG_URL = os.getenv("AI_AUDIT_TEST_PG_URL", "")
START = "import sys; from auditor.bootstrap_db import ensure_database_exists as e; e(); " \
        "from alembic.config import main; main(['upgrade', 'head'])"


def _start_together(url: str, n: int = 4) -> list[tuple[int, str]]:
    """*n* services' start commands on one database at the same moment: each one's exit code and output."""
    env = {**os.environ, "DATABASE_URL": url}
    procs = [subprocess.Popen([sys.executable, "-c", START], cwd=ROOT, env=env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT) for _ in range(n)]
    try:
        return [(p.returncode, out) for p in procs for out in [p.communicate(timeout=120)[0]]]
    finally:
        for p in procs:
            p.kill()


def _head() -> str:
    cfg = Config()
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    return str(ScriptDirectory.from_config(cfg).get_current_head())


def test_services_starting_together_leave_one_version_on_sqlite(tmp_path: Path) -> None:
    for i in range(3):  # without the lock about half of these leave two rows, which no later upgrade accepts
        db = tmp_path / f"{i}.db"
        ran = _start_together(f"sqlite:///{db}")
        assert [code for code, _ in ran] == [0] * len(ran), ran
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT version_num FROM ai_audit_alembic_version").fetchall() == [(_head(),)]


@pytest.mark.skipif(not PG_URL, reason="AI_AUDIT_TEST_PG_URL (a pgvector Postgres) is not set")
def test_services_starting_together_create_and_migrate_one_postgres_database() -> None:
    name = f"race_{uuid.uuid4().hex[:12]}"
    server = make_url(bootstrap_db.normalize_database_url(PG_URL))
    url = server.set(database=name)
    admin = create_engine(server, isolation_level="AUTOCOMMIT")
    try:
        ran = _start_together(url.render_as_string(hide_password=False))
        assert [code for code, _ in ran] == [0] * len(ran), ran
        own = create_engine(url)
        with own.connect() as conn:
            assert conn.scalars(text("SELECT version_num FROM ai_audit_alembic_version")).all() == [_head()]
        own.dispose()
    finally:
        with admin.connect() as conn:
            conn.exec_driver_sql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.dispose()


def _free(lock: Path) -> bool:
    with open(lock, "a", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def test_the_lock_is_held_for_the_run_and_let_go_when_it_fails(tmp_path: Path) -> None:
    lock = tmp_path / "audit.db.migrate.lock"
    with pytest.raises(RuntimeError), bootstrap_db.migration_lock(f"sqlite:///{tmp_path}/audit.db"):
        assert not _free(lock)
        raise RuntimeError("the migration failed")
    assert _free(lock)


@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///:memory:", "sqlite:////no/such/folder/audit.db"])
def test_a_database_with_no_file_to_lock_beside_still_migrates(url: str) -> None:
    ran = []
    with bootstrap_db.migration_lock(url):
        ran.append(url)
    assert ran == [url]


@pytest.mark.parametrize("theirs", [True, False])
def test_losing_the_race_to_create_the_database_is_fine_any_other_failure_is_not(
        monkeypatch: pytest.MonkeyPatch, theirs: bool) -> None:
    answers = iter([None, 1 if theirs else None])  # there before the create? and after it failed?

    class Conn:
        dialect = postgresql.dialect()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def scalar(self, *a, **kw):
            return next(answers)

        def exec_driver_sql(self, sql, *a, **kw):
            raise IntegrityError(sql, {}, Exception("duplicate key"))

    monkeypatch.setattr(bootstrap_db, "create_engine",
                        lambda *a, **kw: SimpleNamespace(connect=Conn, dispose=lambda: None))
    monkeypatch.setattr(bootstrap_db, "get_settings", lambda: SimpleNamespace(database_url="postgresql://u:p@h:5432/x"))
    if theirs:
        bootstrap_db.ensure_database_exists()
    else:
        with pytest.raises(IntegrityError):
            bootstrap_db.ensure_database_exists()
