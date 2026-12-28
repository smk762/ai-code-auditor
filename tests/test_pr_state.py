"""An open PR's labels and card follow its state without anyone asking (auditor/pr_state.py, #2552)."""
from __future__ import annotations

import json
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from auditor import merge_trust, opened_prs, pr_card, pr_labels, pr_lease, pr_state, profile
from tests.test_pr_labels import HEAD, PACK, REPO, Hub, _diff, _pack, _validated

ROOT = Path(__file__).resolve().parents[1]
URL = f"https://github.com/acme/{REPO}/pull/"
STALE = {pr_labels.NEEDS_EVIDENCE, pr_labels.EVIDENCE_STALE}


class Forge(Hub):
    """GitHub, holding its PRs: what is written is what the next read gives."""

    def __init__(self) -> None:
        super().__init__()
        self.prs: dict[int, dict[str, Any]] = {}
        self.read: list[int] = []  # each PR read whole
        self.down: set[int] = set()
        self.cut_off = False

    def add(self, n: int, **kw: Any) -> dict[str, Any]:
        self.prs[n] = {"url": f"{URL}{n}", "number": n, "repo": REPO, "slug": f"acme/{REPO}", "state": "open",
                       "node_id": f"PR_{n}", "draft": False, "title": "fix(x): src/app.py [0123456789]", "head": HEAD,
                       "body": "Fixes it.\n", "labels": [], "author": "smk762", "head_ref": "fix/x", "files": [],
                       "messages": [f"Fix it\n\nPack: {PACK}\nAgent: claude-code:claude-opus-5.5\n"],
                       "diff": _diff(), **kw}
        return self.prs[n]

    def open_prs(self, owner: str, label: str, **_kw: Any) -> list[dict[str, Any]]:
        got = [{k: v for k, v in p.items() if k not in ("diff", "state", "author", "head_ref", "files")}
               for p in self.prs.values()]
        return [{"url": "scope", "repo": "", "error": "search failed"}] if self.cut_off else got

    def fetch(self, repo: str, number: int) -> dict[str, Any]:
        self.read.append(number)
        if number in self.down:
            raise merge_trust.PrUnavailable("GitHub: 502")
        return {**self.prs[number], "labels": list(self.prs[number]["labels"])}

    def _call(self, method: str, path: str, body: Any = None, *, accept: str = "") -> object:
        self.calls.append((method, path, body))
        parts = path.split("?")[0].split("/")
        if "issues" in parts or "pulls" in parts:
            pr = self.prs[int(parts[5])]
            if method == "PATCH":
                pr["body"] = body["body"]
            elif method == "POST":
                pr["labels"] += [n for n in body["labels"] if n not in pr["labels"]]
            elif method == "DELETE":
                pr["labels"].remove(urllib.parse.unquote(parts[7]))
        return []

    def writes(self) -> list[tuple[str, str, object]]:
        return [c for c in self.calls if c[0] != "GET"]


@pytest.fixture
def forge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Forge:
    f = Forge()
    monkeypatch.setenv(pr_card.ENV, REPO)
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: f"acme/{repo}")
    monkeypatch.setattr(merge_trust, "fetch_pr", f.fetch)
    _pack(tmp_path)
    return f


def _pass(out: Path, forge: Forge, **kw: Any) -> dict[str, Any]:
    forge.read.clear()
    forge.calls.clear()
    return pr_state.run(out, hub=forge, owner="acme", repos={REPO}, **kw)


def _settle(out: Path, forge: Forge) -> None:
    for _ in range(4):
        if not _pass(out, forge)["prs"]:
            return
    raise AssertionError("it never settles")


def test_a_proven_diff_clears_the_labels_and_the_card_on_the_next_pass(tmp_path: Path, forge: Forge) -> None:
    pr = forge.add(1)
    _settle(tmp_path, forge)
    assert set(pr["labels"]) == STALE and "missing: evidence-stale" in pr["body"]
    _validated(tmp_path, pr["diff"])  # by whoever: the pass is told nothing
    rep = _pass(tmp_path, forge)
    assert pr["labels"] == [] and "validate_patch proved its packs" in pr["body"] and rep["changed"] == 1
    assert "-needs-evidence" in pr_state.render(rep)


def test_a_new_head_puts_the_evidence_labels_back(tmp_path: Path, forge: Forge) -> None:
    pr = forge.add(1)
    _validated(tmp_path, pr["diff"])
    _settle(tmp_path, forge)
    assert pr["labels"] == []
    pr.update(head="cd" * 20, diff=_diff().replace("+x = 2", "+x = 3"))
    _pass(tmp_path, forge)
    assert set(pr["labels"]) == STALE and "missing: evidence-stale" in pr["body"]


def test_a_settled_pr_is_not_read_again_until_its_state_changes(tmp_path: Path, forge: Forge) -> None:
    forge.add(1)
    forge.add(2, messages=["a person's\n"], body="mine\n")  # carded, never labelled
    _settle(tmp_path, forge)
    rep = _pass(tmp_path, forge)
    assert rep["looked_at"] == 2 and rep["prs"] == [] and forge.read == [] and forge.calls == []
    assert forge.prs[2]["labels"] == [] and pr_card.github_schema.PR_SCHEMA_MARKER in forge.prs[2]["body"]


@pytest.mark.parametrize("change", ["head", "draft", "labels", "title", "body", "messages", "pack", "run", "readiness",
                                    "registered"])
def test_each_part_of_the_state_is_seen(tmp_path: Path, forge: Forge, change: str,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
    pr = forge.add(1)
    _settle(tmp_path, forge)
    if change == "pack":
        _pack(tmp_path, status="open", attempts=[{"outcome": "failed", "reason": "1 failed"}])
    elif change == "run":
        _validated(tmp_path, _diff("src/other.py"))
    elif change == "readiness":
        (tmp_path / "readiness_shown.jsonl").write_text(f'{{"repo": "{REPO}", "packs": ["{PACK}"]}}\n')
    elif change == "registered":
        monkeypatch.setattr(opened_prs, "records", lambda _out: [{"repo": REPO, "pr": 1, "agent": "claude-code:x"}])
    else:
        pr[change] = {"head": "cd" * 20, "draft": True, "labels": [], "title": "other", "body": pr["body"] + "more\n",
                      "messages": [*pr["messages"], "more\n"]}[change]
    _pass(tmp_path, forge)
    assert set(forge.read) == {1}


def test_a_pr_a_session_is_working_is_left_alone(tmp_path: Path, forge: Forge) -> None:
    pr = forge.add(1, labels=["review-in-progress"])
    assert _pass(tmp_path, forge)["prs"] == [] and forge.writes() == []
    pr["labels"] = []  # the session ended
    _pass(tmp_path, forge)
    assert set(pr["labels"]) == STALE


@pytest.mark.parametrize("pack", [f"pack-ready-{REPO}-ci-green", "pack-class-silent-failure"])
def test_a_run_naming_a_pack_that_is_no_finding_is_seen(tmp_path: Path, forge: Forge, pack: str) -> None:
    _pack(tmp_path, status="in_progress", pack_id=pack)
    forge.add(1, messages=[f"Fix it\n\nPack: {pack}\n"])
    _settle(tmp_path, forge)
    (tmp_path / "readiness_shown.jsonl").write_text(f'{{"repo": "{REPO}", "packs": {{"{pack}": "x"}}}}\n')
    _pass(tmp_path, forge)
    assert set(forge.read) == {1}


def test_a_draft_a_session_holds_the_lease_on_is_left_alone(tmp_path: Path, forge: Forge) -> None:
    """``pr_progress`` labels no PR that was a draft already, so only the lease says a session is on it."""
    pr = forge.add(1, draft=True, body="Draft: evidence\n\nFixes it.\n")
    agent = "claude-code:claude-opus-5.5"
    lease = pr_lease.claim(tmp_path, pr["url"], agent)
    for _ in range(pr_state.TRIES + 1):  # a long session uses up no try
        assert _pass(tmp_path, forge)["prs"] == [] and forge.writes() == []
    pr_lease.release(tmp_path, pr["url"], agent, lease["token"])
    _pass(tmp_path, forge)
    assert set(pr["labels"]) == STALE


def test_a_lease_taken_after_the_search_is_respected(tmp_path: Path, forge: Forge,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    pr = forge.add(1)
    seen = iter([{}, {pr["url"]: {}}])
    monkeypatch.setattr(pr_state, "leases", lambda _out: next(seen))
    assert _pass(tmp_path, forge)["prs"][0]["problem"] and forge.writes() == []


def test_unreadable_leases_stop_the_pass(tmp_path: Path, forge: Forge) -> None:
    forge.add(1)
    (tmp_path / "pack_loop").mkdir()
    (tmp_path / "pack_loop" / pr_lease.LEASE_NAME).write_text("{")
    assert "leases" in _pass(tmp_path, forge)["skipped"] and forge.writes() == []


@pytest.mark.parametrize("since", ["review-in-progress", pr_labels.NEEDS_HUMAN])
def test_a_label_put_on_after_the_search_is_respected(tmp_path: Path, forge: Forge, since: str,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """A proven ``Draft: evidence`` PR would be marked ready, under the session or past the hold."""
    pr = forge.add(1, draft=True, body="Draft: evidence\n\nFixes it.\n")
    _validated(tmp_path, pr["diff"])
    searched = forge.open_prs("acme", "")
    pr["labels"] = [since]
    monkeypatch.setattr(forge, "open_prs", lambda *_a, **_kw: searched)
    rep = _pass(tmp_path, forge)
    assert not rep["prs"][0]["ready"] and pr["labels"] == [since]
    if since in pr_labels.IN_PROGRESS:
        assert forge.writes() == []


def test_a_pass_stopped_half_way_keeps_what_it_did(tmp_path: Path, forge: Forge,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    forge.add(1)
    forge.add(2)

    def fetch(repo: str, number: int) -> dict[str, Any]:
        if number == 2:
            raise KeyboardInterrupt
        raise merge_trust.PrUnavailable("GitHub: 502")

    monkeypatch.setattr(merge_trust, "fetch_pr", fetch)
    with pytest.raises(KeyboardInterrupt):
        _pass(tmp_path, forge)
    assert json.loads((tmp_path / pr_state.NAME).read_text())[f"{URL}1"]["tries"] == 1


def test_a_failed_refresh_is_tried_again_but_not_without_end(tmp_path: Path, forge: Forge) -> None:
    pr = forge.add(1)
    forge.down = {1}
    for _ in range(pr_state.TRIES):
        rep = _pass(tmp_path, forge)
        assert rep["prs"][0]["problem"] and forge.writes() == []
    assert _pass(tmp_path, forge)["prs"] == []
    forge.down = set()
    pr["head"] = "cd" * 20  # its state changed: tried again
    _pass(tmp_path, forge)
    assert set(pr["labels"]) == STALE


def test_one_prs_failure_spares_the_rest(tmp_path: Path, forge: Forge, monkeypatch: pytest.MonkeyPatch) -> None:
    forge.add(1)
    forge.add(2)
    label_pr = pr_state.pr_labeller.label_pr

    def flaky(repo: str, number: int, *a: Any, **kw: Any) -> dict[str, Any]:
        if number == 1:
            raise RuntimeError("GitHub 502")
        return label_pr(repo, number, *a, **kw)

    monkeypatch.setattr(pr_state.pr_labeller, "label_pr", flaky)
    rep = _pass(tmp_path, forge)
    assert rep["errors"] == 1 and rep["changed"] == 1 and set(forge.prs[2]["labels"]) == STALE


def test_a_cut_off_search_forgets_nobody(tmp_path: Path, forge: Forge) -> None:
    forge.add(1)
    _settle(tmp_path, forge)
    forge.cut_off = True
    rep = _pass(tmp_path, forge)
    assert rep["errors"] == 1 and rep["looked_at"] == 0
    forge.cut_off = False
    assert _pass(tmp_path, forge)["prs"] == []  # still settled
    del forge.prs[1]  # merged
    _pass(tmp_path, forge)
    assert (tmp_path / pr_state.NAME).read_text() == "{}"


def test_one_unreadable_pr_keeps_only_its_own_row(tmp_path: Path, forge: Forge,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """One PR with too many commits to list is an error on every pass: merged PRs' rows must still go."""
    forge.add(1)
    forge.add(2)
    _settle(tmp_path, forge)
    monkeypatch.setattr(forge, "open_prs", lambda *_a, **_kw: [
        {"url": f"{URL}1", "repo": REPO, "error": "commits unreadable: 250+"}])
    _pass(tmp_path, forge)
    assert set(json.loads((tmp_path / pr_state.NAME).read_text())) == {f"{URL}1"}


def test_the_report_says_what_changed_on_a_pr_with_a_problem(tmp_path: Path, forge: Forge,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    forge.add(1)
    monkeypatch.setattr(pr_card, "sync_pr", lambda *_a, **_kw: {"changed": False, "problem": "the body is too long"})
    text = pr_state.render(_pass(tmp_path, forge))
    assert "+needs-evidence" in text and "the body is too long" in text


def test_a_pass_has_a_limit_and_takes_what_changed_first(tmp_path: Path, forge: Forge,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    forge.add(1)
    _settle(tmp_path, forge)
    monkeypatch.setattr(pr_state, "MAX_REFRESHES", 2)
    held = forge.prs.pop(1)
    for n in (2, 3, 4):
        forge.add(n)
    forge.prs[1] = {**held, "head": "cd" * 20}
    rep = _pass(tmp_path, forge)
    assert [r["url"] for r in rep["prs"]] == [f"{URL}1", f"{URL}2"] and rep["waiting"] == 2
    for _ in range(6):
        _pass(tmp_path, forge)
    assert _pass(tmp_path, forge)["prs"] == [] and all(set(p["labels"]) == STALE for p in forge.prs.values())


def test_a_dry_run_writes_nothing(tmp_path: Path, forge: Forge) -> None:
    forge.add(1)
    rep = _pass(tmp_path, forge, dry_run=True)
    assert rep["changed"] == 1 and forge.writes() == [] and not (tmp_path / pr_state.NAME).exists()
    assert "would do" in pr_state.render(rep)


def test_a_profile_edits_no_pr(tmp_path: Path, forge: Forge, monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(what: str) -> None:
        raise profile.ProfileRefused(what)

    forge.add(1)
    monkeypatch.setattr(profile, "refuse", refused)
    with pytest.raises(profile.ProfileRefused, match="PR labels"):
        _pass(tmp_path, forge)
    assert forge.calls == []


def test_the_timer_is_installed_by_default() -> None:
    units = ROOT / "contrib" / "systemd" / "user"
    assert "ai-audit pr-state\n" in (units / "ai-audit-pr-state.service").read_text(encoding="utf-8")
    assert "OnCalendar=*:2/5" in (units / "ai-audit-pr-state.timer").read_text(encoding="utf-8")
    default = (ROOT / "scripts" / "install_overnight_timers.sh").read_text(encoding="utf-8").rpartition("  exit 0\nfi")[2]
    assert default.count("ai-audit-pr-state.timer") == 3 and default.count("ai-audit-pr-state.service") == 2
