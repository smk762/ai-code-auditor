"""agent-composer is the suite's gateway, not a worker: its rag-chat pages are by design."""

from pathlib import Path

from auditor.config import load_architecture_rules
from patterns.service_role_violations import detect_ui_in_worker

RULES = load_architecture_rules("config/architecture_rules.yaml")


def _roles() -> list[dict]:
    return RULES["service_roles"]


def test_rag_chat_pages_are_not_ui_in_worker(tmp_path: Path) -> None:
    page = tmp_path / "rag-chat" / "app" / "routers" / "ui.py"
    page.parent.mkdir(parents=True)
    page.write_text("from fastapi.responses import HTMLResponse\n\ndef render():\n    return HTMLResponse('<p>')\n")
    assert detect_ui_in_worker({"agent-composer": [page]}, _roles()) == []


def test_a_real_worker_serving_html_is_still_flagged(tmp_path: Path) -> None:
    page = tmp_path / "app.py"
    page.write_text("from fastapi.responses import HTMLResponse\n\ndef render():\n    return HTMLResponse('<p>')\n")
    worker = next(r["name"] for r in _roles() if r["role"] == "worker")
    assert [v.rule_name for v in detect_ui_in_worker({worker: [page]}, _roles())] == ["ui_in_worker"]
