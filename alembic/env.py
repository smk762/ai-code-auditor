from __future__ import annotations

from logging.config import fileConfig
import os

from alembic import context
from sqlalchemy import engine_from_config, pool

from auditor.bootstrap_db import migration_lock
from auditor.settings import get_settings, normalize_database_url

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Unset, the app's own database (its SQLite default), never the ini file's placeholder.
db_url = normalize_database_url(os.getenv("DATABASE_URL") or get_settings().database_url)
# The ini config interpolates '%', so a percent-encoded password (p%40ss) must be escaped.
config.set_main_option("sqlalchemy.url", db_url.replace("%", "%%"))


def _metadata():
    """The models' tables. Imported only when needed: on SQLite the import creates them, so it belongs under the lock."""
    from auditor.db import Base

    return Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=_metadata(),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        version_table="ai_audit_alembic_version",
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=_metadata(),
            compare_type=True,
            version_table="ai_audit_alembic_version",
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    with migration_lock(db_url):
        run_migrations_online()
