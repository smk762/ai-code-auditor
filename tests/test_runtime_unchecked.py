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
    calls: list[tuple[tuple, dict]] = []

    def fake_report(*args, **kwargs):
        calls.append((args, kwargs))
        return {"total": 999, "items": []}

    monkeypatch.setattr(ru, "report", fake_report)
    other = tm.compute(packs, [], None, None, now=now)
    assert [(p.id, p.status, dict(p.evidence), list(p.history)) for p in packs] == before
    assert flagged["runtime_unchecked"]["total"] == 1
    assert len(calls) == 1
    assert other["runtime_unchecked"]["total"] == 999
    strip = lambda r: {k: v for k, v in r.items() if k != "runtime_unchecked"}
    assert strip(flagged) == strip(other)  # headline, by_scope and every metric the gates read are unchanged
    assert "runtime_unchecked" not in flagged["headline"]


# Modules that may name the runtime-unchecked report. It is for people to read: the report itself, the
# metrics writer that attaches it (outside the headline and every gate), and the page that shows it.
# Anything else that resolves, closes or gates packs must not read it. The allowlist only shrinks the
# scan; a new or renamed module is covered because the scan walks the package, not a fixed tuple.
MAY_NAME_RUNTIME_UNCHECKED = {
    "runtime_unchecked": "the report",
    "trust_metrics": "writes the report",
    "ui_trust": "shows it to people",
}
_SKIP_PARTS = frozenset({"tests", "test", "__pycache__"})


def _module_name(root: Path, path: Path) -> str:
    """Import name from the path relative to *root*. A top-level file stays its stem, so the allowlist
    still matches; a package ``__init__`` is the package, not a stem every package would share."""
    rel = path.relative_to(root).with_suffix("")
    parts = [part for part in rel.parts if part != "__init__"]
    return ".".join(parts) or rel.as_posix()


def _package_modules(root: Path) -> list[Path]:
    """Every .py file under the package, recursively, excluding a test directory."""
    return [p for p in root.rglob("*.py") if not _SKIP_PARTS & set(p.relative_to(root).parts)]


def _modules_naming_runtime_unchecked(root: Path) -> set[str]:
    return {_module_name(root, p) for p in _package_modules(root)
            if "runtime_unchecked" in p.read_text(encoding="utf-8")}


def test_nothing_that_resolves_closes_or_gates_packs_reads_it() -> None:
    root = Path(ru.__file__).resolve().parent
    modules = {_module_name(root, p) for p in _package_modules(root)}
    assert modules, "the package has no modules to scan"
    # every module is scanned or explicitly exempt: a name not in the allowlist was read
    naming = _modules_naming_runtime_unchecked(root)
    assert naming <= modules
    assert naming - set(MAY_NAME_RUNTIME_UNCHECKED) == set(), (
        f"{sorted(naming - set(MAY_NAME_RUNTIME_UNCHECKED))} read the runtime-unchecked report: "
        "it is for people to read")
    # a stale exemption must not survive a rename: every allowlisted module still names the report
    assert set(MAY_NAME_RUNTIME_UNCHECKED) <= naming, (
        f"drop {sorted(set(MAY_NAME_RUNTIME_UNCHECKED) - naming)} from MAY_NAME_RUNTIME_UNCHECKED")
    # the old fixed tuple is not the scan: nested modules (routes, api_models) are in it too
    assert {"evidence", "validator", "audit_api", "routes", "api_models"} <= modules


def test_nested_modules_that_read_the_report_are_covered(tmp_path: Path) -> None:
    """A fixed tuple of top-level names never sees a subpackage or a new module. The scan walks every
    .py file under the package and skips the test directory."""
    package = tmp_path / "auditor"
    (package / "gates").mkdir(parents=True)
    (package / "tests").mkdir()
    (package / "runtime_unchecked.py").write_text("the runtime_unchecked report\n", encoding="utf-8")
    (package / "quiet.py").write_text("unrelated\n", encoding="utf-8")
    (package / "gates" / "new_gate.py").write_text("reads runtime_unchecked\n", encoding="utf-8")
    (package / "gates" / "__init__.py").write_text("# runtime_unchecked\n", encoding="utf-8")
    (package / "tests" / "test_skip.py").write_text("runtime_unchecked in a test\n", encoding="utf-8")
    assert _modules_naming_runtime_unchecked(package) == {"runtime_unchecked", "gates.new_gate", "gates"}
    assert _module_name(package, package / "quiet.py") in {
        _module_name(package, p) for p in _package_modules(package)}
