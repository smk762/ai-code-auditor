"""Pack GC's ``path_excluded`` rule (#655): a repo's ``exclude`` globs (``config/ecosystem.yaml``) name files no scan
reads, so an open pack on one closes as obsolete, the pack beside it stays, and a wontfix on one is never reopened by
``wontfix_reason_changed``."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from auditor import pack_gc
from auditor import trust_metrics as tm

T0 = datetime(2026, 12, 1, tzinfo=UTC)
FIXTURES = ("tests/guard_fixtures/**",)
CODE = ["def check(x):", "    return eval(x)", "    # end", ""]
SNIP = "\n".join(f"{i:>5}| {ln}" for i, ln in enumerate(CODE, start=1))
FIXTURE = "tests/guard_fixtures/bad_eval.py"
OWN = "tests/test_guard.py"
CITED = "app/guard.py"


def pack(pid: str, path: str, *, kind: str = "nightly", status: str = "open", history: list | None = None,
         repo: str = "x") -> tm.PackView:
    return tm.pack_view({
        "work_item_id": pid, "kind": kind, "status": status, "repo": {"name": repo},
        "location": {"file_path": path, "line": 2, "code_snippet": SNIP},
        "narrative": {"title": "eval on input", "description": "d"},
        "provenance": {"source": "llm", "finding_id": f"llm:{pid}", "detected_at": T0.isoformat(), "run_id": "r0"},
        "status_history": history or []})


class FakeMirror(pack_gc.Mirror):
    def __init__(self, files: dict[str, list[str]], changes: dict[str, datetime] | None = None):
        self.path, self.ref = Path("/m"), "origin/dev"
        self._files, self._text = set(files), dict(files)
        self._changes = changes or {}

    def last_landed(self, path: str) -> datetime | None:
        return self._changes.get(path)

    def last_change(self, path: str) -> datetime | None:
        return self._changes.get(path)

    def lines(self, path: str) -> list[str] | None:
        return self._text.get(path)

    def lines_at(self, path: str, when: datetime) -> list[str] | None:
        return CODE if path in self._text else None


def _plan(packs, mirrors=None, path_excludes=None):
    mirrors = mirrors or {"x": FakeMirror({FIXTURE: CODE, OWN: CODE}), "y": FakeMirror({FIXTURE: CODE})}
    return pack_gc.plan(packs, [], mirrors, now=T0 + timedelta(days=2),
                        path_excludes={"x": FIXTURES} if path_excludes is None else path_excludes)


def test_an_open_pack_on_an_excluded_path_closes_as_path_excluded():
    p = _plan([pack("fixture", FIXTURE), pack("diff", FIXTURE, kind="diff_audit")])
    by = {c.pack_id: c for c in p["closures"]}
    assert set(by) == {"fixture", "diff"}
    assert all(c.rule == "path_excluded" and c.to_status == "obsolete" for c in by.values())
    assert FIXTURE in by["fixture"].reason and FIXTURES[0] in by["fixture"].reason


def test_the_pack_beside_it_another_repos_and_worked_or_asked_packs_are_left_alone():
    packs = [pack("own", OWN), pack("other-repo", FIXTURE, repo="y"), pack("asked", FIXTURE, kind="ask"),
             pack("claimed", FIXTURE, status="claimed"), pack("working", FIXTURE, status="in_progress"),
             pack("fixing", FIXTURE, status="unverified"), pack("fixed", FIXTURE, status="resolved")]
    assert _plan(packs)["closures"] == []
    assert _plan([pack("fixture", FIXTURE)], path_excludes={})["closures"] == []  # glob dropped: nothing closes


def test_a_wontfix_on_an_excluded_path_is_not_reopened_when_its_cited_code_changes():
    decided = [{"status": "wontfix", "at": (T0 + timedelta(hours=1)).isoformat(),
                "note": "a sample the rule must flag: `check` in app/guard.py is called only by the guard test"}]
    changed = ["def check(x):", "    return eval(x or '0')", "    # end", ""]
    later = T0 + timedelta(days=1)
    # The code the note cites in another file changed (#642); a pack's own code changing reopens nothing (#777).
    mirrors = {"x": FakeMirror({FIXTURE: CODE, OWN: CODE, CITED: changed}, changes={CITED: later})}
    packs = [pack("fixture", FIXTURE, status="wontfix", history=decided),
             pack("own", OWN, status="wontfix", history=decided)]
    p = _plan(packs, mirrors=mirrors)
    assert [(c.pack_id, c.rule, c.to_status) for c in p["closures"]] == [("own", "wontfix_reason_changed", "open")]


def test_path_excludes_come_from_the_ecosystem_config(tmp_path, monkeypatch):
    cfg = tmp_path / "ecosystem.yaml"
    cfg.write_text("repos:\n  - name: x\n    path: /m/x\n    exclude: ['tests/guard_fixtures/**']\n"
                   "  - name: y\n    path: /m/y\n")
    assert pack_gc.path_excludes(cfg) == {"x": FIXTURES}
    assert pack_gc.path_excludes(tmp_path / "missing.yaml") == {}


def test_path_excludes_ignores_disabled_repos(monkeypatch):
    from auditor.config import EcosystemConfig, RepoConfig

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda path: EcosystemConfig(repos=[
        RepoConfig("x", "/m/x", exclude=FIXTURES),
        RepoConfig("off", "/m/off", enabled=False, exclude=("private/**",)),
    ]))
    assert pack_gc.path_excludes("ignored.yaml") == {"x": FIXTURES}
