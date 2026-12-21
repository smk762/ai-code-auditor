"""scripts/publish_mithrandir_sample.py: a sample run stays off the live webhook and RAG by default."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _mod():
    spec = importlib.util.spec_from_file_location(
        "publish_mithrandir_sample", ROOT / "scripts" / "publish_mithrandir_sample.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_sample_publish_does_not_send_live_by_default(monkeypatch, tmp_path) -> None:
    # pack-ai-code-auditor-14b0e47a33: wrap_up used to send webhook and RAG unless flags turned them off
    m = _mod()
    seen: dict = {}

    def fake_wrap(status, **kw):
        seen.update(kw)
        return {"json_path": str(tmp_path / "LATEST.json"), "webhook": {"sent": False}}

    monkeypatch.setattr(m, "wrap_up", fake_wrap)
    monkeypatch.setattr(m, "latest_urls", lambda: ("https://audit.example/LATEST.json",
                                                   "https://audit.example/LATEST.md"))
    monkeypatch.setattr(sys, "argv", ["publish_mithrandir_sample.py"])
    m.main()
    assert seen == {"send_webhook": False, "ingest_rag": False}

    seen.clear()
    monkeypatch.setattr(sys, "argv", ["publish_mithrandir_sample.py", "--publish-live"])
    m.main()
    assert seen == {"send_webhook": True, "ingest_rag": True}
