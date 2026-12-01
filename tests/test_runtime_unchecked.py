"""Packs waived because the behaviour needs the running system (#252): listed, never moved.

Waiver texts here are written for the tests. Real ones quote findings, so they stay out of git."""
from __future__ import annotations

from pathlib import Path

import pytest

from auditor import runtime_unchecked as ru
from auditor import trust_metrics as tm


def view(pid: str, status: str, ev: dict | None = None, *, repo: str = "x", at: str = "2026-11-01") -> tm.PackView:
    return tm.pack_view({
        "work_item_id": pid, "kind": "nightly", "status": status, "repo": {"name": repo},
        "location": {"file_path": "/m/x/app.py", "line": 1}, "narrative": {"title": f"Bug {pid}"},
        "verification": {"evidence": ev} if ev is not None else {},
        "status_history": [{"status": status, "at": f"{at}T00:00:00+00:00", "note": ""}],
    })


def waived(text: str) -> dict:
    return {"kind": "waiver", "waiver": text}


@pytest.mark.parametrize("text, needs", [
    ("The retry only shows against a live service; checked by hand against the dev broker.", "against a live"),
    ("Needs a GPU to load the model, so no test can exercise it here.", "needs a gpu"),
    ("This needs hardware (the USB reader) and there is no harness for it.", "needs hardware"),
    ("Only against a live Postgres instance: no tests cover the migration path.", "only against a live"),
])
def test_a_waiver_needing_the_running_system_is_listed(text: str, needs: str) -> None:
    rep = ru.report([view("a", "resolved", waived(text), repo="argus-iris")])
    assert rep["total"] == 1 and rep["by_repo"] == {"argus-iris": 1}
    item = rep["items"][0]
    assert item["pack_id"] == "a" and item["cause"] in ru.RUNTIME_CAUSES and item["needs"] == needs
    assert item["waiver"] == text[:ru.WAIVER_EXCERPT] and item["resolved_at"].startswith("2026-11-01")


@pytest.mark.parametrize("status, ev", [
    # nothing to test anywhere: a docstring-only change
    ("resolved", waived("Docstring-only change: no behaviour change to test.")),
    # a harness gap a hermetic test closes: a DOM harness, a missing dependency in the validator's env
    ("resolved", waived("Browser-only React component and the repo has no DOM test environment.")),
    ("resolved", waived("The validator env lacks the deps (ImportError at collection), it passes locally.")),
    # another cause, even when it mentions a live service: the fix is the test
    ("resolved", waived("Test-only change: the test was too weak; it also talks to a live service.")),
    # not a waiver: proven, or still open work
    ("resolved", {"kind": "repro", "reason": "1 test(s) fail on dev and pass with the fix"}),
    ("unverified", {"kind": "none", "reason": "only lint ran: needs a live service"}),
])
def test_only_waived_runtime_needs_are_listed(status: str, ev: dict) -> None:
    rep = ru.report([view("a", status, ev)])
    assert rep["total"] == 0 and rep["items"] == []


def test_harness_gaps_are_counted_apart() -> None:
    rep = ru.report([view("d", "resolved", waived("Docstring-only change: no behaviour change.")),
                     view("e", "resolved", waived("The validator env lacks the deps (ModuleNotFoundError)."))])
    assert rep["total"] == 0 and sum(rep["not_runtime"].values()) == 2


def test_newest_first_and_capped(monkeypatch) -> None:
    monkeypatch.setattr(ru, "LIST_CAP", 3)
    packs = [view(f"p{i}", "resolved", waived("Needs a live service to show the reconnect."), at=f"2026-11-{i + 10:02d}")
             for i in range(5)]
    rep = ru.report(packs)
    assert rep["total"] == 5 and [it["pack_id"] for it in rep["items"]] == ["p4", "p3", "p2"]


def test_the_flag_changes_no_status_headline_or_gate(monkeypatch) -> None:
    packs = [view("a", "resolved", waived("Needs a live service to show the reconnect.")),
             view("b", "resolved", {"kind": "repro", "reason": "proved"}),
             view("c", "unverified", {"kind": "none", "reason": "only lint ran"})]
    before = [(p.id, p.status, dict(p.evidence), list(p.history)) for p in packs]
    now = tm.datetime(2026, 11, 29, tzinfo=tm.UTC)
    flagged = tm.compute(packs, [], None, None, now=now)
    monkeypatch.setattr(ru, "report", lambda *a, **k: {"total": 999, "items": []})
    other = tm.compute(packs, [], None, None, now=now)
    assert [(p.id, p.status, dict(p.evidence), list(p.history)) for p in packs] == before
    assert flagged["runtime_unchecked"]["total"] == 1
    strip = lambda r: {k: v for k, v in r.items() if k != "runtime_unchecked"}  # noqa: E731
    assert strip(flagged) == strip(other)  # headline, by_scope and every metric the gates read are unchanged
    assert "runtime_unchecked" not in flagged["headline"]


def test_nothing_that_resolves_closes_or_gates_packs_reads_it() -> None:
    root = Path(ru.__file__).resolve().parent
    for mod in ("evidence", "validator", "class_packs", "pack_gc", "revalidate", "agent_pack", "trust_eval",
                "autonomy", "extraction", "structure_packs", "outcome_causes", "harness_changes", "audit_api"):
        src = (root / f"{mod}.py").read_text(encoding="utf-8")
        assert "runtime_unchecked" not in src, f"{mod}.py reads the runtime-unchecked report: it is for people to read"


def test_the_trust_page_shows_it_in_its_own_panel() -> None:
    page = (Path(ru.__file__).resolve().parent / "static" / "trust.html").read_text(encoding="utf-8")
    assert 'id="runtime-card"' in page and "renderRuntime(report.runtime_unchecked)" in page
