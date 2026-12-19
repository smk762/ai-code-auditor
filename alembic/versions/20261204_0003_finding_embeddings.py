"""finding embeddings (pgvector), a TimescaleDB hypertable where TimescaleDB is loaded

``finding_embeddings``: one row per finding pack with its embedding and the facts a recurrence
query filters by (#333, #335). Postgres only, and only where the ``vector`` extension is installed:
on SQLite, or a Postgres without pgvector (the stock ``postgres:16`` image), this is a no-op and
the feature reports itself unavailable. ``ai-audit embeddings init`` runs the same idempotent DDL,
for a Postgres that gains pgvector after this revision was applied without it, so the DDL lives in
one place (``auditor.finding_embeddings.ensure_schema``) on purpose.

Revision ID: 20261204_0003
Revises: 20261118_0002
Create Date: 2026-12-04 00:00:00
"""

import logging

from alembic import op
from auditor.finding_embeddings import DIM, TABLE, ensure_schema

revision = "20261204_0003"
down_revision = "20261118_0002"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")


def upgrade() -> None:
    if op.get_context().as_sql:  # offline (--sql): emit the table DDL; applying it fails if vector is missing
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
        op.execute(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
            pack_id        varchar(160) NOT NULL,
            profile        varchar(64)  NOT NULL DEFAULT '',
            repo           varchar(255) NOT NULL,
            file_path      text         NOT NULL DEFAULT '',
            kind           varchar(64)  NOT NULL DEFAULT '',
            finding_class  varchar(128) NOT NULL DEFAULT '',
            title          text         NOT NULL DEFAULT '',
            status         varchar(32)  NOT NULL,
            severity       varchar(16)  NOT NULL DEFAULT '',
            detected_at    timestamptz  NOT NULL,
            resolved_at    timestamptz,
            embedder       varchar(200) NOT NULL,
            text_sha       char(16)     NOT NULL,
            embedding      vector({DIM}) NOT NULL,
            updated_at     timestamptz  NOT NULL DEFAULT now(),
            PRIMARY KEY (pack_id, detected_at)
        )""")
        op.execute(f"CREATE INDEX IF NOT EXISTS ix_{TABLE}_scope "
                   f"ON {TABLE} (profile, repo, status, detected_at DESC)")
        op.execute(f"CREATE INDEX IF NOT EXISTS ix_{TABLE}_pack ON {TABLE} (pack_id)")
        return
    result = ensure_schema(op.get_bind())
    log.info("finding_embeddings: %s", result)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(f"DROP TABLE IF EXISTS {TABLE}")  # the extensions stay: other tables may use them
