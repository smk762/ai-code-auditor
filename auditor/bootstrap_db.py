"""Ensure the configured PostgreSQL database exists before Alembic runs migrations, and let one process migrate it
at a time (:func:`migration_lock`): ``docker compose up`` starts two services that both do this first.

Run as:  python -m auditor.bootstrap_db
or call: ensure_database_exists() from startup code.

Skips silently for SQLite (file is created on first access).
"""
from __future__ import annotations

import fcntl
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy import pool as sa_pool
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import SQLAlchemyError

from auditor.settings import get_settings, normalize_database_url

logger = logging.getLogger(__name__)

_LOCK_KEY = 5_208_311_774  # any constant: Postgres advisory locks are per database, and nothing else here takes one


@contextmanager
def migration_lock(url: str) -> Iterator[None]:
    """Hold the database at *url* for one migration run; another run waits, then finds it up to date.

    Alembic reads the version, then applies what is missing. Two runs that read the same version both apply it: one
    fails, and on SQLite, which commits as it goes, the version table can keep two rows, which stops every later
    upgrade. Postgres: a session advisory lock on a connection of its own, gone with the process. SQLite: a lock file
    beside the database. Any other URL, or a SQLite one that names no file on disk, isn't locked."""
    parsed = make_url(normalize_database_url(url))
    if parsed.get_backend_name() == "postgresql":
        engine = create_engine(parsed, isolation_level="AUTOCOMMIT", poolclass=sa_pool.NullPool)
        try:
            with engine.connect() as conn:
                if not conn.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": _LOCK_KEY}):
                    logger.info("bootstrap_db: another process is migrating the database, waiting for it")
                    conn.execute(text("SELECT pg_advisory_lock(:key)"), {"key": _LOCK_KEY})
                yield
        finally:
            engine.dispose()
        return
    name = parsed.database or ""
    file = Path(name)
    if parsed.get_backend_name() != "sqlite" or name in ("", ":memory:") or name.startswith("file:") \
            or not file.parent.is_dir():
        yield
        return
    with open(file.with_name(f"{file.name}.migrate.lock"), "a", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("bootstrap_db: another process is migrating the database, waiting for it")
            fcntl.flock(fh, fcntl.LOCK_EX)
        yield  # closing the file lets go


def ensure_database_exists() -> None:
    """Create the database named in DATABASE_URL if it does not already exist."""
    settings = get_settings()
    raw_url = settings.database_url

    if raw_url.startswith("sqlite"):
        logger.info("bootstrap_db: SQLite detected — no create-database step needed")
        return

    normalized = normalize_database_url(raw_url)
    url = make_url(normalized)
    db_name = url.database

    if not db_name:
        raise RuntimeError("DATABASE_URL must include a database name (e.g. .../ai_audit)")

    # Connect to the maintenance DB ("postgres") to check / create the target DB.
    # AUTOCOMMIT is required — CREATE DATABASE cannot run inside a transaction.
    admin_url = url.set(database="postgres")
    engine = create_engine(
        admin_url.render_as_string(hide_password=False),
        isolation_level="AUTOCOMMIT",
        poolclass=sa_pool.NullPool,
    )
    try:
        with engine.connect() as conn:
            def exists() -> bool:
                return bool(conn.scalar(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": db_name}))

            if exists():
                logger.info("bootstrap_db: database %r already exists", db_name)
            else:
                # Quote with the dialect's preparer (doubles embedded quotes) and bypass
                # text() so a ':' in the name is not taken for a bind parameter.
                quoted = conn.dialect.identifier_preparer.quote_identifier(db_name)
                try:
                    conn.exec_driver_sql(f"CREATE DATABASE {quoted}")
                except SQLAlchemyError:
                    if not exists():  # else the other service, starting at the same moment, created it
                        raise
                    logger.info("bootstrap_db: database %r was just created by another process", db_name)
                else:
                    logger.info("bootstrap_db: created database %r", db_name)
    finally:
        engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        ensure_database_exists()
    except Exception as exc:  # noqa: BLE001 — CLI entry: any failure is logged and exits 1
        logger.error("bootstrap_db: %s", exc)
        sys.exit(1)
