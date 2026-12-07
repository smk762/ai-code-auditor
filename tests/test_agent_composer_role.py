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


def test_cortex_rules_cover_every_consumer_role_including_the_gateway() -> None:
    """argus-cortex may import no service, and no consumer may reimplement its taxonomy: the gateway role
    (agent-composer) is a consumer like any other (pack-ai-code-auditor-de9d896bee, -a62cbb3a7d)."""
    from ecosystem.arch_contracts import _forbids
    from patterns.boundary_violation_detector import detect_boundary_violations

    consumers = {r["role"] for r in _roles()} - {"library"}
    direction = next(r for r in RULES["rules"] if r["name"] == "dependency_direction")
    assert consumers <= {role for f in direction["forbid"] for role in f["to_roles"]}
    assert _forbids(direction, _roles(), "argus-cortex", "agent-composer")

    taxonomy = next(d for d in RULES["domain_ownership"] if d["domain"] == "taxonomy_and_wire_schema")
    assert consumers <= set(taxonomy["forbidden_in_roles"])
    cluster = {"domain": "taxonomy_and_wire_schema", "repos": ["argus-cortex", "agent-composer"], "symbol": "Tag"}
    hits = detect_boundary_violations([cluster], RULES["domain_ownership"], _roles())
    assert [v.entities[0] for v in hits] == ["agent-composer"]
