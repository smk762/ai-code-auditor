"""Labels on agent PRs (#1456, auditor/pr_labels.py): one vocabulary, set by the server from the facts."""
from __future__ import annotations

import http.client
import re
import subprocess
import urllib.error
from email.message import Message
from pathlib import Path

import pytest
import yaml

from auditor import autonomy, awaiting_evidence, merge_trust, pack_loop, pr_labeller, pr_labels

ROOT = Path(__file__).resolve().parents[1]
REPO = "lantern"
PACK = "pack-lantern-0123456789"
HEAD = "ab" * 20


def _diff(path: str = "src/app.py") -> str:
    return (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,3 +1,3 @@\n a = 0\n-x = 1\n+x = 2\n"
            " b = 0\n")


def _pack(out: Path, status: str = "resolved", kind: str = "repro", attempts: list | None = None,
          pack_id: str = PACK, finding_class: str = "", title: str = "Something is off") -> None:
    data = {"work_item_id": pack_id, "status": status, "kind": "finding",
            "narrative": {"title": title},
            "governance": {"finding_class": {"id": finding_class}} if finding_class else {},
            "verification": {"evidence": {"kind": kind}, "attempts": attempts or []}}
    p = out / "agent_packs" / f"{pack_id}.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(data), encoding="utf-8")


def _fetch(diff: str, title: str = "fix(x): src/app.py [0123456789]", body: str = "", draft: bool = True):
    msgs = [f"Fix it\n\nPack: {PACK}\nAgent: claude-code:claude-opus-5.5\n"]
    return lambda repo, number: {"title": title, "draft": draft, "state": "open", "head": HEAD, "body": body,
                                 "node_id": "PR_7", "messages": msgs, "diff": diff, "files": []}


def _validated(out: Path, diff: str) -> None:
    assert merge_trust.record(out, repo=REPO, patch=diff, agent="claude-code:claude-opus-5.5", base_sha="c" * 40,
                              packs=[{"id": PACK, "class": "silent_failure"}])


class Hub:
    """The REST calls ``pr_labels.apply`` and ``ensure`` make, recorded."""

    def __init__(self, existing: tuple[str, ...] = ()) -> None:
        self.calls: list[tuple[str, str, object]] = []
        self.existing = set(existing)

    def _call(self, method: str, path: str, body: object = None, *, accept: str = "") -> object:
        self.calls.append((method, path, body))
        if method == "POST" and path.endswith("/labels") and "/issues/" not in path:
            if isinstance(body, dict) and body.get("name") in self.existing:
                raise urllib.error.HTTPError(path, 422, "exists", Message(), None)
        return []


# ── the vocabulary ───────────────────────────────────────────────────────────

def test_every_sensitive_rule_in_the_autonomy_config_names_a_label() -> None:
    """A glob added to config/autonomy.yaml without a label here would only ever get touches-security."""
    cfg = autonomy.load_config()
    assert set(cfg.sensitive_paths) <= set(pr_labeller.SENSITIVE_PATH_LABEL), "map the new glob in SENSITIVE_PATH_LABEL"
    assert set(cfg.sensitive_classes) <= set(pr_labeller.CLASS_LABEL)
    for name, lb in pr_labels.LABELS.items():
        assert lb.name == name and len(lb.description) <= 100 and re.fullmatch(r"[0-9A-F]{6}", lb.color)
    assert {n for n, lb in pr_labels.LABELS.items() if lb.primary} == {pr_labels.NEEDS_HUMAN, pr_labels.NEEDS_EVIDENCE}


def test_the_house_rules_list_every_label_and_no_other() -> None:
    text = (ROOT / "auditor" / "house_rules.md").read_text(encoding="utf-8")
    table = text.split("## 8. Labels", 1)[1]
    listed = set(re.findall(r"^\| `([a-z-]+)` \|", table, re.MULTILINE))
    assert listed == set(pr_labels.LABELS)


def test_a_repo_with_no_github_mirror_returns_the_documented_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-8d43b0716e: the early return left out ready and readable, so pr_state's row.update read
    got["ready"] and got["readable"] and raised KeyError instead of recording the problem."""
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: "")
    got = pr_labeller.label_pr("no-mirror", 7, "/nonexistent", hub=object(), current=[], dry_run=True)
    assert got["ready"] is False and got["readable"] is False
    assert got["added"] == [] and got["removed"] == [] and "no GitHub mirror" in got["problem"]


def test_no_agent_text_or_code_adds_a_label_through_gh_pr_edit() -> None:
    """``gh pr edit --add-label`` exits 1 on these repos and changes nothing: the pack loop's needs-human never
    landed, and agents told to use it left their PRs unlabelled."""
    texts = [ROOT / "auditor" / "house_rules.md", ROOT / "AGENTS.md", ROOT / "CLAUDE.md",
             *sorted((ROOT / "auditor").rglob("*.py")), *sorted((ROOT / "docs").rglob("*.md"))]
    # a shell line that runs it, or an argv list that does; prose warning against it is fine
    run = re.compile(r"(?<!`)gh pr edit\b[^\n]*--(?:add|remove)-label|[\"']gh[\"'],\s*[\"']pr[\"'],\s*[\"']edit[\"']", re.M)
    bad = [str(p.relative_to(ROOT)) for p in texts if run.search(p.read_text(encoding="utf-8"))]
    assert bad == []
    assert run.search('gh pr edit 7 --add-label needs-human')
    assert run.search('["gh", "pr", "edit", url]')
    assert run.search("['gh', 'pr', 'edit', url]")
    assert run.search('subprocess.run(f"gh pr edit {n} --add-label needs-human", shell=True)')
    assert run.search('cmd = "gh pr edit 7 --add-label needs-human"')


# ── sensitive ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("paths", "title", "classes", "label"), [
    (["src/auth/session.py"], "", [], pr_labels.TOUCHES_AUTH),
    (["app.py"], "", ["fail_open"], pr_labels.TOUCHES_AUTH),
    (["app.py"], "Reject a forged login", [], pr_labels.TOUCHES_AUTH),
    ([".env.example"], "", [], pr_labels.TOUCHES_SECRETS),
    (["app.py"], "", ["secret_exposure"], pr_labels.TOUCHES_SECRETS),
    (["app.py"], "", ["ssrf"], pr_labels.TOUCHES_SECURITY),
    ([".github/workflows/ci.yml"], "", [], pr_labels.TOUCHES_WORKFLOWS),
    (["auditor/house_rules.md"], "", [], pr_labels.TOUCHES_HARNESS),
    (["config/autonomy.yaml"], "", [], pr_labels.TOUCHES_HARNESS),
    (["AGENTS.md"], "", [], pr_labels.TOUCHES_HARNESS),
    (["engines/x/CLAUDE.md"], "", [], pr_labels.TOUCHES_HARNESS),
    (["alembic/versions/1_add.py"], "", [], pr_labels.TOUCHES_MIGRATIONS),
    (["app.py"], "Purge old rows nightly", [], pr_labels.TOUCHES_DATA_DELETION),
    (["billing/plan.py"], "", [], pr_labels.TOUCHES_PAYMENTS),
])
def test_each_sensitive_area_gets_its_label(paths, title, classes, label) -> None:
    assert label in pr_labeller.sensitive(paths, title, classes)


@pytest.mark.parametrize(("paths", "title", "classes", "pack_titles"), [
    (["db/migrations/0001.sql"], "", [], []), (["a.py"], "", ["injection"], []), (["a.py"], "", [], ["Wipe the cache"]),
    (["a.py"], "", [], ["Token checked after use"]), (["src/credentials.py"], "x", ["silent_failure"], []),
])
def test_whatever_the_merge_gate_holds_sensitive_gets_a_label(paths, title, classes, pack_titles) -> None:
    """Labels err toward false positives: never fewer than ``autonomy.sensitive_reason`` holds sensitive."""
    cfg = autonomy.load_config()
    assert autonomy.sensitive_reason(cfg, classes, paths, title, pack_titles=pack_titles)
    assert pr_labeller.sensitive(paths, title, classes, pack_titles, cfg=cfg)


def test_an_ordinary_change_gets_no_sensitive_label() -> None:
    assert pr_labeller.sensitive(["src/app.py", "tests/test_app.py"], "fix(silent_failure): src/app.py") == {}


# ── evidence ─────────────────────────────────────────────────────────────────

def _ev(**kw) -> pr_labels.PackEvidence:
    return pr_labels.PackEvidence(PACK, **kw)


@pytest.mark.parametrize(("ran_on", "label"), [
    (_diff(), pr_labels.TEST_FAILING), (_diff("src/old.py"), pr_labels.EVIDENCE_STALE), ("", pr_labels.TEST_FAILING)])
def test_a_failure_on_an_earlier_change_is_stale_not_failing(tmp_path, ran_on, label) -> None:
    """The CI pass swaps test-failing for evidence-stale after a push. Put back from the failure before that push, it
    starts another paid session on a PR that only needs validating."""
    attempt = {"outcome": "failed", "reason": "E boom", "tool": "pytest",
               **({"change": merge_trust.fingerprint(ran_on)} if ran_on else {})}
    _pack(tmp_path, status="open", kind="none", attempts=[attempt])
    want = pr_labeller.wanted(REPO, 7, tmp_path, fetch=_fetch(_diff())).want
    assert set(want) == {pr_labels.NEEDS_EVIDENCE, label}


def test_a_failure_on_a_change_with_a_binary_file_is_failing(tmp_path) -> None:
    """validate_patch keeps the fingerprint of git's diff, which writes a binary file another way than GitHub's."""
    head = "diff --git a/i.png b/i.png\n"
    ours = f"{_diff()}{head}index {'1' * 40}..{'2' * 40} 100644\nGIT binary patch\nliteral 3\nKcmZ\n\n"
    theirs = f"{_diff()}{head}index 1111111..2222222 100644\nBinary files a/i.png and b/i.png differ\n"
    _pack(tmp_path, status="open", kind="none", attempts=[
        {"outcome": "failed", "reason": "E boom", "tool": "pytest", "change": merge_trust.attempt_fingerprint(ours)}])
    want = pr_labeller.wanted(REPO, 7, tmp_path, fetch=_fetch(theirs)).want
    assert set(want) == {pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_FAILING}


@pytest.mark.parametrize(("outcome", "reason", "ran_on", "label"), [
    ("failed", "E boom", "src/app.py", pr_labels.TEST_FAILING),
    ("passed", "none of the patch's tests fails on dev", "src/app.py", pr_labels.TEST_MISSING),
    ("skipped", "no recognised project type", "src/app.py", pr_labels.TEST_ENV_ERROR),
    ("resolved", "", "src/app.py", pr_labels.EVIDENCE_STALE),
    ("failed", "E boom", "src/old.py", pr_labels.EVIDENCE_STALE)])
def test_a_resolved_pack_whose_newest_run_on_this_diff_proved_nothing_says_why(tmp_path, outcome, reason, ran_on,
                                                                               label) -> None:
    """Such a run leaves the pack resolved on the diff before a push. Read as stale, the label the evidence sweeper put
    on for the agents to act on was gone minutes later."""
    _pack(tmp_path, attempts=[{"outcome": outcome, "reason": reason, "tool": "pytest",
                               "change": merge_trust.fingerprint(_diff(ran_on))}])
    want = pr_labeller.wanted(REPO, 7, tmp_path, fetch=_fetch(_diff())).want
    assert set(want) == {pr_labels.NEEDS_EVIDENCE, label}


@pytest.mark.parametrize(("pack", "label"), [
    (_ev(status="unverified", kind="none", last_outcome="unverified",
         last_reason="none of the patch's tests fails on dev"), pr_labels.TEST_MISSING),
    (_ev(status="in_progress", last_outcome="in_progress", last_reason="only lint ran"), pr_labels.TEST_MISSING),
    (_ev(status="claimed", last_outcome="in_progress", last_reason="tests timed out after 1200s"),
     pr_labels.TEST_TIMEOUT),
    (_ev(status="claimed", last_outcome="skipped", last_tool="skipped",
         last_reason="no recognised project type"), pr_labels.TEST_ENV_ERROR),
    (_ev(status="claimed", last_outcome="unverified", last_reason="pip install failed for torch"),
     pr_labels.TEST_ENV_ERROR),
    (_ev(status="claimed", last_outcome="failed", last_reason="E AssertionError"), pr_labels.TEST_FAILING),
    (_ev(status="claimed", last_outcome="not_applied", last_reason="patch failed"), pr_labels.EVIDENCE_STALE),
    (_ev(status="claimed"), pr_labels.EVIDENCE_STALE),
    (pr_labels.PackEvidence(PACK, found=False), pr_labels.EVIDENCE_STALE),
])
def test_a_pack_without_proof_says_what_is_missing(pack, label) -> None:
    got = pr_labels.evidence([pack], matched=[PACK])
    assert set(got) == {pr_labels.NEEDS_EVIDENCE, label}


def test_proof_is_what_the_evidence_bar_resolved_on_this_exact_diff() -> None:
    """A test_only resolution stands: the evidence bar resolves a finding about a test that way, and a stricter
    rule here would flag PRs no test could ever clear."""
    for kind in ("repro", "test_only", "tests", "non_code", "waiver"):
        assert pr_labels.evidence([_ev(status="resolved", kind=kind)], matched=[PACK]) == {}
    stale = pr_labels.evidence([_ev(status="resolved", kind="repro")], matched=[])
    assert set(stale) == {pr_labels.NEEDS_EVIDENCE, pr_labels.EVIDENCE_STALE}


def test_matched_given_as_a_one_shot_iterator_covers_every_pack() -> None:
    ids = [PACK, "pack-demo-ffffffffff"]
    packs = [pr_labels.PackEvidence(i, status="resolved", kind="repro") for i in ids]
    assert pr_labels.evidence(packs, matched=iter(ids)) == {}


def test_a_pack_file_is_read_for_its_evidence(tmp_path: Path) -> None:
    _pack(tmp_path, status="unverified", kind="none", finding_class="fail_open",
          attempts=[{"outcome": "resolved"}, {"outcome": "failed", "reason": "E boom", "tool": "pytest"}])
    ev = pr_labels.PackEvidence.load(tmp_path, PACK)
    assert (ev.status, ev.kind, ev.last_outcome, ev.finding_class) == ("unverified", "none", "failed", "fail_open")
    assert pr_labels.PackEvidence.load(tmp_path, "pack-lantern-ffffffffff").found is False


# ── one PR ───────────────────────────────────────────────────────────────────

def test_a_sensitive_pr_without_a_matching_run_wants_both_flags(tmp_path: Path) -> None:
    diff = _diff("src/auth.py")
    _pack(tmp_path)
    v = pr_labeller.wanted(REPO, 7, tmp_path, fetch=_fetch(diff))
    assert {pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH, pr_labels.NEEDS_EVIDENCE,
            pr_labels.EVIDENCE_STALE} <= set(v.want) and v.evidence_known


def test_a_proven_ordinary_pr_wants_no_label(tmp_path: Path) -> None:
    diff = _diff()
    _pack(tmp_path)
    _validated(tmp_path, diff)
    assert pr_labeller.wanted(REPO, 7, tmp_path, fetch=_fetch(diff)).want == {}


def test_a_pr_no_pack_produced_gets_no_evidence_label(tmp_path: Path) -> None:
    fetch = _fetch(_diff(".github/workflows/ci.yml"))

    def no_pack(repo: str, number: int) -> dict:
        return {**fetch(repo, number), "messages": ["chore: ci\n"]}

    v = pr_labeller.wanted(REPO, 7, tmp_path, fetch=no_pack)
    assert set(v.want) == {pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_WORKFLOWS} and not v.evidence_known


def test_an_unreadable_pr_changes_nothing() -> None:
    def down(repo, number):
        raise merge_trust.PrUnavailable("GitHub: 503")

    v = pr_labeller.wanted(REPO, 7, "reports", fetch=down)
    assert v.want == {} and not v.evidence_known and "503" in v.problem
    assert pr_labels.plan([pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT], v) == ([], [])


def test_code_never_takes_a_hold_off_and_clears_evidence_only_when_it_read_the_evidence() -> None:
    held = [pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH, pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT]
    proven = pr_labels.Verdict(want={}, evidence_known=True)
    assert pr_labels.plan(held, proven) == ([], [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT])
    assert pr_labels.plan(held, pr_labels.Verdict(want={}, evidence_known=False)) == ([], [])
    hub = Hub()
    pr_labels.apply(hub, "o/r", 7, add=[], remove=[pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH,
                                                   pr_labels.TEST_TIMEOUT])
    assert [c[1] for c in hub.calls if c[0] == "DELETE"] == ["/repos/o/r/issues/7/labels/test-timeout"]


# The draft cases (#1459 reviews): the sweep runs, then the re-validation. Each row is one way a draft ends up.

def _draft(want: dict | None = None, *, known: bool = True) -> pr_labels.Verdict:
    return pr_labels.Verdict(want=want or {}, evidence_known=known, draft=True)


def test_d1_a_proven_draft_has_its_evidence_labels_cleared_whatever_it_waited_on() -> None:
    for labels in ([pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT], [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_ENV_ERROR],
                   [pr_labels.LEGACY_EVIDENCE]):
        assert pr_labels.plan(labels, _draft()) == ([], labels), labels


def test_a_draft_keeps_the_old_label_until_proven_it_is_what_says_it_waits_on_evidence() -> None:
    unproven = _draft({pr_labels.NEEDS_EVIDENCE: "x", pr_labels.TEST_TIMEOUT: "x"})
    assert pr_labels.plan([pr_labels.LEGACY_EVIDENCE], unproven) == ([pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT], [])
    unread = _draft(known=False)
    assert pr_labels.plan([pr_labels.LEGACY_EVIDENCE], unread) == ([pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_ENV_ERROR], [])
    ready = pr_labels.Verdict(want={pr_labels.NEEDS_EVIDENCE: "x"}, evidence_known=True)
    assert pr_labels.plan([pr_labels.LEGACY_EVIDENCE], ready) == ([pr_labels.NEEDS_EVIDENCE], [pr_labels.LEGACY_EVIDENCE])


@pytest.mark.parametrize("body, reasons", [
    ("", None),
    ("## What\n\nNo line here. A draft: is not one.", None),
    ("Draft: evidence", {"evidence"}),
    ("draft:  Evidence, sensitive\n\n## What", {"evidence", "sensitive"}),
    ("**Draft:** blocked", {"blocked"}),
    ("## What\n\nfix\n\nDraft: evidence; waits-on-#12", {"evidence", "waits-on-#12"}),
    ("Draft:", set()),
])
def test_the_draft_line_is_read_word_by_word(body, reasons) -> None:
    got = pr_labels.draft_reasons(body)
    assert got == (None if reasons is None else frozenset(reasons))


@pytest.mark.parametrize("reasons, labels, ok", [
    ({"evidence"}, [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT], True),
    ({"evidence"}, [pr_labels.NEEDS_EVIDENCE, pr_labels.EVIDENCE_STALE], True),
    ({"evidence", "sensitive"}, [pr_labels.NEEDS_EVIDENCE], False),
    ({"blocked"}, [pr_labels.NEEDS_EVIDENCE], False),
    ({"evidence", "x"}, [], False),  # a word code doesn't know is something else it waits on
    (set(), [pr_labels.LEGACY_EVIDENCE], False),
    ({"evidence"}, [pr_labels.NEEDS_HUMAN], False),
    ({"evidence"}, [pr_labels.TOUCHES_AUTH], False),
    ({"evidence"}, [pr_labels.FIX_ATTEMPTS_EXHAUSTED], False),
    (None, [pr_labels.LEGACY_EVIDENCE], True),  # drafted before the line existed, by an agent, for evidence
    (None, [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT], False),  # the server's label says nothing of why
    (None, [pr_labels.LEGACY_EVIDENCE, pr_labels.NEEDS_HUMAN], False),
])
def test_code_readies_only_a_draft_that_waited_on_evidence_alone(reasons, labels, ok) -> None:
    rs = None if reasons is None else frozenset(reasons)
    assert pr_labels.may_ready(rs, labels) is ok


def test_d2_a_held_draft_has_its_evidence_cleared_and_keeps_the_hold() -> None:
    labels = [pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH, pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT]
    want = {pr_labels.NEEDS_HUMAN: "x", pr_labels.TOUCHES_AUTH: "x"}
    assert pr_labels.plan(labels, _draft(want)) == ([], [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT])


def test_d3_d5_a_proven_draft_no_run_waited_on_has_its_labels_cleared() -> None:
    for labels in ([pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING], [pr_labels.NEEDS_EVIDENCE, pr_labels.EVIDENCE_STALE]):
        assert pr_labels.plan(labels, _draft()) == ([], labels), labels


def test_an_unproven_draft_gets_its_true_labels_like_any_pr() -> None:
    want = {pr_labels.NEEDS_EVIDENCE: "x", pr_labels.EVIDENCE_STALE: "x"}
    assert pr_labels.plan([pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT], _draft(want)) == (
        [pr_labels.EVIDENCE_STALE], [pr_labels.TEST_TIMEOUT])


def test_d6_a_proven_ready_pr_has_its_labels_cleared() -> None:
    labels = [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT]
    assert pr_labels.plan(labels, pr_labels.Verdict(want={}, evidence_known=True)) == ([], labels)


def test_d4_a_handed_off_pr_is_re_validated_once_its_head_moves(tmp_path: Path) -> None:
    pr = {**_ev_pr((pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_FAILING)), "head": "1" * 40}
    failed = {"passed": False, "patch_applied": True, "errors": [], "failure_summary": ["test_x failed"]}
    hub = EvidenceHub([{**pr, "labels": [pr_labels.NEEDS_EVIDENCE]}])
    assert awaiting_evidence.run(tmp_path, hub=hub, post=lambda b: failed, repos={REPO})["counts"] == {"failed": 1}
    hub.prs = [pr]  # handed off: needs-human on, then a person fixed and pushed nothing yet, and took it off
    assert awaiting_evidence.run(tmp_path, hub=hub, post=_proven, repos={REPO})["outcomes"] == []
    hub.prs = [{**pr, "head": "2" * 40}]  # a new head
    assert awaiting_evidence.run(tmp_path, hub=hub, post=_proven, repos={REPO})["counts"] == {"proven": 1}
    assert hub.ready == ["PR_7"]


def test_a_handed_off_pr_whose_retry_times_out_is_still_retried_on_the_next_head(tmp_path: Path) -> None:
    pr = {**_ev_pr((pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_FAILING)), "head": "1" * 40}
    failed = {"passed": False, "patch_applied": True, "errors": [], "failure_summary": ["test_x failed"]}
    timed_out = {"passed": False, "patch_applied": True, "errors": ["tests timed out after 600s"]}
    hub = EvidenceHub([{**pr, "labels": [pr_labels.NEEDS_EVIDENCE]}])
    awaiting_evidence.run(tmp_path, hub=hub, post=lambda b: failed, repos={REPO})
    hub.prs = [{**pr, "head": "2" * 40}]
    assert awaiting_evidence.run(tmp_path, hub=hub, post=lambda b: timed_out, repos={REPO})["counts"] == {"env": 1}
    hub.prs = [{**pr, "head": "3" * 40}]
    assert awaiting_evidence.run(tmp_path, hub=hub, post=_proven, repos={REPO})["counts"] == {"proven": 1}


def test_the_sweeper_label_comes_off_only_with_the_evidence() -> None:
    on = [pr_labels.NEEDS_HUMAN, pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING, pr_labels.SWEEP_FAILED]
    want = {pr_labels.NEEDS_EVIDENCE: "x", pr_labels.TEST_MISSING: "x"}
    assert pr_labels.plan(on, pr_labels.Verdict(want=want, evidence_known=True)) == ([], [])
    assert pr_labels.plan(on, pr_labels.Verdict()) == ([], [])  # evidence not read
    assert pr_labels.plan(on, pr_labels.Verdict(evidence_known=True)) == ([], on[1:])


def test_the_old_evidence_label_is_swapped_for_the_new_one() -> None:
    v = pr_labels.Verdict(want={pr_labels.NEEDS_EVIDENCE: "x", pr_labels.TEST_MISSING: "x"}, evidence_known=True)
    assert pr_labels.plan([pr_labels.LEGACY_EVIDENCE], v) == (
        [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING], [pr_labels.LEGACY_EVIDENCE])
    unknown = pr_labels.Verdict()
    assert pr_labels.plan([pr_labels.LEGACY_EVIDENCE], unknown) == (
        [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_ENV_ERROR], [pr_labels.LEGACY_EVIDENCE])


def test_labels_go_on_through_rest_with_their_meaning() -> None:
    hub = Hub(existing=(pr_labels.NEEDS_HUMAN,))
    pr_labels.apply(hub, "o/r", 7, add=[pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH])
    created = {b["name"]: b for _m, path, b in hub.calls if path == "/repos/o/r/labels" and isinstance(b, dict)}
    assert created["touches-auth"]["description"] == pr_labels.LABELS["touches-auth"].description
    assert ("PATCH", "/repos/o/r/labels/needs-human") in [(c[0], c[1]) for c in hub.calls]  # corrected, not skipped
    assert ("POST", "/repos/o/r/issues/7/labels", {"labels": ["needs-human", "touches-auth"]}) in hub.calls


class ForgeHub(awaiting_evidence.GitHubHub):
    """GitHub's side of adding labels: the definitions it holds, what it answers, and which calls fail."""

    def __init__(self, defs: dict[str, dict] | None = None, **fails: Exception) -> None:
        super().__init__(token="t")
        self.defs = defs if defs is not None else {n: _defined(n) for n in pr_labels.LABELS}
        self.fails = fails  # by method, for the definition calls
        self.refuse_adds = 0
        self.answer: object = None  # what the add answers in place of the labels
        self.on: set[str] = {pr_labels.TEST_TIMEOUT}
        self.calls: list[tuple[str, str]] = []

    def _call(self, method: str, path: str, body=None, accept: str = "") -> object:
        self.calls.append((method, path))
        if "/issues/" in path:
            if method == "DELETE":
                self.on.discard(path.rsplit("/", 1)[1])
            elif method == "POST":
                if self.refuse_adds:
                    self.refuse_adds -= 1
                    raise _http(422)
                for n in body["labels"]:
                    self.defs.setdefault(n, {"name": n, "color": "ededed", "description": None})
                self.on |= set(body["labels"])
                if self.answer is not None:
                    return self.answer
            return [self.defs[n] for n in sorted(self.on) if n in self.defs]
        if method in self.fails:
            raise self.fails[method]
        name = body["name"] if method == "POST" else path.rsplit("/", 1)[1]
        if method == "POST" and name in self.defs:
            raise _http(422)
        self.defs[name] = {"name": name, **body}
        return self.defs[name]

    def writes(self, kind: str = "") -> list[tuple[str, str]]:
        return [c for c in self.calls if c[0] != "GET" and kind in c[1]]


def _http(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("u", code, "no", Message(), None)


def _defined(name: str) -> dict:
    lb = pr_labels.LABELS[name]
    return {"name": lb.name, "color": lb.color.lower(), "description": lb.description}  # GitHub's case


HOLD = [pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH, pr_labels.TOUCHES_SECRETS]
ADDED = ("POST", "/repos/o/r/issues/7/labels")
both_callers = pytest.mark.parametrize("put", [
    lambda hub, add, remove=(): pr_labels.apply(hub, "o/r", 7, add=add, remove=remove),
    lambda hub, add, remove=(): hub.labels("o/r", 7, add=add, remove=list(remove)),
], ids=["apply", "hub.labels"])


@both_callers
def test_labels_already_defined_right_cost_one_write(put) -> None:
    hub = ForgeHub()
    put(hub, HOLD)
    assert hub.writes() == [ADDED] and hub.on >= set(HOLD)


@both_callers
@pytest.mark.parametrize("exc", [_http(500), TimeoutError("slow"), http.client.IncompleteRead(b"")], ids=repr)
@pytest.mark.parametrize("answer", [None, []], ids=["differs", "not shown"])
def test_a_failed_definition_repair_leaves_the_labels_on_and_still_removes(put, exc, answer) -> None:
    """The labels hold the merge: a colour that can't be corrected must not undo the add or skip a remove."""
    hub = ForgeHub({n: {**_defined(n), "color": "000000"} for n in pr_labels.LABELS}, PATCH=exc)
    hub.answer = answer
    put(hub, HOLD, [pr_labels.TEST_TIMEOUT])
    assert hub.on == set(HOLD)
    assert [c[1] for c in hub.writes() if c[0] == "PATCH"] == [f"/repos/o/r/labels/{n}" for n in HOLD]
    assert [c[1] for c in hub.writes() if c[0] == "DELETE"] == ["/repos/o/r/issues/7/labels/test-timeout"]


@both_callers
@pytest.mark.parametrize("exc", [None, http.client.IncompleteRead(b"")], ids=repr)
def test_a_refused_add_defines_the_labels_and_tries_once_more(put, exc) -> None:
    hub = ForgeHub({}, **({"POST": exc} if exc else {}))
    hub.refuse_adds = 1
    put(hub, HOLD)
    assert hub.on >= set(HOLD) and hub.writes("/issues/") == [ADDED, ADDED]
    assert hub.writes()[1:4] == [("POST", "/repos/o/r/labels")] * 3  # defined between the two adds

    hub.refuse_adds = 2
    with pytest.raises(urllib.error.HTTPError):
        put(hub, HOLD)


@both_callers
@pytest.mark.parametrize("answer", [[], {}, [None, {"name": None}]], ids=repr)
def test_an_answer_that_does_not_show_the_labels_defines_them(put, answer) -> None:
    hub = ForgeHub({pr_labels.NEEDS_HUMAN: {**_defined(pr_labels.NEEDS_HUMAN), "description": "old"}})
    hub.answer = answer
    put(hub, HOLD)
    assert hub.on >= set(HOLD)
    assert {n: hub.defs[n]["description"] for n in HOLD} == {n: pr_labels.LABELS[n].description for n in HOLD}


@both_callers
def test_a_label_github_just_created_bare_is_corrected_once(put) -> None:
    hub = ForgeHub()
    del hub.defs[pr_labels.TOUCHES_AUTH]
    put(hub, HOLD)
    assert hub.writes() == [ADDED, ("PATCH", "/repos/o/r/labels/touches-auth")]


def test_case_and_a_null_description_are_no_difference(monkeypatch) -> None:
    monkeypatch.setitem(pr_labels.LABELS, "plain", pr_labels.Label("plain", "ABCDEF", "", "work"))
    hub = ForgeHub()
    pr_labels.repair(hub, "o/r", ["plain"], [{"name": "Plain", "color": "abcdef", "description": None}])
    assert hub.calls == []


def test_a_must_label_handoff_succeeds_when_only_the_definition_fails(monkeypatch, tmp_path: Path) -> None:
    hub, ran = ForgeHub({}, PATCH=http.client.IncompleteRead(b"")), []
    monkeypatch.setattr(awaiting_evidence, "GitHubHub", lambda: hub)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    pack_loop.needs_human("https://github.com/o/r/pull/7", tmp_path, "why", must_label=True)
    assert hub.on >= {pr_labels.NEEDS_HUMAN, pr_labels.FIX_ATTEMPTS_EXHAUSTED} and len(ran) == 1


def test_label_pr_puts_on_what_the_facts_say(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: "acme/lantern")
    _pack(tmp_path, status="unverified", kind="none", attempts=[{"outcome": "unverified", "reason": "no repro"}])
    hub = Hub()
    got = pr_labeller.label_pr(REPO, 7, tmp_path, hub=hub, current=[], fetch=_fetch(_diff()))
    assert got["added"] == [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING]
    assert ("POST", "/repos/acme/lantern/issues/7/labels", {"labels": got["added"]}) in hub.calls
    dry = Hub()
    pr_labeller.label_pr(REPO, 7, tmp_path, hub=dry, current=[], fetch=_fetch(_diff()), dry_run=True)
    assert dry.calls == []


class ReadyHub(Hub):
    def __init__(self, *, ready_fails: bool = False) -> None:
        super().__init__()
        self.ready_fails = ready_fails

    def mark_ready(self, node_id: str) -> None:
        if self.ready_fails:
            raise OSError("graphql down")
        self.calls.append(("READY", node_id, None))

    def comment(self, slug: str, number: int, body: str) -> None:
        self.calls.append(("COMMENT", f"{slug}#{number}", body))


def _proven_on_the_diff(out: Path, path: str = "src/app.py") -> str:
    diff = _diff(path)
    _pack(out)
    _validated(out, diff)
    return diff


def test_the_sweep_readies_a_proven_draft_that_waited_on_evidence_alone(tmp_path: Path, monkeypatch) -> None:
    """Ready first, then its labels off, then the comment: a failed ready leaves the labels for the next pass."""
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: "acme/lantern")
    diff = _proven_on_the_diff(tmp_path)
    hub = ReadyHub()
    labels = [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT]
    got = pr_labeller.label_pr(REPO, 7, tmp_path, hub=hub, current=labels, fetch=_fetch(diff, body="Draft: evidence"))
    assert got["ready"] and got["removed"] == labels
    kinds = [c[0] for c in hub.calls]
    assert kinds.index("READY") < kinds.index("DELETE") < kinds.index("COMMENT")
    dry = ReadyHub()
    assert pr_labeller.label_pr(REPO, 7, tmp_path, hub=dry, current=labels, fetch=_fetch(diff, body="Draft: evidence"),
                                dry_run=True)["ready"]
    assert dry.calls == []
    down = ReadyHub(ready_fails=True)
    with pytest.raises(OSError):
        pr_labeller.label_pr(REPO, 7, tmp_path, hub=down, current=labels, fetch=_fetch(diff, body="Draft: evidence"))
    assert down.calls == []


@pytest.mark.parametrize("body, labels, path", [
    ("Draft: evidence, blocked", [pr_labels.NEEDS_EVIDENCE], "src/app.py"),
    ("", [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT], "src/app.py"),  # no line: why is unknown
    ("Draft: evidence", [pr_labels.NEEDS_EVIDENCE, pr_labels.NEEDS_HUMAN], "src/app.py"),  # a person's hold
    ("Draft: evidence", [pr_labels.NEEDS_EVIDENCE], "src/auth/session.py"),  # the diff earns a hold
])
def test_the_sweep_leaves_any_other_proven_draft_a_draft(tmp_path: Path, monkeypatch, body, labels, path) -> None:
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: "acme/lantern")
    diff = _proven_on_the_diff(tmp_path, path)
    hub = ReadyHub()
    got = pr_labeller.label_pr(REPO, 7, tmp_path, hub=hub, current=labels, fetch=_fetch(diff, body=body))
    assert not got["ready"] and "READY" not in [c[0] for c in hub.calls]
    assert pr_labels.NEEDS_EVIDENCE in got["removed"]  # its labels still tell the truth


def test_the_sweep_readies_an_old_agent_draft_by_its_old_label_and_nothing_unproven(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: "acme/lantern")
    diff = _proven_on_the_diff(tmp_path)
    hub = ReadyHub()
    got = pr_labeller.label_pr(REPO, 7, tmp_path, hub=hub, current=[pr_labels.LEGACY_EVIDENCE], fetch=_fetch(diff))
    assert got["ready"] and got["removed"] == [pr_labels.LEGACY_EVIDENCE]
    stale = ReadyHub()  # proven, but on another diff: the evidence is stale, so it stays a draft
    got = pr_labeller.label_pr(REPO, 7, tmp_path, hub=stale, current=[pr_labels.NEEDS_EVIDENCE],
                               fetch=_fetch(_diff("src/other.py"), body="Draft: evidence"))
    assert not got["ready"] and pr_labels.EVIDENCE_STALE in got["added"]
    ready_pr = ReadyHub()
    got = pr_labeller.label_pr(REPO, 7, tmp_path, hub=ready_pr, current=[], fetch=_fetch(diff, body="Draft: evidence",
                                                                                      draft=False))
    assert not got["ready"]


# ── every open agent PR ──────────────────────────────────────────────────────

class SweepHub(Hub):
    def __init__(self, prs: list[dict]) -> None:
        super().__init__()
        self.prs = prs

    def open_prs(self, owner: str, label: str, *, query: str = "") -> list[dict]:
        assert label == "" and query == "base:dev"
        return self.prs


def _open(n: int, *, body: str = "", messages: tuple[str, ...] = (), repo: str = REPO) -> dict:
    return {"url": f"https://github.com/acme/{repo}/pull/{n}", "number": n, "repo": repo, "slug": f"acme/{repo}",
            "body": body, "labels": [], "messages": list(messages), "draft": True, "head": HEAD}


def test_the_sweep_labels_agent_prs_only_and_one_failure_spares_the_rest(tmp_path: Path, monkeypatch) -> None:
    seen: list[int] = []

    def label_pr(repo, number, out, *, hub, current, dry_run):
        seen.append(number)
        if number == 2:
            raise RuntimeError("GitHub 502")
        return {"added": ["needs-evidence"], "removed": [], "want": {}, "evidence_known": True, "problem": ""}

    monkeypatch.setattr(pr_labeller, "label_pr", label_pr)
    hub = SweepHub([_open(1, body=f"| `{PACK}` | open |"), _open(2, messages=("x\n\nAgent: cursor:grok-4.7\n",)),
                    _open(3, body="a person's own change"), _open(4, body=f"Pack: {PACK}", repo="elsewhere")])
    rep = pr_labeller.sweep(tmp_path, hub=hub, owner="acme", repos={REPO})
    assert seen == [1, 2] and rep["changed"] == 1 and rep["errors"] == 1


def test_the_sweep_records_a_pr_with_no_url_and_keeps_going(tmp_path: Path, monkeypatch) -> None:
    """A forge row missing ``url`` must not abort the sweep: the success and error paths used to KeyError."""
    seen: list[int] = []

    def label_pr(repo, number, out, *, hub, current, dry_run):
        seen.append(number)
        if number == 1:
            raise RuntimeError("GitHub 502")
        return {"added": ["needs-evidence"], "removed": [], "want": {}, "evidence_known": True, "problem": ""}

    monkeypatch.setattr(pr_labeller, "label_pr", label_pr)
    missing = _open(1, body=f"Pack: {PACK}")
    del missing["url"]
    hub = SweepHub([missing, _open(2, body=f"Pack: {PACK}")])
    rep = pr_labeller.sweep(tmp_path, hub=hub, owner="acme", repos={REPO})
    assert seen == [1, 2] and rep["changed"] == 1 and rep["errors"] == 1
    assert [r["url"] for r in rep["prs"]] == [
        f"https://github.com/acme/{REPO}/pull/1", f"https://github.com/acme/{REPO}/pull/2"]


class RaisingSweepHub(Hub):
    """A hub whose open_prs has no ``tolerate_errors`` and raises on the fetch (one repo's 502)."""

    def open_prs(self, owner: str, label: str, *, query: str = "") -> list[dict]:
        raise RuntimeError("GitHub 502 on the search")


class RaisingScopedSweepHub(Hub):
    """The same fetch failure, from a hub that takes ``repos`` but not ``tolerate_errors``."""

    def open_prs(self, owner: str, label: str, *, query: str = "", repos=None) -> list[dict]:
        raise RuntimeError("GitHub 502 on the search")


@pytest.mark.parametrize("hub_cls", [RaisingSweepHub, RaisingScopedSweepHub])
def test_a_fetch_error_from_a_hub_without_tolerate_errors_does_not_abort_the_sweep(
        tmp_path: Path, monkeypatch, hub_cls) -> None:
    labelled: list[int] = []
    monkeypatch.setattr(pr_labeller, "label_pr", lambda *a, **k: labelled.append(1))
    rep = pr_labeller.sweep(tmp_path, hub=hub_cls(), owner="acme", repos={REPO})
    assert labelled == [] and rep["errors"] == 1
    assert "GitHub 502" in rep["prs"][0]["error"]


def test_the_sweep_never_widens_to_every_repo(tmp_path: Path, monkeypatch) -> None:
    from auditor import repo_paths

    def unreadable():
        raise repo_paths.MirrorsUnreadable("no mirrors config")

    monkeypatch.setattr(repo_paths, "suite_repos", unreadable)
    assert pr_labeller.sweep(tmp_path, hub=SweepHub([_open(1, body=f"Pack: {PACK}")]))["skipped"]


# ── the loops that hand a PR over ────────────────────────────────────────────

def test_the_pack_loops_handoff_labels_through_rest_and_still_comments(monkeypatch, tmp_path: Path) -> None:
    hub, ran = Hub(), []
    monkeypatch.setattr(awaiting_evidence, "GitHubHub", lambda: hub)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    pack_loop.needs_human("https://github.com/acme/lantern/pull/9", tmp_path, "still red after 3 fix attempts")
    assert ("POST", "/repos/acme/lantern/issues/9/labels",
            {"labels": ["needs-human", "fix-attempts-exhausted"]}) in hub.calls
    assert [c[:3] for c in ran] == [["gh", "pr", "comment"]]

    def no_token():
        raise RuntimeError("no GitHub token")

    monkeypatch.setattr(awaiting_evidence, "GitHubHub", no_token)
    pack_loop.needs_human("https://github.com/acme/lantern/pull/9", tmp_path, "why", reason="agent-unavailable")
    # no token in the env (the loop's services log in through gh): the same REST add goes through gh api
    assert ["gh", "api", "--method", "POST", "repos/acme/lantern/issues/9/labels", "-f", "labels[]=needs-human",
            "-f", "labels[]=agent-unavailable"] in ran
    assert [c[:3] for c in ran][-1] == ["gh", "pr", "comment"]  # the comment still tells a person


class EvidenceHub:
    def __init__(self, prs: list[dict], diff: str = "diff --git a/x.py b/x.py\n") -> None:
        self.prs, self.diff = prs, diff
        self.label_calls: list[tuple[int, list[str], list[str]]] = []
        self.ready: list[str] = []
        self.comments: list[str] = []

    def open_prs(self, owner, label, *, query=""):
        return [p for p in self.prs if label in p["labels"]]

    def compare(self, slug, base, head):
        return "b" * 40, self.diff

    def comment(self, slug, number, body):
        self.comments.append(body)

    def labels(self, slug, number, *, add, remove):
        self.label_calls.append((number, add, remove))

    def drop_label(self, slug, number, name):
        return False

    def mark_ready(self, node_id):
        self.ready.append(node_id)


def _ev_pr(labels: tuple[str, ...]) -> dict:
    return {**_open(7, body="Draft: evidence", messages=(f"Fix\n\nPack: {PACK}\n",)), "labels": list(labels), "node_id": "PR_7",
            "base_branch": "dev"}


def _proven(body):
    return {"passed": True, "patch_applied": True, "packs": [{"id": PACK, "status": "resolved", "evidence": "repro"}]}


def test_the_re_validation_selects_what_a_re_run_can_clear(tmp_path: Path) -> None:
    hub = EvidenceHub([{**_ev_pr((pr_labels.LEGACY_EVIDENCE,)), "number": 1},
                       {**_ev_pr((pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT)), "number": 2,
                        "url": "u/2"},
                       {**_ev_pr((pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING)), "number": 3, "url": "u/3"},
                       {**_ev_pr((pr_labels.NEEDS_EVIDENCE, pr_labels.NEEDS_HUMAN)), "number": 4, "url": "u/4"}])
    rep = awaiting_evidence.run(tmp_path, hub=hub, post=_proven, repos={REPO})
    assert sorted(o["number"] for o in rep["outcomes"]) == [1, 2, 3]
    assert sorted(hub.label_calls) == [(1, [], [pr_labels.LEGACY_EVIDENCE]),
                                       (2, [], [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT]),
                                       (3, [], [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING])]


def test_a_proven_draft_with_a_sensitive_diff_stays_a_draft_for_a_person(tmp_path: Path) -> None:
    hub = EvidenceHub([_ev_pr((pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT))],
                      diff=_diff("src/auth/session.py"))
    rep = awaiting_evidence.run(tmp_path, hub=hub, post=_proven, repos={REPO}, held=pr_labeller.held_for)
    assert rep["counts"] == {"proven": 1} and hub.ready == []
    assert hub.label_calls == [(7, [pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH],
                                [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT])]
    assert "stays a draft for a person" in hub.comments[0]


def test_a_proven_draft_whose_line_names_more_than_evidence_stays_a_draft(tmp_path: Path) -> None:
    """Proof drops the evidence labels of every draft; only one that says it waits on evidence alone is marked
    ready. One with no line, or another reason in it, waits on something code can't see."""
    for i, body in enumerate(("Draft: evidence, blocked", "", "Draft: sensitive")):
        hub = EvidenceHub([{**_ev_pr((pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT)), "body": body}])
        (tmp_path / str(i)).mkdir()
        rep = awaiting_evidence.run(tmp_path / str(i), hub=hub, post=_proven, repos={REPO}, held=pr_labeller.held_for)
        assert rep["counts"] == {"proven": 1} and hub.ready == [], body
        assert hub.label_calls == [(7, [], [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT])]
        assert "stays a draft" in hub.comments[0]
    hub = EvidenceHub([_ev_pr((pr_labels.NEEDS_EVIDENCE, pr_labels.EVIDENCE_STALE))])
    (tmp_path / "e").mkdir()
    awaiting_evidence.run(tmp_path / "e", hub=hub, post=_proven, repos={REPO}, held=pr_labeller.held_for)
    assert hub.ready == ["PR_7"]  # what it was labelled with doesn't matter: its line said evidence


@pytest.mark.parametrize("labels, handed", [
    ((pr_labels.NEEDS_HUMAN,), True),  # a person's or an older loop's, no reason
    ((pr_labels.NEEDS_HUMAN, pr_labels.FIX_ATTEMPTS_EXHAUSTED), True),
    ((pr_labels.NEEDS_HUMAN, pr_labels.AGENT_CANT_FIX), True),
    ((pr_labels.NEEDS_HUMAN, pr_labels.TEST_FAILING), True),  # the re-validation's handoff
    ((pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_HARNESS), False),  # a hold on the merge only
    ((pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH, pr_labels.AGENT_UNAVAILABLE), True),
    ((pr_labels.TOUCHES_AUTH,), False),
])
def test_a_touches_hold_alone_keeps_the_cleanup_crew_on_the_pr(labels, handed) -> None:
    from auditor import unblock

    assert pr_labels.handed_off(labels) is handed
    view = {"state": "OPEN", "labels": [{"name": n} for n in labels],
            "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "FAILURE"}]}
    assert unblock.state_of(view) == ("needs_human" if handed else "red")


def test_every_caller_of_the_re_validation_reads_the_diff_for_a_hold() -> None:
    """Without *held* only the PR's own labels hold it: the nightly run and the CLI pass the diff check."""
    import ast

    def callee(node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return f"{callee(node.value)}.{node.attr}"
        return ""

    # Resolve the local names used by each file instead of relying on a hard-coded
    # spelling: the nightly imports run_quietly under an alias, while the CLI
    # imports the module and calls its run attribute.
    expected_calls = {"pipelines/nightly_repo_audit.py": 1, "cli.py": 1}
    for f, expected in expected_calls.items():
        tree = ast.parse((ROOT / f).read_text(encoding="utf-8"), filename=f)
        targets: set[str] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            module = node.module or ""
            for imported in node.names:
                source = f"{module}.{imported.name}"
                if source == "auditor.awaiting_evidence" or module == "auditor.awaiting_evidence":
                    targets.add(imported.asname or imported.name)
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and callee(n.func) in targets
                 or isinstance(n, ast.Call) and callee(n.func).startswith(tuple(f"{target}." for target in targets))]
        assert len(calls) == expected, f"{f} has {len(calls)} calls to the re-validation, expected {expected}"
        for call in calls:
            held = [k.value for k in call.keywords if k.arg == "held"]
            ok = bool(held) and (
                (isinstance(held[0], ast.Name) and held[0].id == "held_for")
                or (isinstance(held[0], ast.Attribute) and isinstance(held[0].value, ast.Name)
                    and held[0].value.id == "pr_labeller" and held[0].attr == "held_for"))
            assert ok, f"{f}:{call.lineno} calls the re-validation without held=held_for or held=pr_labeller.held_for"

    held = awaiting_evidence.labels_hold({"labels": [pr_labels.TOUCHES_AUTH, pr_labels.NEEDS_EVIDENCE]})
    assert held("") == {pr_labels.TOUCHES_AUTH: "labelled touches-auth"}


# ── registration ─────────────────────────────────────────────────────────────

def test_registering_a_pr_labels_it_and_a_label_failure_never_refuses_it(client, monkeypatch) -> None:
    from auditor import agent_tokens, opened_prs

    monkeypatch.setattr(opened_prs, "lookup", lambda repo, number: opened_prs.ForgePr(head=HEAD, pack_backed=True))
    tok = agent_tokens.add("claude-code:claude-opus-5.5", "work")
    monkeypatch.setattr(pr_labeller, "label_pr", lambda repo, pr, out: {"added": ["needs-human", "touches-auth"],
                                                                      "removed": [], "problem": ""})
    r = client.post("/audit/prs/opened", json={"repo": REPO, "pr": 7}, headers={"X-API-Token": tok})
    assert r.status_code == 200 and r.json()["labels"] == {"added": ["needs-human", "touches-auth"], "removed": []}

    def down(repo, pr, out):
        raise urllib.error.URLError("GitHub unreachable")

    monkeypatch.setattr(pr_labeller, "label_pr", down)
    r = client.post("/audit/prs/opened", json={"repo": REPO, "pr": 8}, headers={"X-API-Token": tok})
    assert r.status_code == 200 and r.json()["recorded"] is True and "unreachable" in r.json()["labels"]["error"]


# ── follow-up fixes for the five review findings on #1459 ────────────────────

def test_an_unreadable_pr_preserves_legacy_awaiting_evidence_on_old_drafts() -> None:
    """Finding 1: when GitHub is unreachable, wanted() does not know whether the PR is a draft, so plan()
    must change no labels at all (preserving awaiting-evidence on pre-Draft:-line drafts)."""
    def down(repo, number):
        raise merge_trust.PrUnavailable("GitHub: 503")

    v = pr_labeller.wanted(REPO, 7, "reports", fetch=down)
    assert not v.readable and not v.evidence_known and "503" in v.problem
    assert pr_labels.plan([pr_labels.LEGACY_EVIDENCE], v) == ([], [])
    assert not v.ready([pr_labels.LEGACY_EVIDENCE])


def test_human_only_stops_agents_even_on_a_sensitive_pr() -> None:
    """Finding 2: adding human-only hands a PR to a person even when needs-human + touches-* are already on it."""
    from auditor import unblock

    for labels in (
        (pr_labels.HUMAN_ONLY,),
        (pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH, pr_labels.HUMAN_ONLY),
        (pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_HARNESS, pr_labels.HUMAN_ONLY),
    ):
        assert pr_labels.handed_off(labels) is True
        view = {"state": "OPEN", "labels": [{"name": n} for n in labels],
                "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "FAILURE"}]}
        assert unblock.state_of(view) == "needs_human"
        assert not awaiting_evidence.selected({"url": "u", "head": "h", "labels": list(labels)}, {})
        assert not pr_labels.may_ready({"evidence"}, labels)


def test_hold_lifted_stops_the_server_from_re_adding_needs_human_or_touches() -> None:
    """Finding 3: once a person removes needs-human/touches-* and adds hold-lifted, future sweeps/registrations
    never put the hold back, while evidence labels still track normally and code never removes hold-lifted."""
    v = pr_labels.Verdict(
        want={
            pr_labels.NEEDS_HUMAN: "touches harness",
            pr_labels.TOUCHES_HARNESS: "house_rules.md",
            pr_labels.NEEDS_EVIDENCE: "missing",
            pr_labels.TEST_MISSING: "missing",
        },
        evidence_known=True,
    )
    add, remove = pr_labels.plan([pr_labels.HOLD_LIFTED], v)
    assert add == [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING]
    assert pr_labels.NEEDS_HUMAN not in add and pr_labels.TOUCHES_HARNESS not in add
    assert remove == []

    # Evidence clears cleanly once proven, while hold-lifted is never removed by code.
    proven = pr_labels.Verdict(want={pr_labels.NEEDS_HUMAN: "x", pr_labels.TOUCHES_HARNESS: "x"}, evidence_known=True)
    add2, remove2 = pr_labels.plan([pr_labels.HOLD_LIFTED, pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING], proven)
    assert add2 == [] and remove2 == [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING]

    hub = Hub()
    pr_labels.apply(hub, "o/r", 7, add=[], remove=[pr_labels.HOLD_LIFTED, pr_labels.TEST_MISSING])
    assert [c[1] for c in hub.calls if c[0] == "DELETE"] == ["/repos/o/r/issues/7/labels/test-missing"]


def test_open_prs_scopes_to_suite_repos_and_one_bad_pr_does_not_abort_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 4: GitHubHub.open_prs searches only suite repos when repos= is given, ignores outside repos
    before reading commits, and isolates a single PR's commit-read error so the rest of the sweep proceeds."""
    queries: list[str] = []
    commit_reads: list[tuple[str, int]] = []

    class FakeGitHubHub(awaiting_evidence.GitHubHub):
        def __init__(self) -> None:
            self.token = "tok"
            self.api = "https://api.github.com"

        def _graphql(self, query: str, variables: dict) -> dict:
            queries.append(variables["q"])
            return {
                "search": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        # Non-suite repo: must be ignored before _search_messages is ever called
                        {"id": "n0", "number": 99, "url": "https://github.com/acme/unrelated/pull/99",
                         "isDraft": False, "body": f"Pack: {PACK}", "headRefOid": HEAD, "baseRefName": "dev",
                         "repository": {"name": "unrelated", "nameWithOwner": "acme/unrelated"},
                         "labels": {"nodes": []},
                         "commits": {"pageInfo": {"hasPreviousPage": True}, "nodes": []}},
                        # Suite PR whose commit pagination fails: recorded as an error, does not abort
                        {"id": "n1", "number": 1, "url": f"https://github.com/acme/{REPO}/pull/1",
                         "isDraft": False, "body": f"Pack: {PACK}", "headRefOid": HEAD, "baseRefName": "dev",
                         "repository": {"name": REPO, "nameWithOwner": f"acme/{REPO}"},
                         "labels": {"nodes": []},
                         "commits": {"pageInfo": {"hasPreviousPage": True}, "nodes": []}},
                        # Healthy suite PR: still returned and labelled
                        {"id": "n2", "number": 2, "url": f"https://github.com/acme/{REPO}/pull/2",
                         "isDraft": False, "body": f"Pack: {PACK}", "headRefOid": HEAD, "baseRefName": "dev",
                         "repository": {"name": REPO, "nameWithOwner": f"acme/{REPO}"},
                         "labels": {"nodes": []},
                         "commits": {"pageInfo": {"hasPreviousPage": False},
                                     "nodes": [{"commit": {"message": f"fix\n\nPack: {PACK}"}}]}},
                    ],
                }
            }

        def _pr_commits(self, slug: str, number: int) -> list[str]:
            commit_reads.append((slug, number))
            raise RuntimeError("502 Bad Gateway")

    hub = FakeGitHubHub()
    labelled: list[int] = []
    monkeypatch.setattr(
        pr_labeller,
        "label_pr",
        lambda repo, number, out, **_kw: labelled.append(number) or {"added": [], "removed": [], "ready": False},
    )
    rep = pr_labeller.sweep(tmp_path, hub=hub, owner="acme", repos={REPO})
    assert queries and all(f"repo:acme/{REPO}" in q and "user:acme" not in q for q in queries)
    assert commit_reads == [(f"acme/{REPO}", 1)]  # never touched unrelated/99
    assert labelled == [2]
    assert rep["errors"] == 1


def test_unblock_give_up_step_adds_agent_cant_fix_with_needs_human() -> None:
    """Finding 5: unblock give-up instructions must tell agents to add agent-cant-fix alongside
    needs-human via REST so sensitive PRs also stop getting sessions."""
    from auditor import unblock

    text = "\n".join(unblock.steps("https://audit.example", {
        "repo": REPO, "number": 7, "url": f"https://github.com/acme/{REPO}/pull/7",
        "branch": "fix/x", "state": "red",
    }))
    assert pr_labels.NEEDS_HUMAN in text and pr_labels.AGENT_CANT_FIX in text
    assert pr_labels.FIX_ATTEMPTS_EXHAUSTED not in text  # one agent stopping is not every try used
    assert "gh api repos/" in text and "gh pr edit" not in text


def test_awaiting_evidence_respects_hold_lifted_on_sensitive_diff(tmp_path: Path) -> None:
    """When a person removes needs-human/touches-* and adds hold-lifted on a PR still waiting on evidence,
    awaiting_evidence must not re-add needs-human or touches-*, and still must not auto-ready the draft."""
    hub = EvidenceHub(
        [_ev_pr((pr_labels.HOLD_LIFTED, pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT))],
        diff=_diff("src/auth/session.py"),
    )
    rep = awaiting_evidence.run(tmp_path, hub=hub, post=_proven, repos={REPO}, held=pr_labeller.held_for)
    assert rep["counts"] == {"proven": 1}
    assert hub.ready == []
    assert hub.label_calls == [(7, [], [pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_TIMEOUT])]
    assert "`hold-lifted` respected" in hub.comments[-1] and "`needs-human` added" not in hub.comments[-1]


def test_awaiting_evidence_run_surfaces_open_prs_errors_while_processing_healthy_prs(tmp_path: Path) -> None:
    """Search/commit errors under tolerate_errors=True must surface in counts['error'] and outcomes rather than
    being silently discarded, while healthy PRs are still validated."""
    class FlakyGitHubHub(awaiting_evidence.GitHubHub):
        def __init__(self) -> None:
            self.token = "tok"
            self.api = "https://api.github.com"
            self.ready: list[str] = []
            self.comments: list[str] = []
            self.label_ops: list[tuple[list[str], list[str]]] = []

        def _graphql(self, query: str, variables: dict) -> dict:
            if f'label:"{awaiting_evidence.LEGACY}"' in variables["q"]:
                raise RuntimeError("503 Service Unavailable")
            return {
                "search": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        {"id": "n1", "number": 1, "url": f"https://github.com/acme/{REPO}/pull/1",
                         "isDraft": True, "body": f"Draft: evidence\n\nPack: {PACK}", "headRefOid": HEAD,
                         "baseRefName": "dev", "repository": {"name": REPO, "nameWithOwner": f"acme/{REPO}"},
                         "labels": {"nodes": [{"name": pr_labels.NEEDS_EVIDENCE}, {"name": pr_labels.TEST_TIMEOUT}]},
                         "commits": {"pageInfo": {"hasPreviousPage": True}, "nodes": []}},
                        {"id": "n2", "number": 2, "url": f"https://github.com/acme/{REPO}/pull/2",
                         "isDraft": True, "body": f"Draft: evidence\n\nPack: {PACK}", "headRefOid": HEAD,
                         "baseRefName": "dev", "repository": {"name": REPO, "nameWithOwner": f"acme/{REPO}"},
                         "labels": {"nodes": [{"name": pr_labels.NEEDS_EVIDENCE}, {"name": pr_labels.TEST_TIMEOUT}]},
                         "commits": {"pageInfo": {"hasPreviousPage": False},
                                     "nodes": [{"commit": {"message": f"fix\n\nPack: {PACK}"}}]}},
                    ],
                }
            }

        def _pr_commits(self, slug: str, number: int) -> list[str]:
            raise RuntimeError("502 Bad Gateway")

        def compare(self, slug: str, base: str, head: str) -> tuple[str, str]:
            return "b" * 40, "diff --git a/app/x.py b/app/x.py\n"

        def pr_state(self, slug: str, number: int) -> str:
            return "open"

        def pr_head(self, slug: str, number: int) -> str:
            return HEAD

        def labels(self, slug: str, number: int, *, add: list[str], remove: list[str]) -> None:
            self.label_ops.append((list(add), list(remove)))

        def mark_ready(self, node_id: str) -> None:
            self.ready.append(node_id)

        def comment(self, slug: str, number: int, body: str) -> None:
            self.comments.append(body)

    hub = FlakyGitHubHub()
    rep = awaiting_evidence.run(
        tmp_path,
        hub=hub,
        post=lambda _p: {"passed": True, "packs": [{"id": PACK, "status": "resolved", "evidence": "repro"}]},
        owner="acme",
        repos={REPO},
        held=pr_labeller.held_for,
    )
    assert rep["counts"].get("proven") == 1
    assert rep["counts"].get("error") == 2  # 1 failed LEGACY search batch + 1 unreadable commits PR
    assert hub.ready == ["n2"]


def test_a_persons_approval_to_land_is_not_answered_with_the_hold_it_lifted() -> None:
    v = pr_labels.Verdict(want={pr_labels.NEEDS_HUMAN: "x", pr_labels.TOUCHES_AUTH: "x"}, evidence_known=True)
    assert pr_labels.plan([pr_labels.APPROVED_TO_LAND], v) == ([], [])
    assert pr_labels.NEEDS_HUMAN in pr_labels.plan([], v)[0]
