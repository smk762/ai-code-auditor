"""`ai-audit embeddings similar`: --before/--after with no offset are compared as UTC."""
from __future__ import annotations

import contextlib
import json
import sys
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import cli
from auditor import db


def _engine(sent: list[dict]):
    anchor = SimpleNamespace(embedder="ollama/nomic/768", repo="demo", file_path="a.py",
                             detected_at=datetime(2024, 1, 1, tzinfo=UTC))

    class _Conn:
        dialect = SimpleNamespace(name="postgresql")

        def execute(self, sql, params=None):
            if isinstance(params, dict) and "maxd" in params:
                sent.append(dict(params))
                return SimpleNamespace(all=lambda: [])
            if isinstance(params, dict) and "t" in params:
                return SimpleNamespace(scalar=lambda: True)
            return SimpleNamespace(first=lambda: anchor)

    class _Eng:
        def connect(self):
            return contextlib.nullcontext(_Conn())

    return _Eng()


def test_similar_naive_before_and_after_are_normalised_to_utc(monkeypatch, capsys) -> None:
    """`--after 2025-01-01` on `ai-audit embeddings similar` must be filtered as UTC.

    The CLI parses the flag with datetime.fromisoformat and passes it to fe.similar. A date with no
    offset used to stay naive, so the cutoff was applied in the database session's time zone.
    """
    sent: list[dict] = []
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=False, auth_code_env="X", repos=[], output_dir="reports"))
    monkeypatch.setattr(cli, "require_auth", lambda *a, **k: None)
    monkeypatch.setattr(db, "engine", _engine(sent))

    monkeypatch.setattr(sys, "argv", [
        "ai-audit", "embeddings", "similar", "pack-x",
        "--after", "2025-01-01",
        "--before", "2025-06-15T08:30:00",
    ])
    cli.main()
    assert sent[-1]["after"] == datetime(2025, 1, 1, tzinfo=UTC)
    assert sent[-1]["before"] == datetime(2025, 6, 15, 8, 30, tzinfo=UTC)
    assert sent[-1]["after"].tzinfo is UTC and sent[-1]["before"].tzinfo is UTC
    printed = json.loads(capsys.readouterr().out)
    assert printed["query"]["after"] == "2025-01-01T00:00:00+00:00"
    assert printed["query"]["before"] == "2025-06-15T08:30:00+00:00"

    # An explicit offset is left alone; Z is already UTC and is not rewritten.
    monkeypatch.setattr(sys, "argv", [
        "ai-audit", "embeddings", "similar", "pack-x",
        "--after", "2025-01-01T00:00:00+02:00",
        "--before", "2025-06-15T08:30:00Z",
    ])
    cli.main()
    assert sent[-1]["after"] == datetime(2025, 1, 1, tzinfo=timezone(timedelta(hours=2)))
    assert sent[-1]["after"].utcoffset() == timedelta(hours=2)
    assert sent[-1]["before"] == datetime(2025, 6, 15, 8, 30, tzinfo=UTC)
    capsys.readouterr()
