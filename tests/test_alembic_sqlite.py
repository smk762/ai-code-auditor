"""``alembic upgrade head`` works on SQLite: a new file, one v0.3.0 made with ``create_all``, an older one, and twice.

Each upgrade runs in a process of its own, as in production: importing ``auditor.db`` there creates the tables before
the first migration runs. ``DATABASE_URL`` always names a file in ``tmp_path``.
"""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[1]
UNIQUE = {
    "repo_runs": "CONSTRAINT uq_repo_runs_run_id_repo_name UNIQUE (run_id, repo_name)",
    "pipeline_checkpoints": "CONSTRAINT uq_pipeline_checkpoints_pipeline_run_id_repo_name UNIQUE "
                            "(pipeline, run_id, repo_name)",
}
# What `create_all` of v0.3.0 wrote to a SQLite file. v0.1.0 wrote the same without the two UNIQUE constraints.
V0_3_0 = f"""
CREATE TABLE audit_runs (id INTEGER NOT NULL, run_id VARCHAR(128) NOT NULL, pipeline VARCHAR(64) NOT NULL,
    started_at DATETIME NOT NULL, finished_at DATETIME, status VARCHAR(32) NOT NULL, metadata_json JSON NOT NULL,
    PRIMARY KEY (id));
CREATE INDEX ix_audit_runs_pipeline ON audit_runs (pipeline);
CREATE UNIQUE INDEX ix_audit_runs_run_id ON audit_runs (run_id);
CREATE INDEX ix_audit_runs_status ON audit_runs (status);
CREATE TABLE findings (id INTEGER NOT NULL, run_id VARCHAR(128) NOT NULL, repo VARCHAR(255) NOT NULL,
    file_path TEXT NOT NULL, line INTEGER NOT NULL, finding_type VARCHAR(64) NOT NULL, severity VARCHAR(16) NOT NULL,
    title TEXT NOT NULL, source VARCHAR(64) NOT NULL, created_at DATETIME NOT NULL, PRIMARY KEY (id));
CREATE INDEX ix_findings_repo ON findings (repo);
CREATE INDEX ix_findings_severity ON findings (severity);
CREATE INDEX ix_findings_run_id ON findings (run_id);
CREATE TABLE auth_audit_events (id INTEGER NOT NULL, actor VARCHAR(255) NOT NULL, action VARCHAR(128) NOT NULL,
    status VARCHAR(32) NOT NULL, details TEXT NOT NULL, created_at DATETIME NOT NULL, PRIMARY KEY (id));
CREATE INDEX ix_auth_audit_events_action ON auth_audit_events (action);
CREATE INDEX ix_auth_audit_events_actor ON auth_audit_events (actor);
CREATE INDEX ix_auth_audit_events_status ON auth_audit_events (status);
CREATE TABLE pipeline_checkpoints (id INTEGER NOT NULL, pipeline VARCHAR(64) NOT NULL, run_id VARCHAR(128) NOT NULL,
    repo_name VARCHAR(255) NOT NULL, status VARCHAR(32) NOT NULL, payload JSON NOT NULL, updated_at DATETIME NOT NULL,
    PRIMARY KEY (id), {UNIQUE["pipeline_checkpoints"]});
CREATE INDEX ix_pipeline_checkpoints_repo_name ON pipeline_checkpoints (repo_name);
CREATE INDEX ix_pipeline_checkpoints_pipeline ON pipeline_checkpoints (pipeline);
CREATE INDEX ix_pipeline_checkpoints_status ON pipeline_checkpoints (status);
CREATE INDEX ix_pipeline_checkpoints_run_id ON pipeline_checkpoints (run_id);
CREATE TABLE repo_runs (id INTEGER NOT NULL, run_id VARCHAR(128) NOT NULL, repo_name VARCHAR(255) NOT NULL,
    status VARCHAR(32) NOT NULL, attempts INTEGER NOT NULL, error_message TEXT NOT NULL, updated_at DATETIME NOT NULL,
    PRIMARY KEY (id), {UNIQUE["repo_runs"]}, FOREIGN KEY(run_id) REFERENCES audit_runs (run_id));
CREATE INDEX ix_repo_runs_run_id ON repo_runs (run_id);
CREATE INDEX ix_repo_runs_status ON repo_runs (status);
CREATE INDEX ix_repo_runs_repo_name ON repo_runs (repo_name);
"""
ROWS = """
INSERT INTO audit_runs VALUES (1, 'run-1', 'repo-audit', '2026-11-01', NULL, 'success', '{"note": "kept"}');
INSERT INTO findings VALUES (1, 'run-1', 'r', 'a.py', 3, 'bug', 'HIGH', 'a title', 'llm', '2026-11-01');
INSERT INTO auth_audit_events VALUES (1, 'me', 'login', 'ok', '', '2026-11-01');
INSERT INTO pipeline_checkpoints VALUES (1, 'p', 'run-1', 'r', 'done', '{}', '2026-11-01');
INSERT INTO repo_runs VALUES (1, 'run-1', 'r', 'done', 1, '', '2026-11-01');
"""
TABLES = ("audit_runs", "findings", "auth_audit_events", "pipeline_checkpoints", "repo_runs")


def _head() -> str:
    cfg = Config()
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    return str(ScriptDirectory.from_config(cfg).get_current_head())


def _alembic(db: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AI_AUDIT_")}
    env |= {"DATABASE_URL": f"sqlite:///{db}", "ARGUS_ENV_FILE": "off"}
    done = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, capture_output=True, text=True,
                          timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]


def _rows(db: Path) -> dict[str, list]:
    with sqlite3.connect(db) as conn:
        return {t: conn.execute(f"SELECT * FROM {t} ORDER BY id").fetchall() for t in TABLES}


def _at_head(db: Path) -> bool:
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT version_num FROM ai_audit_alembic_version").fetchall() == [(_head(),)]


def _takes_a_second_state_row(db: Path) -> bool:
    """Whether the file lets a repo have two rows in one run (the unique key is missing)."""
    conn = sqlite3.connect(db)
    try:
        for _ in range(2):
            conn.execute("INSERT INTO repo_runs (run_id, repo_name, status, attempts, error_message, updated_at) "
                         "VALUES ('run-9', 'r', 'x', 1, '', '2026-11-01')")
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()  # nothing committed
    return True


def test_a_new_file_upgrades_and_a_second_upgrade_changes_nothing(tmp_path: Path) -> None:
    db = tmp_path / "new.db"
    _alembic(db, "upgrade", "head")
    assert _at_head(db) and not _takes_a_second_state_row(db)
    with sqlite3.connect(db) as conn:
        conn.executescript(ROWS)
    before = _rows(db)
    _alembic(db, "upgrade", "head")
    assert _at_head(db) and _rows(db) == before


def test_a_file_v0_3_0_made_keeps_its_rows(tmp_path: Path) -> None:
    db = tmp_path / "v030.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(V0_3_0 + ROWS)
    before = _rows(db)
    assert all(before.values())
    _alembic(db, "upgrade", "head")
    assert _at_head(db) and _rows(db) == before and not _takes_a_second_state_row(db)


def test_a_file_from_before_the_unique_keys_gets_them(tmp_path: Path) -> None:
    """As on Postgres: of two rows for one key, the newest stays."""
    db = tmp_path / "v010.db"
    schema = V0_3_0
    for constraint in UNIQUE.values():
        assert f", {constraint}" in schema
        schema = schema.replace(f", {constraint}", "")
    with sqlite3.connect(db) as conn:
        conn.executescript(schema + ROWS)
        conn.execute("INSERT INTO repo_runs VALUES (2, 'run-1', 'r', 'newest', 2, '', '2026-11-02')")
    before = _rows(db)
    assert _takes_a_second_state_row(db)
    _alembic(db, "upgrade", "head")
    assert _at_head(db) and not _takes_a_second_state_row(db)
    assert _rows(db) == {**before, "repo_runs": before["repo_runs"][1:]}


@pytest.mark.parametrize("doc", ["docs/deployment.md", "CHANGELOG.md"])
def test_the_documented_docker_file_is_one_the_host_opens_too(doc: str) -> None:
    """The host's timers and the containers read one ``.env``: the path has to lead both to the same writable file."""
    urls = re.findall(r"DATABASE_URL=sqlite:///([^`\s]+)", (ROOT / doc).read_text(encoding="utf-8"))
    assert urls
    base = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["x-auditor-base"]
    assert "WORKDIR /app\n" in (ROOT / "Dockerfile").read_text(encoding="utf-8")
    for url in urls:
        assert not url.startswith("/"), f"{url} exists only in the container"
        folder = Path(url).parent
        if folder == Path("."):
            pytest.fail(f"{url} has no writable host directory; use a mounted subdirectory")
        assert (ROOT / folder).is_dir()
        assert os.access(ROOT / folder, os.W_OK), f"{ROOT / folder} is not writable"
        assert f"./{folder}:/app/{folder}" in base["volumes"]


def test_documented_database_directory_is_required_to_be_writable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "access", lambda _path, _mode: False)
    with pytest.raises(AssertionError, match="not writable"):
        test_the_documented_docker_file_is_one_the_host_opens_too("docs/deployment.md")


def test_with_database_url_unset_alembic_uses_the_apps_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # In this process, where conftest bound the app to a temp file: a new one would read the checkout's .env.
    from auditor.db import normalized_database_url

    assert normalized_database_url.startswith("sqlite:///")
    monkeypatch.delenv("DATABASE_URL")
    cfg = Config()
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{tmp_path / 'from_ini.db'}")
    command.current(cfg)
    assert cfg.get_main_option("sqlalchemy.url") == normalized_database_url
    assert not (tmp_path / "from_ini.db").exists()
