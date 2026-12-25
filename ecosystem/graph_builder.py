from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from auditor.contracts import CodeUnit


class GraphBuilder:
    def __init__(self, db_path: str = "graph/ecosystem_graph.db"):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS nodes (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                name TEXT NOT NULL,
                repo TEXT NOT NULL,
                file_path TEXT,
                metadata TEXT
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS edges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                edge_type TEXT NOT NULL,
                UNIQUE(source_id, target_id, edge_type)
            )
            """
        )
        self.conn.commit()

    def upsert_code_units(self, units: list[CodeUnit]) -> None:
        cur = self.conn.cursor()
        for unit in units:
            cur.execute(
                """
                INSERT INTO nodes (id, kind, name, repo, file_path, metadata)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    kind=excluded.kind,
                    name=excluded.name,
                    repo=excluded.repo,
                    file_path=excluded.file_path,
                    metadata=excluded.metadata
                """,
                (unit.id, unit.kind.upper(), unit.symbol, unit.repo, unit.file_path,
                 json.dumps(unit.ast_features, default=str, sort_keys=True)),  # JSON, not a Python repr
            )
            # Re-indexing replaces the unit's imports, so drop edges for imports it no longer has.
            cur.execute("DELETE FROM edges WHERE source_id = ? AND edge_type = 'IMPORTS'", (unit.id,))
            for imp in unit.ast_features.get("imports", []):
                import_id = f"import::{unit.repo}::{imp}"
                cur.execute(
                    """
                    INSERT INTO nodes (id, kind, name, repo, file_path, metadata)
                    VALUES (?, 'MODULE', ?, ?, '', '')
                    ON CONFLICT(id) DO NOTHING
                    """,
                    (import_id, imp, unit.repo),
                )
                cur.execute(
                    """
                    INSERT OR IGNORE INTO edges (source_id, target_id, edge_type)
                    VALUES (?, ?, 'IMPORTS')
                    """,
                    (unit.id, import_id),
                )
        # MODULE nodes nothing imports any more are orphans.
        cur.execute(
            """
            DELETE FROM nodes WHERE kind = 'MODULE' AND id LIKE 'import::%'
              AND id NOT IN (SELECT target_id FROM edges)
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
