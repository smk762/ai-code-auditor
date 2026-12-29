"""Server-side attribution for the trust metrics (#546 task 2): a merged agent PR counts for the agent whose own token
ran validate_patch on its exact diff, never for the agent its trailers name."""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import agent_usage, merge_trust, pack_loop, trailers
from auditor import trust_metrics as tm

CC, CC_DASH, CUR = "claude-code:claude-opus-5.5", "claude-code:claude-opus-5-5", "cursor"
BEGAN = datetime(2026, 12, 7, 6, tzinfo=UTC)
NOW = datetime(2027, 1, 30, tzinfo=UTC)
OK = "validate_patch passed (repo=a, tool=pytest, evidence=repro)"


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="seconds")


def _run(fp: str, agent: str, at: datetime, repo: str = "a") -> dict:
    return {"at": _iso(at), "repo": repo, "fingerprint": fp, "agent": agent, "base_sha": "0" * 12,
            "packs": [{"id": "p1", "class": "ssrf"}]}


def _records(*runs: dict) -> dict:
    out: dict = {}
    for r in runs:
        out.setdefault((r["repo"], r["fingerprint"]), []).append(r)
    return out


def _pr(n: int, merged: datetime, *, claimed: tuple[str, ...] = (CC,), repo: str = "a") -> dict:
    return {"repo": repo, "number": n, "url": f"https://g/{repo}/{n}", "merged_at": _iso(merged),
            "merge_sha": f"{n:040x}", "pack_ids": ["p1"], "trailers": True, "claimed_agents": list(claimed)}


def _attribute(prs: list[dict], *runs: dict, fps: dict | None = None) -> dict:
    fps = fps if fps is not None else {}
    return tm.attribute(prs, _records(*runs), BEGAN, lambda pr: fps.get(pr["url"], {"fingerprint": f"fp{pr['number']}"}))


def _pack() -> tm.PackView:
    return tm.PackView(id="p1", kind="finding", repo="a", path="x.py", line=1, title="p1", status="resolved",
                       detected_at=None, run_id="r", finding_class="ssrf",
                       history=[{"status": "resolved", "note": OK, "at": "2026-12-01T00:00:00+00:00"}])


def _scopes(prs: list[dict], attribution: dict) -> dict:
    rows: list[dict] = []
    tm.agent_pr_metric(prs, lambda repo, since: [], now=NOW, rows=rows, attribution=attribution)
    packs = [_pack()]
    return tm.scope_metric(packs, tm.resolution_events(packs), {}, rows)


# ── what the scope metrics credit ────────────────────────────────────────────

def test_a_forged_agent_trailer_earns_nothing() -> None:
    """A PR whose trailers name an agent, with no validate_patch run by that agent's token on its diff, is unknown:
    its claim is kept for display, and no scope of the claimed agent is made from it."""
    pr = _pr(1, BEGAN + timedelta(days=1), claimed=(CC,))
    got = _attribute([pr])  # no run matches
    assert got[pr["url"]]["attribution"] == "unverified" and got[pr["url"]]["agent"] == "unknown"
    assert got[pr["url"]]["claimed_agents"] == [CC]
    out = _scopes([pr], got)
    assert set(out) == {"a/ssrf/unknown"}
    # and a row that carries an agent of its own without the server's verification counts for no one either
    assert tm.credited({"agent": CC, "claimed_agents": [CC], "agents": [CC]}) == "unknown"
    assert tm.credited({"agent": CC, "attribution": "unverified"}) == "unknown"


def test_a_run_by_the_agents_own_token_credits_it_whatever_the_trailers_say() -> None:
    pr = _pr(2, BEGAN + timedelta(days=1), claimed=(CUR,))
    got = _attribute([pr], _run("fp2", CC, BEGAN + timedelta(hours=20)))
    assert (got[pr["url"]]["attribution"], got[pr["url"]]["agent"]) == ("verified", CC)
    out = _scopes([pr], got)
    assert set(out) == {f"a/ssrf/{CC}"} and out[f"a/ssrf/{CC}"]["attribution"] == {"verified": 1}


def test_a_verified_prs_scopes_are_the_packs_its_runs_resolved_not_its_pack_trailers() -> None:
    merged = BEGAN + timedelta(days=1)
    pr = {**_pr(20, merged), "pack_ids": ["p1", "p9"]}  # p9 is claimed in the body or a Pack: trailer only
    got = _attribute([pr], _run("fp20", CC, merged - timedelta(hours=1)))
    assert got[pr["url"]]["packs"] == ["p1"]
    rows: list[dict] = []
    tm.agent_pr_metric([pr], lambda repo, since: [], now=NOW, rows=rows, attribution=got)
    other = tm.PackView(id="p9", kind="finding", repo="a", path="y.py", line=1, title="p9", status="resolved",
                        detected_at=None, run_id="r", finding_class="xss", history=[])
    packs = [_pack(), other]
    out = tm.scope_metric(packs, tm.resolution_events(packs), {}, rows)
    assert set(out) == {f"a/ssrf/{CC}"} and out[f"a/ssrf/{CC}"]["packs"] == 1


def test_a_run_recorded_after_the_merge_credits_no_one() -> None:
    pr = _pr(3, BEGAN + timedelta(days=1))
    got = _attribute([pr], _run("fp3", CC, BEGAN + timedelta(days=2)))
    assert got[pr["url"]]["attribution"] == "unverified"


def test_an_unclassified_pack_never_shares_a_scope_with_a_class_named_unclassified() -> None:
    """An empty ``finding_class`` is *no* class, not a class called "unclassified": the two keep distinct scope
    keys, so the packs of one never land in the other's window (and can't move its trust)."""
    assert tm.scope_key("a", "") != tm.scope_key("a", "unclassified")
    ok = "validate_patch passed (repo=a, tool=pytest, evidence=repro)"
    made = {c: tm.PackView(id=f"p{i}", kind="finding", repo="a", path="x.py", line=1, title="t",
                           status="resolved", detected_at=None, run_id="r", finding_class=c,
                           history=[{"status": "resolved", "note": ok, "at": "2026-11-01T00:00:00+00:00"}])
            for i, c in ((1, ""), (2, "unclassified"))}
    packs = list(made.values())
    rows = [{"url": "u", "repo": "a", "merged_at": "2026-11-02T00:00:00+00:00", "mature": True, "observed": True,
             "reverts": [], "pack_ids": ["p1", "p2"], "agent": CC, "attribution": "verified",
             "verified_packs": ["p1", "p2"]}]
    out = tm.scope_metric(packs, tm.resolution_events(packs), {}, rows)
    none, named = tm.scope_key("a", "", CC), tm.scope_key("a", "unclassified", CC)
    assert set(out) == {none, named}
    assert (out[none]["packs"], out[named]["packs"]) == (1, 1)  # one pack each, never both in one window


def test_a_shared_token_only_pr_is_unknown_and_a_shared_run_cancels_no_agent() -> None:
    merged = BEGAN + timedelta(days=1)
    only, both = _pr(4, merged), _pr(5, merged)
    got = _attribute([only, both], _run("fp4", "", merged - timedelta(hours=1)),
                     _run("fp5", "", merged - timedelta(hours=2)), _run("fp5", CC, merged - timedelta(hours=1)))
    assert (got[only["url"]]["attribution"], got[only["url"]]["agent"]) == ("unverified", "unknown")
    assert got[only["url"]]["problem"] == merge_trust.SHARED_TOKEN_ONLY
    assert (got[both["url"]]["attribution"], got[both["url"]]["agent"]) == ("verified", CC)


def test_two_agents_on_one_diff_cancel_to_unknown() -> None:
    merged = BEGAN + timedelta(days=1)
    pr = _pr(6, merged)
    got = _attribute([pr], _run("fp6", CC, merged - timedelta(hours=2)), _run("fp6", CUR, merged - timedelta(hours=1)))
    assert (got[pr["url"]]["attribution"], got[pr["url"]]["agent"]) == ("unverified", "unknown")
    assert "2 different agents" in got[pr["url"]]["problem"]


@pytest.mark.parametrize("agents", [[""], ["", CC], [CC, CUR], [CC, CC]])
def test_credited_agent_follows_merge_trust_derive(tmp_path: Path, agents: list[str]) -> None:
    """The scope metrics and /audit/autonomy/decide apply one rule to the runs on a diff."""
    diff = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n"
    for a in agents:
        assert merge_trust.record(tmp_path, repo="a", patch=diff, agent=a, base_sha="0" * 12,
                                  packs=[{"id": "p1", "class": ""}])
    d = merge_trust.derive("a", 1, tmp_path, fetch=lambda repo, n: {"diff": diff, "messages": []})
    runs = merge_trust.matching(tmp_path, "a", merge_trust.fingerprint(diff), merge_trust.context_fingerprint(diff))
    assert tm.credited_agent(runs) == (d.agent, "" if d.agent else d.problem)
    # the one-pass index holds exactly what matching returns
    index, began = tm.load_validated(tmp_path)
    assert index[("a", merge_trust.fingerprint(diff))] == runs and began is not None


def test_a_record_whose_binary_fingerprint_equals_its_fingerprint_is_indexed_once(tmp_path: Path) -> None:
    """load_validated appended the same record twice under one key when the binary fingerprint equalled the
    fingerprint, so a counting consumer saw the run twice."""
    rec = {**_run("fpsame", CC, BEGAN), "binary_fingerprint": "fpsame"}
    (tmp_path / merge_trust.RECORD_NAME).write_text(json.dumps(rec) + "\n", encoding="utf-8")
    index, _ = tm.load_validated(tmp_path)
    assert index[("a", "fpsame")] == [rec]


def test_decide_treats_the_two_spellings_as_one_agent(tmp_path: Path) -> None:
    diff = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n"
    for a in (CC_DASH, CC):
        assert merge_trust.record(tmp_path, repo="a", patch=diff, agent=a, base_sha="0" * 12,
                                  packs=[{"id": "p1", "class": ""}])
    d = merge_trust.derive("a", 1, tmp_path, fetch=lambda repo, n: {"diff": diff, "messages": []})
    assert (d.agent, d.problem) == (CC, "")


# ── one agent, one id ────────────────────────────────────────────────────────

def test_the_two_spellings_are_one_agent() -> None:
    assert trailers.parse_agent(CC_DASH) == trailers.parse_agent(CC) == CC
    assert trailers.agent_id("claude-code", "claude-opus-5-5") == CC
    assert trailers.agents(f"Fix\n\nAgent: {CC_DASH}") == [CC]  # the trailer an interactive session wrote
    assert trailers.render(Path("/nonexistent"), [], agent=CC_DASH) == f"Agent: {CC}"  # and pr-summary writes now
    assert pack_loop.agent_for("claude-opus-5-5") == CC
    assert trailers.agent_id("conductor", "anthropic/claude-sonnet-4-20250514") == "conductor:claude-sonnet-4-20250514"
    # old rows and records read canonically: a dashed run and a dotted run on one diff are one agent, not two
    merged = BEGAN + timedelta(days=1)
    pr = _pr(7, merged, claimed=(CC_DASH, CC))
    got = _attribute([pr], _run("fp7", CC_DASH, merged - timedelta(hours=2)), _run("fp7", CC, merged - timedelta(hours=1)))
    assert (got[pr["url"]]["attribution"], got[pr["url"]]["agent"]) == ("verified", CC)
    assert got[pr["url"]]["claimed_agents"] == [CC]
    assert tm.claimed_agents({"agents": [CC_DASH, CC]}) == [CC]  # a cache row from before the rename


# ── history from before the record ───────────────────────────────────────────

def test_old_unverified_history_is_labelled_not_merged_in() -> None:
    """A PR merged before validate_patch recorded tokens can only be trailer-attributed: it is unknown for trust,
    labelled before_record in its row and in its scope's counts, and never adds to the claimed agent's scope."""
    old, new = _pr(8, BEGAN - timedelta(days=20), claimed=(CC,)), _pr(9, BEGAN + timedelta(days=1), claimed=(CC,))
    got = _attribute([old, new], _run("fp8", CC, BEGAN - timedelta(days=21)), _run("fp9", CC, BEGAN + timedelta(hours=1)))
    assert got[old["url"]]["attribution"] == "before_record" and got[old["url"]]["agent"] == "unknown"
    rows: list[dict] = []
    m = tm.agent_pr_metric([old, new], lambda repo, since: [], now=NOW, rows=rows, attribution=got)
    assert m["attribution"] == {"verified": 1, "unverified": 0, "before_record": 1, "pending": 0}
    assert m["verified_mature"] == 1 and m["mature"] == 2
    assert {r["number"]: (r["attribution"], r["agent"], r["claimed_agents"]) for r in rows} == {
        8: ("before_record", "unknown", [CC]), 9: ("verified", CC, [CC])}
    packs = [_pack()]
    out = tm.scope_metric(packs, tm.resolution_events(packs), {}, rows)
    assert out[f"a/ssrf/{CC}"]["prs"] == 1 and out[f"a/ssrf/{CC}"]["attribution"] == {"verified": 1}
    assert out["a/ssrf/unknown"]["attribution"] == {"before_record": 1}


def test_a_pr_the_mirror_lacks_is_pending_and_nothing_without_a_record_is_verified() -> None:
    pr = _pr(10, BEGAN + timedelta(days=1))
    assert _attribute([pr], fps={pr["url"]: None})[pr["url"]]["attribution"] == "pending"
    assert tm.attribute([pr], {}, None, lambda p: {"fingerprint": "x"})[pr["url"]]["attribution"] == "before_record"


def test_every_row_says_when_it_merged_and_keeps_the_fingerprints_apart() -> None:
    """The documented row shape holds whatever the attribution: ``merged`` is the merge time (or None when it can't
    be read), never absent and never the merged diff's fingerprints, which live under ``fingerprint``."""
    merged = BEGAN + timedelta(days=1)
    old, new, pending = _pr(30, BEGAN - timedelta(days=2)), _pr(31, merged), _pr(32, merged)
    no_time = {**_pr(33, merged), "merged_at": None}
    got = _attribute([old, new, pending, no_time], _run("fp31", CC, merged - timedelta(hours=1)),
                     fps={pending["url"]: None})
    assert [got[p["url"]]["attribution"] for p in (old, new, pending, no_time)] == [
        "before_record", "verified", "pending", "unverified"]
    for pr in (old, new, pending, no_time):
        row = got[pr["url"]]
        assert "merged" in row and "fingerprint" in row, row  # a consumer reading either gets no KeyError
        assert row["merged"] is None or isinstance(row["merged"], str), row["merged"]
    assert got[new["url"]]["merged"].startswith(_iso(merged))
    assert got[new["url"]]["fingerprint"] == {"fingerprint": "fp31"}
    assert got[no_time["url"]]["merged"] is None
    assert got[pending["url"]]["fingerprint"] is None and got[old["url"]]["fingerprint"] is None


# ── the merged diff, from the mirror ─────────────────────────────────────────

def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=repo, check=True,
                          capture_output=True, text=True).stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "a"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    (repo / "x.py").write_text("".join(f"line {i}\n" for i in range(40)))
    (repo / "blob.bin").write_bytes(bytes(range(256)))
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _branch(repo: Path, name: str, *, binary: bool = False, text: str = "",
            blob: bytes = bytes(range(255, -1, -1))) -> str:
    """A PR branch off dev; returns the patch an agent would validate (dev...branch, as GitHub shows the PR)."""
    _git(repo, "checkout", "-q", "-b", name, "dev")
    changed = (repo / "x.py").read_text().replace("line 5\n", f"line 5 {text or name}\n")
    (repo / "x.py").write_text(changed)
    if binary:
        (repo / "blob.bin").write_bytes(blob)
    _git(repo, "commit", "-qam", f"fix {name}")
    patch = _git(repo, "diff", *(["--binary"] if binary else []), f"dev...{name}")
    _git(repo, "checkout", "-q", "dev")
    # dev moves on under the PR before it merges, in another part of the file
    (repo / "x.py").write_text((repo / "x.py").read_text().replace("line 30\n", f"line 30 {name}-dev\n"))
    _git(repo, "commit", "-qam", f"dev moves before {name}")
    return patch


def test_a_merge_commits_fingerprint_is_the_prs_diff(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    patch = _branch(repo, "pr1")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request #1", "pr1")
    assert tm.merged_fingerprints(repo, _git(repo, "rev-parse", "HEAD").strip()) == {
        "fingerprint": merge_trust.fingerprint(patch), "context_fingerprint": merge_trust.context_fingerprint(patch)}


def test_a_squash_merges_fingerprint_is_the_prs_diff(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    patch = _branch(repo, "pr2")
    _git(repo, "merge", "-q", "--squash", "pr2")
    _git(repo, "commit", "-qm", "Fix (#2)")
    assert tm.merged_fingerprints(repo, _git(repo, "rev-parse", "HEAD").strip()) == {
        "fingerprint": merge_trust.fingerprint(patch), "context_fingerprint": merge_trust.context_fingerprint(patch)}


def _merged_binary_pr(tmp_path: Path, name: str, blob: bytes) -> tuple[Path, str, str]:
    """A repo where a PR changing x.py (the same text each time) and blob.bin (to *blob*) merged: (repo, its
    --binary patch as the agent validated it, the merge sha)."""
    (tmp_path / name).mkdir()
    repo = _repo(tmp_path / name)
    patch = _branch(repo, "pr", binary=True, text="same", blob=blob)
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request #3", "pr")
    return repo, patch, _git(repo, "rev-parse", "HEAD").strip()


def test_a_binary_change_matches_only_the_same_bytes(tmp_path: Path) -> None:
    repo, patch, sha = _merged_binary_pr(tmp_path, "one", b"\x00first" * 40)
    got = tm.merged_fingerprints(repo, sha)
    assert got is not None and got["fingerprint"] == merge_trust.fingerprint(_git(repo, "diff", f"{sha}^1...{sha}^2"))
    assert got["binary_fingerprint"] == merge_trust.binary_fingerprint(patch)
    assert got["binary_blobs"] == merge_trust.binary_blobs(patch) == {
        "blob.bin": _git(repo, "rev-parse", f"{sha}^2:blob.bin").strip()}
    out = tmp_path / "out"
    out.mkdir()
    assert merge_trust.record(out, repo="a", patch=patch, agent=CC, base_sha="0" * 12,
                              packs=[{"id": "p1", "class": ""}])
    merged = datetime.now(UTC) + timedelta(minutes=5)
    same = {**_pr(3, merged), "merge_sha": sha}
    assert tm.attribute_prs(out, [same], {"a": repo})[same["url"]]["attribution"] == "verified"
    # the same text change with other bytes in the binary file: the run never made that change
    other_repo, _, other_sha = _merged_binary_pr(tmp_path, "two", b"\x00other" * 40)
    other = {**_pr(4, merged), "merge_sha": other_sha}
    assert tm.merged_fingerprints(other_repo, other_sha)["binary_fingerprint"] == got["binary_fingerprint"]
    got_other = tm.attribute_prs(out, [other], {"a": other_repo})[other["url"]]
    assert (got_other["attribution"], got_other["agent"]) == ("unverified", "unknown")


def test_a_binary_run_recorded_without_blobs_matches_nothing(tmp_path: Path) -> None:
    """A record from before blob shas (or one whose patch had none) can't show the bytes: the PR stays unverified."""
    repo, patch, sha = _merged_binary_pr(tmp_path, "one", b"\x00first" * 40)
    out = tmp_path / "out"
    out.mkdir()
    merged = datetime.now(UTC) + timedelta(minutes=5)
    for rec in ({"fingerprint": merge_trust.fingerprint(patch)},  # the plain fingerprint alone (before #553)
                {"fingerprint": merge_trust.fingerprint(patch),
                 "binary_fingerprint": merge_trust.binary_fingerprint(patch)}):
        (out / merge_trust.RECORD_NAME).write_text(json.dumps(
            {**rec, "at": _iso(datetime.now(UTC)), "repo": "a", "agent": CC, "packs": [{"id": "p1"}]}) + "\n")
        pr = {**_pr(3, merged), "merge_sha": sha}
        assert tm.attribute_prs(out, [pr], {"a": repo})[pr["url"]]["attribution"] == "unverified"


def test_a_run_that_kept_its_context_is_credited_only_where_it_was_made() -> None:
    at = datetime.now(UTC)
    rec = {"at": _iso(at), "repo": "a", "fingerprint": "f", "agent": CC, "packs": [{"id": "p1"}]}
    pr = _pr(5, at + timedelta(minutes=5))

    def credited(run: dict, context: str) -> str:
        merged = {"fingerprint": "f", "context_fingerprint": context}
        return tm.attribute([pr], {("a", "f"): [run]}, at, lambda p: merged)[pr["url"]]["attribution"]

    assert credited({**rec, "context_fingerprint": "c"}, "c") == "verified"
    assert credited({**rec, "context_fingerprint": "c"}, "other") == "unverified"
    assert credited(rec, "c") == "verified"  # recorded before the context was: merged work keeps its credit
    # beside a run that kept it, as decide reads the two: the newer one alone
    both = [{**rec, "agent": "claude-code:claude-sonnet-5.5"}, {**rec, "at": _iso(at + timedelta(minutes=1)), "context_fingerprint": "c"}]
    got = tm.attribute([pr], {("a", "f"): both}, at, lambda p: {"fingerprint": "f", "context_fingerprint": "c"})[pr["url"]]
    assert (got["attribution"], got["agent"]) == ("verified", CC)


def test_a_commit_the_mirror_lacks_is_none_and_the_cache_spares_the_mirror(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    patch = _branch(repo, "pr4")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request #4", "pr4")
    sha = _git(repo, "rev-parse", "HEAD").strip()
    pr = {"repo": "a", "url": "u4", "merge_sha": sha}
    assert tm.mirror_fingerprints({"a": repo})({**pr, "merge_sha": "f" * 40}) is None
    fps = tm.mirror_fingerprints({"a": repo})(pr)
    assert fps == {"fingerprint": merge_trust.fingerprint(patch),
                   "context_fingerprint": merge_trust.context_fingerprint(patch)}
    gone = tmp_path / "gone"
    assert tm.mirror_fingerprints({"a": gone}, {"u4": {"merge_sha": sha, "merged": fps}})(pr) == fps
    assert tm.mirror_fingerprints({"a": gone}, {"u4": {"merge_sha": "0" * 40, "merged": fps}})(pr) is None
    # one kept before the lines around the change were: read again, or used as it is when the mirror can't say
    older = {"u4": {"merge_sha": sha, "merged": {"fingerprint": fps["fingerprint"]}}}
    assert tm.mirror_fingerprints({"a": repo}, older)(pr) == fps
    assert tm.mirror_fingerprints({"a": gone}, older)(pr) == {"fingerprint": fps["fingerprint"]}
    # a cache entry from before this format is read again, not trusted
    assert tm.mirror_fingerprints({"a": gone}, {"u4": {"merge_sha": sha, "fingerprints": ["x"]}})(pr) is None


def test_attribution_is_kept_and_read_back(tmp_path: Path) -> None:
    (tmp_path / "m").mkdir()
    repo = _repo(tmp_path / "m")
    patch = _branch(repo, "pr5")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request #5", "pr5")
    out = tmp_path / "out"
    out.mkdir()
    assert merge_trust.record(out, repo="a", patch=patch, agent=CC, base_sha="0" * 12,
                              packs=[{"id": "p1", "class": "ssrf"}])
    merged = datetime.now(UTC) + timedelta(minutes=5)
    pr = {**_pr(5, merged, claimed=(CUR,)), "merge_sha": _git(repo, "rev-parse", "HEAD").strip()}
    got = tm.attribute_prs(out, [pr], {"a": repo})
    assert (got[pr["url"]]["attribution"], got[pr["url"]]["agent"]) == ("verified", CC)
    tm.write_attribution(out, got, at="now")
    assert tm.load_attribution(out) == got
    assert "server-verified" in json.loads((out / tm.ATTRIBUTION_NAME).read_text())["note"]


# ── agent usage ──────────────────────────────────────────────────────────────

def test_usage_counts_merged_prs_by_trailer_and_by_the_servers_record_apart() -> None:
    wins = agent_usage.windows(datetime(2026, 12, 10, tzinfo=UTC))
    at = datetime(2026, 12, 8, tzinfo=UTC)
    prs = [_pr(11, at, claimed=(CC,)), _pr(12, at, claimed=(CC_DASH,)), _pr(13, at, claimed=(CUR,))]
    attribution = {prs[0]["url"]: {"agent": CC, "attribution": "verified"},
                   prs[1]["url"]: {"agent": "unknown", "attribution": "unverified"},
                   prs[2]["url"]: {"agent": CC, "attribution": "verified"}}
    rep = agent_usage.compute(actions=[], packs=[], loop_runs=[], merged_prs=prs, spend=None, spend_ever=None,
                              unattributed_spend=None, wins=wins, agents=[CC, CUR], attribution=attribution)
    row = {r["key"]: r["windows"]["month"] for r in rep["rows"]}
    assert (row[f"agent:{CC}"]["prs_merged"], row[f"agent:{CC}"]["prs_merged_verified"]) == (2, 2)
    assert (row[f"agent:{CUR}"]["prs_merged"], row[f"agent:{CUR}"]["prs_merged_verified"]) == (1, 0)
    assert f"agent:{CC_DASH}" not in row  # one agent, one row


def test_a_merged_pr_without_a_merge_time_is_not_labelled_before_the_record() -> None:
    """A merged PR whose merged_at is missing can't be dated against the record: it is unverified with its own
    problem, never before_record (which means it merged before validate_patch recorded anything)."""
    pr = _pr(11, BEGAN + timedelta(days=1))
    pr["merged_at"] = None
    got = _attribute([pr], _run("fp11", CC, BEGAN + timedelta(hours=1)))[pr["url"]]
    assert got["attribution"] == "unverified" and got["agent"] == "unknown"
    assert "merged_at" in got["problem"]
