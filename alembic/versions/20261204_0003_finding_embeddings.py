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

from auditor.finding_embeddings import TABLE, ensure_schema

revision = "20261204_0003"
down_revision = "20261118_0002"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")


def upgrade() -> None:
    if op.get_context().as_sql:  # offline (--sql): rendered SQL can't ask the server which extensions it has
        op.execute(f"-- {TABLE}: depends on the server's extensions; run `ai-audit embeddings init` against it")
        return
    result = ensure_schema(op.get_bind())
    log.info("finding_embeddings: %s", result)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(f"DROP TABLE IF EXISTS {TABLE}")  # the extensions stay: other tables may use them
