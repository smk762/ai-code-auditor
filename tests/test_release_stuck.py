"""The nightly release of packs a dead claim holds (auditor/release_stuck.py)."""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from auditor import (
    blocked_packs,
    opened_prs,
    pack_feedback,
    pack_gc,
    pack_loop,
    pr_lease,
    release_stuck,
    revalidate,
    trust_metrics,
    validation_progress,
)
from auditor.agent_pack import (
    AgentCodingPack,
    load_pack,
    pack_file_path,
    rebuild_index,
    record_validation_attempt,
    update_pack_status,
    write_pack,
)
from tests.test_agent_pack import _mk_pack
from tests.test_revalidate import _repo

NOW = datetime.now(UTC)
SLUGS = {"argus-assay": "smk762/argus-assay", "argus-mint": "smk762/argus-mint"}
GROK, OPUS = "cursor:grok-4.7", "claude-code:claude-opus-5.6"
PR = "https://github.com/smk762/argus-assay/pull/7"


class Hub:
    """GitHub, as ``GitHubHub`` reads it."""

    def __init__(self) -> None:
        self.prs: dict[str, list[dict[str, Any]]] = {s: [] for s in SLUGS.values()}
        self.states: dict[str, str] = {}
        self.down: set[str] = set()
        self.unsearched: set[int] = set()  # PRs the search leaves out
        self.merged: dict[int, tuple[str, str]] = {}  # a merged PR's body and commit message

    def add(self, n: int, *, repo: str = "argus-assay", body: str = "", message: str = "fix", head: str = "fix/x",
            base: str = "dev") -> None:
        slug = SLUGS[repo]
        self.prs[slug].append({"number": n, "html_url": f"https://github.com/{slug}/pull/{n}", "title": "a fix", "body": body,
                               "message": message, "head": {"ref": head, "repo": {"full_name": slug}}, "base": {"ref": base}})

    def _call(self, method: str, path: str) -> Any:
        assert method == "GET"
        if "state=open" not in path:
            return {"body": self.merged[int(path.rsplit("/", 1)[1])][0]}
        slug = path.removeprefix("/repos/").split("/pulls?")[0]
        if slug in self.down:
            raise OSError("HTTP 502")
        page = int(path.rsplit("page=", 1)[1])
        return self.prs[slug][(page - 1) * release_stuck.PAGE:page * release_stuck.PAGE]

    def open_prs(self, owner: str, label: str, *, repos: set[str], tolerate_errors: bool) -> list[dict[str, Any]]:
        return [{"number": p["number"], "messages": [p["message"]]} for r in repos for p in self.prs[f"{owner}/{r}"]
                if p["number"] not in self.unsearched]

    def _pr_commits(self, slug: str, n: int) -> list[dict[str, Any]]:
        if n in self.merged:
            return [{"commit": {"message": self.merged[n][1]}}]
        return [{"commit": {"message": p["message"]}} for p in self.prs[slug] if p["number"] == n]

    def pr_state(self, slug: str, n: int) -> str:
        return self.states[f"https://github.com/{slug}/pull/{n}"]


@pytest.fixture
def hub() -> Hub:
    return Hub()


def _claim(out: Path, pid: str = "pack-one", *, days: float = 8, repo: str = "argus-assay", status: str = "claimed",
           agent: str = GROK, pr: str = "", **kw: Any) -> None:
    at = (NOW - timedelta(days=days)).isoformat()
    pack = _mk_pack(pid, repo=repo, kind="diff_audit", **kw)
    pack.status, pack.status_updated_at = status, at
    pack.status_history = [{"status": "open", "note": "", "at": at, "agent": OPUS}, {"status": status, "note": "", "at": at, "agent": agent}]
    pack.repair["draft_pr_url"] = pr
    write_pack(pack, out, preserve_status=False)
    rebuild_index(out)


def _run(out: Path, hub: Hub, **kw: Any) -> dict[str, Any]:
    return release_stuck.run(out, hub=hub, slugs=SLUGS, **{"now": NOW, "mirrors": {}, "refresh": lambda _out: [], **kw})


def _status(out: Path, pid: str = "pack-one") -> str:
    return str((load_pack(out, pid) or {})["status"])


@pytest.mark.parametrize("status", ["claimed", "in_progress"])
def test_a_stale_claim_without_a_pr_is_released_and_the_note_says_whose_it_was(tmp_path, hub, status) -> None:
    _claim(tmp_path, status=status)
    rep = _run(tmp_path, hub)
    assert [c["pack_id"] for c in rep["released"]] == ["pack-one"] and not rep["kept"]
    data = load_pack(tmp_path, "pack-one") or {}
    assert data["status"] == "open"
    assert all(s in data["status_note"] for s in (GROK, (NOW - timedelta(days=8)).isoformat()[:16], "nightly step", status))
    index = json.loads((tmp_path / "agent_packs" / "INDEX.json").read_text())["packs"]
    assert index[0]["status"] == "open"  # what the loop and the hand-offs read
    assert json.loads((tmp_path / release_stuck.REPORT_NAME).read_text())["released"][0]["holder"] == GROK


@pytest.mark.parametrize("pid, body, message", [
    ("pack-one", "", "fix: x\n\nPack: pack-one"), ("pack-one", "| `pack-one` | HIGH |", "fix"),
    ("pack-ARCH-CULL-001", "This is for pack-ARCH-CULL-001.", "fix")])
def test_an_open_pr_that_names_the_pack_keeps_the_claim(tmp_path, hub, pid, body, message) -> None:
    _claim(tmp_path, pid)
    hub.add(7, body=body, message=message)
    assert PR in _run(tmp_path, hub)["kept"][0]["why"] and _status(tmp_path, pid) == "claimed"


def test_a_pr_that_names_a_longer_id_is_another_packs(tmp_path, hub) -> None:
    _claim(tmp_path)
    hub.add(7, body="Pack: pack-one-more")
    assert _run(tmp_path, hub)["released"]


def test_a_pr_of_another_repo_or_one_the_search_leaves_out_counts_too(tmp_path, hub) -> None:
    _claim(tmp_path)
    _claim(tmp_path, "pack-two")
    hub.add(3, repo="argus-mint", message="Pack: pack-one")
    hub.add(7, message="Pack: pack-two")
    hub.unsearched = {7}
    assert not _run(tmp_path, hub)["released"]


def test_an_open_pr_past_the_first_page_keeps_the_claim(tmp_path, hub) -> None:
    _claim(tmp_path)
    for n in range(100, 100 + release_stuck.PAGE):
        hub.add(n)
    hub.add(7, body="Pack: pack-one")
    assert not _run(tmp_path, hub)["released"]


def test_the_packs_own_open_pr_keeps_the_claim(tmp_path, hub) -> None:
    _claim(tmp_path, pr=PR, status="in_progress")
    hub.add(7)
    assert not _run(tmp_path, hub)["released"]
    hub.prs["smk762/argus-assay"].clear()
    hub.states[PR] = "open"  # opened since the list was read
    assert not _run(tmp_path, hub)["released"] and _status(tmp_path) == "in_progress"


def test_a_registered_pack_pr_that_names_no_pack_keeps_its_agents_claims(tmp_path, hub) -> None:
    _claim(tmp_path)
    _claim(tmp_path, "pack-two", agent=OPUS)
    hub.add(7, body="rewritten since")
    opened_prs.register(tmp_path, agent=GROK, repo="argus-assay", pr=7, head="a" * 40, pack_backed=True)
    rep = _run(tmp_path, hub)
    assert [c["pack_id"] for c in rep["released"]] == ["pack-two"]  # not that agent's
    assert GROK in rep["kept"][0]["why"] and _status(tmp_path) == "claimed"


def test_a_release_pr_names_every_pack_it_ships_and_keeps_none(tmp_path, hub) -> None:
    _claim(tmp_path)
    hub.add(7, message="Pack: pack-one", head="dev", base="main")
    assert _run(tmp_path, hub)["released"]


@pytest.mark.parametrize("state, link", [("closed", ""), ("merged", PR)])
def test_a_pack_whose_pr_is_over_is_open_again_and_only_a_closed_prs_link_goes(tmp_path, hub, state, link) -> None:
    _claim(tmp_path, pr=PR, status="in_progress")
    hub.states[PR] = state
    assert _run(tmp_path, hub)["released"][0]["pr_was"] == state
    data = load_pack(tmp_path, "pack-one") or {}
    assert data["status"] == "open" and (data["repair"]["draft_pr_url"] or "") == link
    assert f"{PR} was {state}" in data["status_note"]


def test_a_pack_whose_own_pr_cannot_be_read_is_kept(tmp_path, hub) -> None:
    _claim(tmp_path, pr=PR)
    _claim(tmp_path, "pack-two")
    rep = _run(tmp_path, hub)  # GitHub doesn't know the PR: pr_state raises
    assert [c["pack_id"] for c in rep["released"]] == ["pack-two"] and _status(tmp_path) == "claimed"


@pytest.mark.parametrize("status", ["resolved", "wontfix", "unverified", "open"])
def test_a_pack_nobody_holds_is_never_written(tmp_path, hub, status) -> None:
    _claim(tmp_path, status=status)
    before = pack_file_path(tmp_path, "pack-one").read_bytes()
    assert _run(tmp_path, hub)["stale"] == 0 and pack_file_path(tmp_path, "pack-one").read_bytes() == before


@pytest.mark.parametrize("kind, governance, evidence", [
    ("class_guard", {"class_guard": {"argus-assay": {"commit": "a" * 40, "proof_test": "tests/test_g.py"}}}, None),
    ("class_guard", {"class_exemptions": {"argus-assay": {"reason": "no such code path here"}}}, None),
    ("class_guard", {}, {"kind": "tests"}), ("extraction", {}, {"kind": "tests"}), ("readiness", {}, {"kind": "tests"})])
def test_in_progress_that_records_progress_is_no_claim(tmp_path, hub, kind, governance, evidence) -> None:
    def stored(status: str) -> None:
        _claim(tmp_path, status=status)
        pack = AgentCodingPack.from_dict(load_pack(tmp_path, "pack-one") or {})
        pack.kind = kind
        pack.governance.update(governance)
        pack.verification["evidence"] = evidence
        write_pack(pack, tmp_path, preserve_status=False)
        rebuild_index(tmp_path)

    stored("in_progress")
    before = pack_file_path(tmp_path, "pack-one").read_bytes()
    assert _run(tmp_path, hub)["stale"] == 0 and pack_file_path(tmp_path, "pack-one").read_bytes() == before
    stored("claimed")  # an agent took the same pack, and died
    assert len(_run(tmp_path, hub)["released"]) == 1


@pytest.mark.parametrize("kind, evidence", [("class_guard", None), ("diff_audit", {"kind": "tests"})])
def test_in_progress_an_agent_set_is_a_claim(tmp_path, hub, kind, evidence) -> None:
    _claim(tmp_path, status="in_progress")
    pack = AgentCodingPack.from_dict(load_pack(tmp_path, "pack-one") or {})
    pack.kind, pack.verification["evidence"] = kind, evidence
    write_pack(pack, tmp_path, preserve_status=False)
    rebuild_index(tmp_path)
    assert len(_run(tmp_path, hub)["released"]) == 1


def test_a_fresh_claim_and_one_validated_since_are_live(tmp_path, hub) -> None:
    _claim(tmp_path, days=pack_loop.STALE_DAYS - 0.1)
    _claim(tmp_path, "pack-two")
    record_validation_attempt(tmp_path, "pack-two", {"at": (NOW - timedelta(days=1)).isoformat(), "outcome": "failed"})
    assert _run(tmp_path, hub)["stale"] == 0
    assert _status(tmp_path) == _status(tmp_path, "pack-two") == "claimed"


@pytest.mark.parametrize("days, stale", [(7.01, True), (6.99, False)])
def test_stale_means_what_the_loop_means_by_it(tmp_path, hub, days, stale) -> None:
    _claim(tmp_path, days=days)
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    picks, _ = pack_loop.select(tmp_path, now=NOW, checkout_map={"argus-assay": tmp_path})
    assert [p.stale_claim for p in picks] == [True] * stale
    assert len(_run(tmp_path, hub)["released"]) == stale


@pytest.mark.parametrize("change", ["claimed", "resolved"])
def test_a_claim_changed_between_the_read_and_the_write_is_left(tmp_path, hub, monkeypatch, change) -> None:
    """A release and a new claim in between leave the same status: the time it was set tells them apart."""
    _claim(tmp_path)
    real = release_stuck.open_pr

    def then_changed(*a: Any) -> str:
        _claim(tmp_path, days=0, status=change, agent=OPUS)
        return real(*a)

    monkeypatch.setattr(release_stuck, "open_pr", then_changed)
    rep = _run(tmp_path, hub)
    assert not rep["released"] and rep["kept"][0]["why"] == "it changed meanwhile"
    data = load_pack(tmp_path, "pack-one") or {}
    assert data["status"] == change and data["status_history"][-1]["agent"] == OPUS


def test_a_repo_whose_open_prs_cannot_be_read_releases_nothing_and_says_so(tmp_path, hub) -> None:
    _claim(tmp_path)
    _claim(tmp_path, "pack-two", repo="argus-mint")
    _claim(tmp_path, "pack-three", repo="not-mirrored")
    _claim(tmp_path, "pack-four", repo="argus-mint", impacted=["argus-assay"])  # its fix may be there
    hub.down = {"smk762/argus-assay"}
    rep = _run(tmp_path, hub)
    assert [c["pack_id"] for c in rep["released"]] == ["pack-two"]
    assert set(rep["unread"]) == {"argus-assay", "not-mirrored"}
    assert "Nothing released in argus-assay, not-mirrored" in release_stuck.summary(rep)


def test_commits_that_cannot_be_read_leave_the_repo_unread(tmp_path, hub, monkeypatch) -> None:
    _claim(tmp_path)
    hub.add(7)
    hub.unsearched = {7}
    monkeypatch.setattr(hub, "_pr_commits", lambda *_: (_ for _ in ()).throw(RuntimeError("250+ commits")))
    assert set(_run(tmp_path, hub)["unread"]) == {"argus-assay"} and _status(tmp_path) == "claimed"


def test_a_running_validation_or_a_held_lease_keeps_the_claim(tmp_path, hub) -> None:
    _claim(tmp_path)
    _claim(tmp_path, "pack-two", pr=PR)
    hub.states[PR] = "closed"
    until = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    (tmp_path / validation_progress.NAME).write_text(
        json.dumps({"runs": {"r": {"repo": "argus-assay", "packs": ["pack-one"], "until": until}}}))
    pr_lease.claim(tmp_path, PR, GROK)
    assert not _run(tmp_path, hub)["released"]


def test_a_refused_pack_keeps_its_feedback_and_stays_refused(tmp_path, hub) -> None:
    _claim(tmp_path)
    pack_feedback.record(tmp_path, "pack-one", category="false_positive", message="the input is checked by the caller")
    before = pack_feedback.for_pack(tmp_path, "pack-one")
    assert _run(tmp_path, hub)["released"][0]["feedback"] == "false_positive"
    assert pack_feedback.for_pack(tmp_path, "pack-one") == before
    picks, skipped = pack_loop.select(tmp_path, checkout_map={"argus-assay": tmp_path})
    assert not picks and len(skipped) == 1


def test_a_dry_run_says_the_same_and_writes_nothing(tmp_path, hub) -> None:
    _claim(tmp_path)
    (tmp_path / trust_metrics.PRS_CACHE_NAME).write_text('{"prs": []}')

    def files() -> dict[str, bytes]:
        return {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    before = files()
    rep = _run(tmp_path, hub, dry_run=True)
    assert [c["pack_id"] for c in rep["released"]] == ["pack-one"] and files() == before
    assert "to release: 1 of 1" in release_stuck.summary(rep)


def test_one_packs_failure_leaves_the_rest(tmp_path, hub, monkeypatch) -> None:
    _claim(tmp_path)
    _claim(tmp_path, "pack-two")
    real = release_stuck.write_pack

    def write(pack: Any, *a: Any, **kw: Any) -> Any:
        if pack.work_item_id == "pack-one":
            raise OSError("disk")
        return real(pack, *a, **kw)

    monkeypatch.setattr(release_stuck, "write_pack", write)
    rep = _run(tmp_path, hub)
    assert [c["pack_id"] for c in rep["released"]] == ["pack-two"] and "disk" in rep["kept"][0]["why"]


@pytest.mark.parametrize("what", ["run", "registered"])
def test_a_sign_of_work_in_another_impacted_repo_keeps_the_claim(tmp_path, hub, what) -> None:
    _claim(tmp_path, impacted=["argus-mint"])
    if what == "run":
        until = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        (tmp_path / validation_progress.NAME).write_text(
            json.dumps({"runs": {"r": {"repo": "argus-mint", "packs": ["pack-one"], "until": until}}}))
    else:
        hub.add(7, repo="argus-mint", body="rewritten since")
        opened_prs.register(tmp_path, agent=GROK, repo="argus-mint", pr=7, head="a" * 40, pack_backed=True)
    assert not _run(tmp_path, hub)["released"] and _status(tmp_path) == "claimed"


# ── what pack GC and revalidate do next ──────────────────────────────────────

def _gc(out: Path, now: datetime, mirrors: dict[str, pack_gc.Mirror] | None = None) -> list[tuple[str, str]]:
    scans = [trust_metrics.Scan(run_id="r", repo=repo, at=now, findings=[]) for repo in mirrors or {}]
    plan = pack_gc.plan(pack_gc.load_packs(out), scans, mirrors or {}, now=now,
                        expiry_from=blocked_packs.expiry_from(out, now=now))
    return [(c.pack_id, c.rule) for c in plan["closures"]]


def _seen(out: Path, days: float, pid: str = "pack-one", **location: Any) -> None:
    pack = AgentCodingPack.from_dict(load_pack(out, pid) or {})
    pack.provenance["detected_at"] = (NOW - timedelta(days=days)).isoformat()
    pack.location.update(location)
    write_pack(pack, out, preserve_status=False)


def test_a_released_old_pack_gets_the_whole_ttl_once(tmp_path, hub) -> None:
    _claim(tmp_path)
    _seen(tmp_path, 60)
    _run(tmp_path, hub)
    assert _gc(tmp_path, NOW) == _gc(tmp_path, NOW + timedelta(days=29)) == []
    # claimed and let go by an agent, then claimed and released again: the clock still runs from the first release
    update_pack_status(tmp_path, "pack-one", "claimed")
    update_pack_status(tmp_path, "pack-one", "open", "released a stale claim")
    update_pack_status(tmp_path, "pack-one", "claimed")
    assert _run(tmp_path, hub, now=NOW + timedelta(days=20))["released"]
    assert _gc(tmp_path, NOW + timedelta(days=29)) == []
    assert _gc(tmp_path, NOW + timedelta(days=31)) == [("pack-one", "expired")]
    _seen(tmp_path, -32)  # reported again after the release, so its own time counts
    assert _gc(tmp_path, NOW + timedelta(days=61)) == [] and _gc(tmp_path, NOW + timedelta(days=63))


def test_an_agents_own_release_never_restarts_the_clock(tmp_path) -> None:
    _claim(tmp_path)
    _seen(tmp_path, 60)
    update_pack_status(tmp_path, "pack-one", "open", "the nightly step released a stale claimed claim; expires_from")
    assert _gc(tmp_path, NOW) == [("pack-one", "expired")]


@pytest.fixture
def merged(tmp_path: Path, hub: Hub) -> tuple[Path, Path, dict[str, Any]]:
    """A stale claim on a pack whose fix merged, as PR 9, in a repo with that history."""
    repo, pr, _ = _repo(tmp_path)
    hub.merged[9] = ("| `pack-one` | HIGH |", "fix calc")
    out = tmp_path / "out"
    _claim(out)
    _seen(out, 60, file_path="app/calc.py", code_snippet="1| def add(a, b):\n2|     return a - b", line=2)
    at = subprocess.run(["git", "log", "-1", "--format=%cI"], cwd=repo, capture_output=True, text=True, check=True)
    return out, repo, {**pr, "repo": "argus-assay", "slug": SLUGS["argus-assay"], "number": 9, "base": "dev",
                       "title": "fix calc", "pack_ids": ["pack-one"], "merged_at": at.stdout.strip(),
                       "url": "https://github.com/smk762/argus-assay/pull/9"}


def test_a_pack_whose_fix_merged_is_unverified_and_revalidate_takes_it_before_gc_closes_it(merged, hub) -> None:
    out, repo, pr = merged
    for i in range(3):
        _claim(out, f"pack-a{i}", status="unverified")
    rep = _run(out, hub, mirrors={"argus-assay": repo}, refresh=lambda _out: [pr])
    assert (rep["released"][0]["to"], rep["released"][0]["fix"]) == ("unverified", pr["url"])
    assert _status(out) == "unverified" and pr["url"] in (load_pack(out, "pack-one") or {})["status_note"]
    gone = {"argus-assay": pack_gc.Mirror(repo)}
    assert _gc(out, NOW + timedelta(days=90), gone) == []
    (out / trust_metrics.PRS_CACHE_NAME).write_text(json.dumps({"prs": [pr]}))
    sent: list[dict[str, Any]] = []
    revalidate.run(out, limit=1, post=lambda body: sent.append(body) or {"passed": False}, git_dirs={"argus-assay": repo / ".git"})
    assert [(b["pack_id"], "return a + b" in b["patch"]) for b in sent] == [("pack-one", True)]  # first of four
    update_pack_status(out, "pack-one", "open")  # what the release did before: the fix is lost
    assert _gc(out, NOW, gone) == [("pack-one", "code_changed")]


@pytest.mark.parametrize("how", ["only mentioned", "another file", "another repo", "not on dev", "reported since", "reverted"])
def test_a_merged_pr_that_is_not_the_packs_fix_leaves_it_open(merged, hub, how) -> None:
    out, repo, pr = merged
    if how == "only mentioned":
        hub.merged[9] = ("| `pack-two` | HIGH |\n\nNot fixed: `pack-one`", "fix\n\nPack: pack-two")
    elif how == "another file":
        _seen(out, 60, file_path="app/nothing.py")
    elif how == "another repo":
        pr["repo"] = "argus-mint"
    elif how == "not on dev":
        pr["base"] = "feature"
    elif how == "reported since":
        _seen(out, -1, code_snippet="1| def add(a, b):\n2|     return a + b")  # the merged code
    else:
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
        later = {"GIT_COMMITTER_DATE": (NOW + timedelta(hours=1)).isoformat(), "PATH": "/usr/bin:/bin"}
        subprocess.run([*git, "revert", "--no-edit", "-m", "1", pr["merge_sha"]], cwd=repo, check=True, capture_output=True, env=later)
    rep = _run(out, hub, mirrors={"argus-assay": repo}, refresh=lambda _out: [pr])
    assert [(c["to"], c["fix"]) for c in rep["released"]] == [("open", "")], rep["kept"]


@pytest.mark.parametrize("back", [False, True])
def test_a_report_read_from_code_before_the_merge_hides_no_fix(merged, hub, back) -> None:
    out, repo, pr = merged
    _seen(out, -1)  # by date after the merge, and it cites the lines the merge took out
    if back:
        (repo / "app/calc.py").write_text("def add(a, b):\n    return a - b\n")
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "again"], cwd=repo, check=True)
    _run(out, hub, mirrors={"argus-assay": repo}, refresh=lambda _out: [pr])
    assert _status(out) == ("open" if back else "unverified")


def test_the_packs_linked_pr_needs_not_name_it(merged, hub) -> None:
    out, repo, pr = merged
    _claim(out, pr=pr["url"], status="in_progress")
    _seen(out, 60, file_path="app/calc.py")
    hub.merged[9], hub.states[pr["url"]] = ("", "fix calc"), "merged"
    _run(out, hub, mirrors={"argus-assay": repo}, refresh=lambda _out: [{**pr, "pack_ids": []}])
    assert _status(out) == "unverified"


def test_merged_prs_that_cannot_be_read_release_nothing_and_an_old_list_is_not_used(merged, hub) -> None:
    out, repo, pr = merged
    (out / trust_metrics.PRS_CACHE_NAME).write_text(json.dumps({"prs": []}))

    def down(_out: Path) -> list[dict[str, Any]]:
        raise RuntimeError("GitHub is down")

    rep = _run(out, hub, mirrors={"argus-assay": repo}, refresh=down)
    assert not rep["released"] and _status(out) == "claimed" and "merged PRs were not read" in release_stuck.summary(rep)
    (out / trust_metrics.PRS_CACHE_NAME).unlink()
    assert not _run(out, hub, mirrors={"argus-assay": repo}, dry_run=True)["released"]


@pytest.mark.parametrize("mirrors, sha", [({}, ""), (None, "0" * 40)])
def test_a_fix_the_mirror_cannot_show_yet_keeps_the_claim(merged, hub, mirrors, sha) -> None:
    out, repo, pr = merged
    rep = _run(out, hub, mirrors={"argus-assay": repo} if mirrors is None else mirrors,
               refresh=lambda _out: [{**pr, "merge_sha": sha or pr["merge_sha"]}])
    assert not rep["released"] and _status(out) == "claimed"


def test_no_stale_claim_asks_github_nothing(tmp_path) -> None:
    _claim(tmp_path, days=1)
    assert release_stuck.run(tmp_path, hub=None, slugs=SLUGS, now=NOW)["stale"] == 0


def test_the_nights_report_names_what_was_released_and_a_failure_is_only_said(tmp_path, hub, monkeypatch) -> None:
    _claim(tmp_path)
    report = tmp_path / release_stuck.NIGHTLY_REPORT
    report.write_text("# Nightly Repo Report\n")
    real = release_stuck.run
    monkeypatch.setattr(release_stuck, "run", lambda out, **kw: real(out, hub=hub, slugs=SLUGS, mirrors={}, refresh=lambda _: [], **kw))
    line = release_stuck.run_quietly(tmp_path)
    assert "pack-one (argus-assay)" in line and line in report.read_text()
    monkeypatch.setattr(release_stuck, "run", lambda *_a, **_k: 1 / 0)
    assert release_stuck.run_quietly(tmp_path).startswith("failed:")
