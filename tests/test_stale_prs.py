"""The nightly duty on agent PRs nothing has moved for days (auditor/stale_prs.py), against a fake forge.

One test per step it takes and one per thing it must never do; the landed-pack check runs on a real git repository."""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor import awaiting_evidence, pr_labels, pr_lease, pr_scanner, stale_grants, stale_prs, standing_agents, unblock

SLUG, OWNER, REPO = "acme/demo", "acme", "demo"
NOW = datetime(2027, 1, 12, 16, tzinfo=UTC)
PACK, OTHER_PACK = "pack-demo-0123456789", "pack-demo-abcdef0123"
TOUCHED = ("needs-human", "touches-auth")
AGENT = "Agent: claude-code:claude-haiku-5.5"
GREEN = [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}]
RED = [{"name": "pytest", "status": "COMPLETED", "conclusion": "FAILURE"}]
UNREVIEWED = [*GREEN, {"context": "pre-merge review", "state": "FAILURE"}]


def _url(n: int) -> str:
    return f"https://github.com/{SLUG}/pull/{n}"


def _ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


class FakeForge:
    """Every PR the tests put up, and every write the duty made."""

    def __init__(self) -> None:
        self.prs: dict[int, dict] = {}
        self.writes: list[tuple] = []
        self.newer: list[str] | None = []
        self.broken: set[int] = set()

    def add(self, n: int, *, labels=(), packs=(), idle: float = 7, draft=False, body="", mergeable="MERGEABLE",
            checks=GREEN, behind=0, agent=True, comments=(), labelled=None, **activity) -> None:
        head = f"{n:040x}"
        trailers = "\n".join([*(f"Pack: {p}" for p in packs), *([AGENT] if agent else [])])
        if labelled is None:  # as the server does it: both in one request
            labelled = [(x, _ago(idle), "owner") for x in labels]
        self.prs[n] = {
            "row": {"url": _url(n), "number": n, "repo": REPO, "slug": SLUG, "labels": list(labels), "body": body,
                    "head": head, "base_branch": "dev", "created": _ago(idle + 1).isoformat(),
                    "messages": [f"fix: {n}\n\n{trailers}" if trailers else f"fix: {n}"]},
            "view": {"state": "OPEN", "mergeable": mergeable, "headRefName": f"fix/{n}", "headRefOid": head,
                     "isDraft": draft, "isCrossRepository": False, "body": body, "statusCheckRollup": checks,
                     "labels": [{"name": x} for x in labels],
                     "commits": [{"messageHeadline": "fix", "messageBody": trailers}]},
            "activity": {"head": head, "created": _ago(idle + 1), "committed": _ago(idle), "begun": _ago(idle + 1),
                         "commits": frozenset({head}), "all_commits": True, "comments": list(comments),
                         "all_comments": True, "reviews": [], "labelled": labelled, "reopened": None,
                         "base_tip": "d" * 40, "adds_nothing": False, **activity},
            "behind": behind, "now": None}

    def open_prs(self, owner, label, *, query="", repos=None, tolerate_errors=False):
        assert "base:dev" in query
        return [p["row"] for p in self.prs.values()]

    def view(self, url):
        return self.prs[int(url.rsplit("/", 1)[1])]["view"]

    def activity(self, slug, number):
        if number in self.broken:
            raise OSError("forge down")
        return stale_prs.Activity(**self.prs[number]["activity"])

    def behind(self, slug, head):
        return self.prs[int(head, 16)]["behind"]

    def messages_since(self, slug, sha):
        return self.newer

    def now(self, slug, number):
        p = self.prs[number]
        return p["now"] or ("open", p["activity"]["head"], set(p["row"]["labels"]))

    def update_branch(self, slug, number, head):
        self.writes.append(("update", number, head))

    def comment(self, slug, number, body):
        self.writes.append(("comment", number, body))
        self.prs[number]["activity"]["comments"].append(_comment(body))

    def close_pr(self, slug, number):
        self.writes.append(("close", number))

    def did(self, what: str) -> list[int]:
        return [w[1] for w in self.writes if w[0] == what]


def _comment(body: str, days: float = 0, *, login="owner", bot=False) -> dict:
    return {"body": body, "created_at": _ago(days).isoformat(), "author_association": "NONE" if bot else "OWNER",
            "user": {"login": login, "type": "Bot" if bot else "User"}}


class Landed:
    """A dev where the packs in *fixed* landed."""

    def __init__(self, **fixed: str) -> None:
        self.fixed = {k.replace("_", "-"): v for k, v in fixed.items()}

    def fixed_by(self, pack, *, after, own):
        return self.fixed.get(pack, "")


@pytest.fixture
def forge() -> FakeForge:
    return FakeForge()


@pytest.fixture
def out(tmp_path: Path, monkeypatch, set_limits) -> Path:
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: SLUG if repo == REPO else "")
    set_limits({"nightly.stale_prs": 10, "nightly.stale_pr_days": 5})
    (tmp_path / "pack_loop").mkdir()
    return tmp_path


def _follow(out: Path, *numbers: int) -> None:
    """The pack loop opened these, on Haiku."""
    (out / "pack_loop" / "prs.json").write_text(json.dumps({_url(n): {
        "pack_id": f"p-{n}", "repo": REPO, "checkout": "/x/demo", "branch": f"fix/{n}", "model": "claude-haiku-5-5",
        "fixes": 0, "state": "", "needs_human": False} for n in numbers}))


def _night(out: Path, forge: FakeForge, *, landed: Landed | None = None, **kw) -> dict[int, dict]:
    kw = {"now": NOW, **kw}
    rep = stale_prs.run(out, hub=forge, owner=OWNER, repos={REPO}, log_of=lambda _r, _s: landed or Landed(), **kw)
    return {o["number"]: o for o in rep["outcomes"]}


# ── which ────────────────────────────────────────────────────────────────────

def test_a_persons_pr_and_a_pr_something_moved_are_left_out(out: Path, forge: FakeForge) -> None:
    forge.add(1, agent=False, behind=3)
    forge.add(2, idle=4.9, behind=3)
    forge.add(3, behind=3, comments=[_comment("Please keep this one waiting.", 1)])
    forge.add(4, behind=3, comments=[_comment(f"<!-- pre-merge-review head={'a' * 40} level=high -->\nok", 1)])
    forge.add(5, behind=3, comments=[_comment(f"<!-- pre-merge-review head={'a' * 40} level=high -->\nok", 1,
                                             login="box[bot]", bot=True)])
    assert _night(out, forge) == {} and forge.writes == []


@pytest.mark.parametrize("said", [
    "needs-human: validate_patch ran and a test failed, so the nightly sweeper",
    "**needs-human** (pack loop CI pass, `fix-attempts-exhausted`): still red",
    "sweeper-unblock-failed: validate_patch passed but", "**blocked-by-dev**: pytest fails on dev too",
    "validate_patch passed on this PR's diff (head `abc`), so it is no longer waiting",
    "This PR left the landing queue: its CI failed.", "<!-- stale-pr: partial x -->\nSome packs landed."])
def test_what_the_server_posts_is_no_progress(out: Path, forge: FakeForge, said: str) -> None:
    forge.add(1, behind=3, comments=[_comment(said, 1), _comment("summary", 1, login="rabbit[bot]", bot=True)])
    assert _night(out, forge)[1]["result"] == "updated"


def test_the_servers_own_comments_are_the_ones_the_code_posts() -> None:
    """The wording lives in the modules that post it: a change there must not turn a comment into progress."""
    from auditor import pr_labeller

    assert stale_prs.SERVER_SAID.match(pr_labeller.READY_COMMENT)
    root = Path(stale_prs.__file__).parent
    for name, begins in (("awaiting_evidence.py", 'f"{SWEEP_FAILED}: {why}'), ("awaiting_evidence.py", 'f"{NEEDS_HUMAN}: {why}'),
                         ("awaiting_evidence.py", "validate_patch passed on this PR's diff"), ("pack_loop.py", 'f"**needs-human** (pack loop'), ("landing_queue.py", "This PR left the landing queue"),
                         ("dev_blocked.py", 'f"**{pr_labels.BLOCKED_BY_DEV}**: '),
                         ("pre_escalation.py", "**Pre-escalation tier-up**"),
                         ("pre_escalation.py", "**Senior pre-escalation diagnosis**")):
        assert begins in (root / name).read_text(encoding="utf-8"), f"{name} words its comment differently now"


# ── 1. already done ──────────────────────────────────────────────────────────

BOTH = {"pack_demo_0123456789": "c" * 40, "pack_demo_abcdef0123": "e" * 40}


def _packs_are(monkeypatch, status: str) -> None:
    monkeypatch.setattr(pr_labels.PackEvidence, "load",
                        lambda _o, p: pr_labels.PackEvidence(p, status=status, found=bool(status)))


def test_a_pr_that_would_change_nothing_is_closed(out: Path, forge: FakeForge) -> None:
    _follow(out, 1)
    forge.add(1, adds_nothing=True, labels=TOUCHED)
    assert _night(out, forge)[1]["result"] == "closed"
    [(_, _, body), close] = forge.writes  # the reason first, then the close; no label, no pack status
    assert close == ("close", 1) and "d" * 12 in body and len(body.splitlines()) == 2  # the key, then one line


@pytest.mark.parametrize("packs, more", [([PACK], ""), ([PACK, OTHER_PACK], ""), ([PACK], "feat: other work dev lacks")])
def test_a_pr_whose_packs_all_landed_is_told_once_and_stays_open(out: Path, forge: FakeForge, monkeypatch, packs, more) -> None:
    """Its packs' commits say nothing of what else it holds: a commit for no pack, or a better test."""
    _packs_are(monkeypatch, "resolved")
    _follow(out, 1)
    forge.add(1, packs=packs, mergeable="CONFLICTING")
    forge.prs[1]["row"]["messages"] += [more] if more else []
    assert _night(out, forge, landed=Landed(**BOTH))[1]["result"] == "landed"
    [(what, _, body)] = forge.writes
    assert what == "comment" and "c" * 12 in body and ("e" * 12 in body) == (len(packs) == 2)
    got = _night(out, forge, landed=Landed(**BOTH), now=NOW + timedelta(days=1))[1]
    assert len(forge.writes) == 1 and not stale_grants.active(out, NOW)  # and no session is paid to redo it
    assert got["result"] == "waits" and "name all its packs" in got["needs"]


@pytest.mark.parametrize("why, shows", [
    ("approved", {"reviews": [{"at": _ago(7).isoformat(), "user": {"login": "o", "type": "User"}, "state": "APPROVED",
                               "head": "f" * 40}]}),
    ("a person put", {"labels": ["needs-human"]}), ("agent-cant-fix", {"labels": [*TOUCHED, "agent-cant-fix"]}),
    ("reopened", {"reopened": _ago(6)}), ("a person may have opened it", {})])
def test_a_pr_a_person_wants_is_told_once_and_never_closed(out: Path, forge: FakeForge, why: str, shows: dict) -> None:
    if shows:
        _follow(out, 1)
    forge.add(1, adds_nothing=True, **shows)
    assert _night(out, forge)[1]["result"] == "landed"
    assert why in forge.writes[0][2]
    got = _night(out, forge, now=NOW + timedelta(days=30))[1]
    assert got["result"] == "kept" and got["needs"] and forge.did("comment") == [1] and not forge.did("close")


def test_a_pr_only_partly_landed_is_told_which_once_and_stays_open(out: Path, forge: FakeForge, monkeypatch) -> None:
    _packs_are(monkeypatch, "resolved")
    forge.add(1, packs=[PACK, OTHER_PACK])
    landed = Landed(pack_demo_0123456789="c" * 40)
    assert _night(out, forge, landed=landed)[1]["result"] == "partial"
    [(what, n, body)] = forge.writes
    assert (what, n) == ("comment", 1) and "c" * 12 in body and f"Not there yet: `{OTHER_PACK}`" in body
    (out / stale_prs.REPORT_NAME).unlink()  # the record lost: the PR's own comment says it was told
    assert _night(out, forge, landed=landed, now=NOW + timedelta(days=1))[1]["result"] != "partial"
    assert forge.did("comment") == [1] and not forge.did("close")


@pytest.mark.parametrize("case", ["prose_only", "commits_cut_off", "unknown_merge", "open", "claimed", "in_progress",
                                  "unverified", "wontfix", ""])
def test_a_pr_is_not_told_its_packs_landed_on_anything_less_certain(out: Path, forge: FakeForge, monkeypatch,
                                                                     case: str) -> None:
    """The rest are a pack's status: a class pack in progress has commits of many PRs, "" is one that can't be read."""
    other = case in ("prose_only", "commits_cut_off", "unknown_merge")
    _packs_are(monkeypatch, "resolved" if other else case)
    forge.add(1, packs=[] if case == "prose_only" else [PACK], body=f"Not in this PR: {PACK}",
              **({"mergeable": "UNKNOWN"} if case == "unknown_merge" else {}),
              **({"all_commits": False} if case == "commits_cut_off" else {}))
    _night(out, forge, landed=Landed(**BOTH))
    assert forge.writes == []


def _git(repo: Path, *args: str, at: datetime | None = None) -> str:
    when = (at or NOW).isoformat()
    env = {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@x",
           "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@x", "PATH": "/usr/bin:/bin:/usr/local/bin",
           "GIT_CONFIG_GLOBAL": "/dev/null"}
    return subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def mirror(tmp_path: Path) -> tuple[Path, str]:
    """A dev that took a pack's fix through PR #9, written 9 days ago and merged 3 days ago."""
    repo = tmp_path / "mirror"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "start", at=_ago(20))
    _git(repo, "checkout", "-q", "-b", "fix")
    _git(repo, "commit", "-q", "--allow-empty", "-m", f"fix: it\n\nPack: {PACK}", at=_ago(9))
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "commit", "-q", "--allow-empty", "-m", f"docs: {OTHER_PACK} is not fixed here", at=_ago(8))
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request #9 from acme/fix", "fix", at=_ago(3))
    _point(repo)
    return repo, sha


def _point(repo: Path) -> None:
    _git(repo, "update-ref", "refs/remotes/origin/dev", "dev")


def test_a_pack_landed_only_by_another_commits_trailer_since_the_pr_was_begun(mirror) -> None:
    repo, sha = mirror
    log = stale_prs.DevLog(repo, lambda _tip: [])
    assert log.fixed_by(PACK, after=_ago(7), own=frozenset()) == sha  # written before the PR, merged after it began
    assert log.fixed_by(PACK, after=_ago(2), own=frozenset()) == ""  # the PR was begun on a dev that had it
    assert log.fixed_by(PACK, after=_ago(7), own=frozenset({sha})) == ""  # the PR's own commit
    assert log.fixed_by(OTHER_PACK, after=_ago(30), own=frozenset()) == ""  # named in prose, no trailer


def test_a_pack_line_above_the_last_paragraph_still_names_its_pack(mirror) -> None:
    """A blank line before ``Co-Authored-By`` leaves ``Pack:`` out of git's trailers (#3142, which fixed #3145's pack)."""
    repo, _sha = mirror
    said = f"fix: two\n\nPack: {OTHER_PACK}\n\n{AGENT}"
    _git(repo, "commit", "-q", "--allow-empty", "-m", said, at=_ago(2))
    _point(repo)
    sha = _git(repo, "rev-parse", "dev")
    assert stale_prs.DevLog(repo, lambda _tip: []).fixed_by(OTHER_PACK, after=_ago(7), own=frozenset()) == sha
    # the PR's own commits are read the same way, or a pack it still has to land would be missed
    assert stale_prs.named_packs({"messages": [f"fix: it\n\nPack: {PACK}", said], "body": ""}) == [PACK, OTHER_PACK]


def test_a_pack_another_table_mentions_is_not_the_prs_own() -> None:
    body = f"| Left out | Why |\n|---|---|\n| the parser | `{OTHER_PACK}` has it |"
    assert stale_prs.named_packs({"messages": ["fix: it"], "body": body}) == []
    assert stale_prs.named_packs({"messages": ["fix: it"], "body": f"{body}\n\n| `{PACK}` `a title` | | `repro` | resolved |"}) == [PACK]


@pytest.mark.parametrize("names", ["commit", "merge", "pr", "pack"])
def test_a_reverted_fix_is_not_landed(mirror, names: str) -> None:
    repo, sha = mirror
    what = {"commit": sha, "merge": _git(repo, "rev-parse", "dev"), "pr": "acme/demo#9", "pack": PACK}[names]
    said = f'Revert "fix: it"\n\nThis reverts {what}.'
    assert stale_prs.DevLog(repo, lambda _tip: [said]).fixed_by(PACK, after=_ago(7), own=frozenset()) == ""  # not fetched yet
    assert stale_prs.DevLog(repo, lambda _tip: None).fixed_by(PACK, after=_ago(7), own=frozenset()) == ""  # can't tell
    _git(repo, "commit", "-q", "--allow-empty", "-m", said, at=_ago(1))
    _point(repo)
    assert stale_prs.DevLog(repo, lambda _tip: []).fixed_by(PACK, after=_ago(7), own=frozenset()) == ""


@pytest.mark.parametrize("said", [
    'Revert "fix(mixed): 2 packs [abcdef0123+1]"', "Merge pull request #20 from acme/revert-19-two", "Revert #19",
    'Revert "fix(mixed): 2 packs as the PR was titled by a pe…"', "chore: update the docs"])
def test_githubs_own_revert_names_only_the_title_or_the_branch(mirror, said: str) -> None:
    repo, _sha = mirror
    _git(repo, "checkout", "-q", "-b", "two")
    _git(repo, "commit", "-q", "--allow-empty", "-m", f"fix(mixed): 2 packs [abcdef0123+1]\n\nPack: {OTHER_PACK}", at=_ago(3))
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "merge", "-q", "--no-ff", "-m",
         "Merge pull request #19 from acme/two\n\nfix(mixed): 2 packs as the PR was titled by a person", "two", at=_ago(2.9))
    _git(repo, "commit", "-q", "--allow-empty", "-m", said, at=_ago(1))
    _point(repo)
    found = stale_prs.DevLog(repo, lambda _tip: []).fixed_by(OTHER_PACK, after=_ago(7), own=frozenset())
    assert bool(found) == said.startswith("chore")


# ── 2. two PRs for one pack ──────────────────────────────────────────────────

def test_two_prs_for_one_pack_are_each_told_once_and_neither_is_picked(out: Path, forge: FakeForge) -> None:
    forge.add(1, packs=[PACK], behind=3)
    forge.add(2, packs=[PACK], idle=1)  # fresh, and told all the same
    forge.add(3, packs=[PACK, OTHER_PACK])  # fixes another one too: no duplicate
    got = _night(out, forge)
    assert got[1]["result"] == "duplicate" and sorted(forge.did("comment")) == [1, 2] and not forge.did("close")
    assert "#2" in next(w[2] for w in forge.writes if w[1] == 1) and "#1" in next(w[2] for w in forge.writes if w[1] == 2)
    rep = json.loads((out / stale_prs.REPORT_NAME).read_text())
    assert _url(1) in [r["url"] for r in rep["needs_a_person"]]
    _night(out, forge, now=NOW + timedelta(days=1))
    assert sorted(forge.did("comment")) == [1, 2] and not forge.did("update")


def test_a_pr_just_closed_is_nobodys_duplicate(out: Path, forge: FakeForge) -> None:
    _follow(out, 1, 2)
    forge.add(1, packs=[PACK], idle=9, adds_nothing=True)
    forge.add(2, packs=[PACK], behind=3)
    got = _night(out, forge, dry_run=True)
    assert (got[1]["result"], got[2]["result"]) == ("closed", "updated")
    _night(out, forge)
    assert forge.did("comment") == forge.did("close") == [1]


def test_a_duplicate_in_somebodys_hands_is_not_written_on(out: Path, forge: FakeForge) -> None:
    forge.add(1, packs=[PACK])
    forge.add(2, packs=[PACK], labels=["human-only"])
    _night(out, forge)
    assert forge.did("comment") == [1]


# ── 3. behind, and it merges ─────────────────────────────────────────────────

def test_dev_is_merged_into_a_pr_that_is_behind_pinned_to_its_head(out: Path, forge: FakeForge) -> None:
    _follow(out, 1)
    forge.add(1, behind=12, labels=TOUCHED, draft=True, checks=UNREVIEWED)
    got = _night(out, forge)
    assert got[1]["result"] == "updated" and forge.writes == [("update", 1, f"{1:040x}")]
    assert stale_grants.active(out, NOW) == {_url(1): True}  # the review comes after: the crew may take it from here
    assert pr_lease.leases(out, now=NOW) == {}  # its own short lease is given back


@pytest.mark.parametrize("mark", [
    _comment(f"<!-- pre-merge-review head={1:040x} level=high -->\nfine", 7),
    _comment(f"<!-- pre-merge-review head={1:040x} level=high -->\nfine", 7, login="box[bot]", bot=True)])
def test_a_reviewed_head_is_never_moved(out: Path, forge: FakeForge, mark: dict) -> None:
    forge.add(1, behind=12, labels=TOUCHED, comments=[mark])
    got = _night(out, forge)
    assert got[1]["result"] == "waits" and "reviewed" in got[1]["needs"] and forge.writes == []


def test_a_head_whose_comments_cant_all_be_read_counts_as_reviewed(out: Path, forge: FakeForge) -> None:
    forge.add(1, behind=12, all_comments=False)
    _night(out, forge)
    assert forge.writes == []


def test_a_pr_that_moved_since_it_was_read_is_left(out: Path, forge: FakeForge) -> None:
    forge.add(1, behind=12)
    forge.prs[1]["now"] = ("open", "f" * 40, set())
    forge.add(2, behind=12)
    forge.prs[2]["now"] = ("open", f"{2:040x}", {"approved-to-land"})
    got = _night(out, forge)
    assert {got[1]["result"], got[2]["result"]} == {"kept"} and forge.writes == []


# ── 4. blocked: the crew may take it ─────────────────────────────────────────

@pytest.mark.parametrize("shows, state", [({"mergeable": "CONFLICTING"}, "conflict"), ({"checks": RED}, "red"),
                                          ({"checks": UNREVIEWED}, "review")])
def test_a_stale_draft_held_for_what_it_touches_becomes_the_crews(out: Path, forge: FakeForge, shows, state) -> None:
    _follow(out, 1)
    forge.add(1, labels=TOUCHED, draft=True, body="Draft: sensitive. A person merges it.", **shows)
    assert unblock.selection(out, view=forge.view, now=NOW, max_age_s=0) == []  # what made it rot
    assert _night(out, forge)[1]["result"] == "listed" and forge.writes == []
    [item] = unblock.selection(out, view=forge.view, now=NOW, max_age_s=0)
    assert (item["state"], item["stale"]) == (state, True)
    assert unblock.selection(out, view=forge.view, now=NOW + timedelta(days=5, hours=1), max_age_s=0) == []  # it runs out


@pytest.mark.parametrize("labels, labelled", [
    (("needs-human", "touches-auth", "agent-cant-fix"), None),
    (("needs-human", "touches-auth", "fix-attempts-exhausted"), None),
    (("needs-human",), None),
    (TOUCHED, [("touches-auth", _ago(9), "owner"), ("needs-human", _ago(8), "owner")]),  # on its own, a day later
    (TOUCHED, [(x, _ago(9), "owner") for x in TOUCHED] + [("needs-human", _ago(8), "owner")]),  # put on again
    (TOUCHED, [("touches-auth", _ago(9), "owner"), ("needs-human", _ago(9), "somebody")]),
    (TOUCHED, []),  # nothing shows who put it on
])
def test_a_pr_a_person_or_a_handoff_holds_gets_no_session(out: Path, forge: FakeForge, labels, labelled) -> None:
    _follow(out, 1)
    forge.add(1, labels=labels, labelled=labelled, draft=True, mergeable="CONFLICTING")
    got = _night(out, forge)
    assert got[1]["result"] == "waits" and "conflicts" in got[1]["needs"]
    assert stale_grants.active(out, NOW) == {}


def test_a_draft_that_waits_on_something_else_gets_no_session(out: Path, forge: FakeForge) -> None:
    _follow(out, 1, 2, 3)
    forge.add(1, labels=TOUCHED, draft=True, body="Draft: blocked, sensitive", mergeable="CONFLICTING")
    forge.add(2, labels=TOUCHED, draft=True, body="Draft: sensitive, waits for #7", mergeable="CONFLICTING")
    forge.add(3, draft=True, body="Work in progress", mergeable="CONFLICTING")
    assert {o["result"] for o in _night(out, forge).values()} == {"waits"}
    assert stale_grants.active(out, NOW) == {}


@pytest.mark.parametrize("line, labels, kept", [
    ("Draft: evidence. The run timed out; the dev-blocked tests pass (#12).", (), False),
    ("**Draft:** sensitive (waits for a person, see #12)", (), False),
    ("Draft: merge policy (a protected path).", ("touches-harness",), False), ("", ("touches-harness",), False),
    ("Draft: merge policy", (), True), ("Draft: blocked, sensitive", ("touches-auth",), True),
    *((f"Draft: {x}", ("touches-auth",), True) for x in (
        "sensitive; blocked", "sensitive - blocked by #12", "sensitive (waits for #12)", "sensitive. Blocked on a release.",
        "sensitive, waits for https://github.com/acme/a-long-repository-name/pull/12", "sensitive. Stacked on PR 12.",
        "sensitive; the owner's decision", "sensitive. It waits for a decision on the limits.")),
    *((f"Draft: {x}", ("touches-auth",), False) for x in (
        "sensitive. The server labels it; it waits for a person to review the change to when GC reopens a decision.",
        "sensitive (touches `a/b.md` \u2014 waits for pre-merge review and human merge)",
        "sensitive. This is how agents authenticate, so a person reviews and merges it."))])
def test_only_the_reasons_of_a_draft_line_are_read(line: str, labels: tuple[str, ...], kept: bool) -> None:
    assert bool(stale_grants.draft_blocks(f"Summary\n{line}\n", set(labels))) == kept


def test_a_pr_no_bot_can_see_is_said_to_need_a_person(out: Path, forge: FakeForge) -> None:
    forge.add(1, mergeable="CONFLICTING")  # its commits name an agent; nobody registered it
    assert "registered" in _night(out, forge)[1]["needs"]


def test_a_hold_put_on_after_the_listing_ends_it(out: Path, forge: FakeForge) -> None:
    _follow(out, 1)
    forge.add(1, labels=TOUCHED, draft=True, mergeable="CONFLICTING")
    _night(out, forge)
    for label in ("human-only", "agent-cant-fix", "approved-to-land"):
        forge.prs[1]["view"]["labels"] = [{"name": x} for x in (*TOUCHED, label)]
        assert unblock.selection(out, view=forge.view, now=NOW, max_age_s=0) == [], label


def test_a_needs_human_put_on_after_the_listing_ends_it(out: Path, forge: FakeForge) -> None:
    _follow(out, 1)
    forge.add(1, labels=["touches-auth"], draft=True, mergeable="CONFLICTING", body="Draft: sensitive")
    assert _night(out, forge)[1]["result"] == "listed"
    assert len(unblock.selection(out, view=forge.view, now=NOW, max_age_s=0)) == 1
    forge.prs[1]["view"]["labels"].append({"name": "needs-human"})  # beside touches-*, as the server's would be
    assert unblock.selection(out, view=forge.view, now=NOW, max_age_s=0) == []


def test_a_listed_draft_with_nothing_to_fix_is_never_the_merge_bots(out: Path, forge: FakeForge) -> None:
    _follow(out, 1)
    forge.add(1, labels=TOUCHED, draft=True, mergeable="CONFLICTING")
    _night(out, forge)
    forge.prs[1]["view"]["mergeable"] = "MERGEABLE"
    assert unblock.selection(out, view=forge.view, now=NOW, max_age_s=0, states=("green",)) == []


CONFLICT_BOT = pr_scanner.Bot("conflict_resolution_bot", "conflict")


def _scan(out: Path, forge: FakeForge, spent: float) -> pr_scanner.Pass:
    return pr_scanner.scan(out, CONFLICT_BOT, binary="claude", day_usd=10, per_session_usd=3, view=forge.view,
                           spent=lambda _now: spent, month=lambda: 100.0, preflight=lambda _b: "ok", now=NOW,
                           dry_run=True)


def test_fresh_blocked_prs_go_first_and_keep_half_the_day(out: Path, forge: FakeForge, monkeypatch) -> None:
    monkeypatch.setattr(standing_agents, "state", lambda *_a, **_k: SimpleNamespace(status="active", why="", spent_usd=0.0))
    _follow(out, 1, 2)
    forge.add(1, mergeable="CONFLICTING")
    _night(out, forge)
    forge.add(2, mergeable="CONFLICTING", idle=0.1)
    assert _scan(out, forge, 0.0).todo == [_url(2), _url(1)]  # 1 is older, and last
    rep = _scan(out, forge, 5.0)  # half of the day's 10 is gone: what is left waits for the fresh ones
    assert rep.todo == [_url(2)] and rep.later == {_url(1): pr_scanner.STALE_WAITS} and not rep.stopped


# ── 5. still stuck ───────────────────────────────────────────────────────────

def test_a_pr_nothing_moved_for_as_long_again_is_told_once_what_it_needs(out: Path, forge: FakeForge) -> None:
    _follow(out, 1)
    forge.add(1, labels=TOUCHED, draft=True, mergeable="CONFLICTING")
    assert _night(out, forge)[1]["result"] == "listed"
    assert _night(out, forge, now=NOW + timedelta(days=4))[1]["result"] == "kept"
    got = _night(out, forge, now=NOW + timedelta(days=5))
    assert got[1]["result"] == "stuck" and "conflicts" in got[1]["needs"]
    again = _night(out, forge, now=NOW + timedelta(days=30))
    assert again[1]["result"] == "kept" and again[1]["needs"]  # still in the report
    assert forge.did("comment") == [1] and not forge.did("close")  # never closed for its age


def test_a_merge_of_dev_is_not_taken_for_progress_but_a_sessions_push_is(out: Path, forge: FakeForge) -> None:
    _follow(out, 1, 2)
    for n in (1, 2):
        forge.add(n, behind=4, labels=TOUCHED, draft=True)
    _night(out, forge)
    forge.prs[1]["activity"]["committed"] = NOW + timedelta(seconds=20)  # the merge itself
    forge.prs[2]["activity"]["committed"] = NOW + timedelta(hours=8)  # somebody worked it that day
    got = _night(out, forge, now=NOW + timedelta(days=6))
    assert got[1]["result"] == "stuck" and got[2]["result"] == "updated"


def test_a_push_soon_after_a_listing_is_progress(out: Path, forge: FakeForge) -> None:
    _follow(out, 1)
    forge.add(1, mergeable="CONFLICTING")
    assert _night(out, forge)[1]["result"] == "listed"
    forge.prs[1]["activity"]["committed"] = NOW + timedelta(minutes=40)
    assert _night(out, forge, now=NOW + timedelta(days=6))[1]["result"] == "listed"


# ── never ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("label", ["approved-to-land", "human-only", "conflict-in-progress", "ci-fix-in-progress",
                                   "review-in-progress", "validation-in-progress"])
def test_a_pr_in_somebodys_hands_is_never_touched(out: Path, forge: FakeForge, label: str) -> None:
    forge.add(1, labels=[label], behind=3, packs=[PACK], adds_nothing=True)
    assert _night(out, forge)[1]["result"] == "protected" and forge.writes == []


def test_a_leased_or_queued_pr_is_never_touched(out: Path, forge: FakeForge) -> None:
    for n in (1, 2):
        forge.add(n, behind=3)
    pr_lease.claim(out, _url(1), "claude-code:claude-haiku-5.5", now=NOW)
    (out / "landing_by_rank.json").write_text(json.dumps({REPO: {"queued": {"2": {"head": "x"}}, "left": {}}}))
    assert {o["result"] for o in _night(out, forge).values()} == {"protected"} and forge.writes == []


def test_unreadable_leases_stop_the_whole_pass(out: Path, forge: FakeForge) -> None:
    forge.add(1, behind=3)
    (out / "pack_loop" / pr_lease.LEASE_NAME).write_text("{not json")
    rep = stale_prs.run(out, hub=forge, owner=OWNER, repos={REPO}, now=NOW)
    assert "leases" in rep["skipped"] and forge.writes == []


def test_one_prs_failure_leaves_the_rest_to_their_turn(out: Path, forge: FakeForge) -> None:
    forge.add(1, behind=3)
    forge.add(2, behind=3)
    forge.broken = {1}
    got = _night(out, forge, limit=1)  # and it takes nobody's place
    assert got[1]["result"] == "error" and got[2]["result"] == "updated"


def test_a_close_that_fails_is_tried_again_without_a_second_comment(out: Path, forge: FakeForge, monkeypatch) -> None:
    _follow(out, 1)
    forge.add(1, adds_nothing=True)
    monkeypatch.setattr(forge, "close_pr", lambda *_a: (_ for _ in ()).throw(OSError("502")))
    assert _night(out, forge)[1]["result"] == "error"
    monkeypatch.undo()
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: SLUG)
    assert _night(out, forge)[1]["result"] == "closed"
    assert forge.did("comment") == [1] and forge.did("close") == [1]


def test_the_nights_cap_takes_the_oldest_first(out: Path, forge: FakeForge) -> None:
    for n, idle in ((1, 6), (2, 20), (3, 9)):
        forge.add(n, behind=3, idle=idle)
    forge.add(4, idle=30)  # green and up to date: it only waits for a person, and takes no one's place
    got = _night(out, forge, limit=2)
    assert forge.did("update") == [2, 3] and (got[1]["result"], got[1]["would"]) == ("over_cap", "updated")


def test_a_parked_pr_is_left_to_the_dependency_sweeper(out: Path, forge: FakeForge) -> None:
    forge.add(1, labels=["blocked-by-dev"], behind=3, checks=RED)
    assert _night(out, forge)[1]["result"] == "parked" and forge.writes == []


def test_a_dry_run_says_it_and_writes_nothing(out: Path, forge: FakeForge) -> None:
    _follow(out, 1, 2)
    forge.add(1, behind=3)
    forge.add(2, mergeable="CONFLICTING")
    before = sorted(p.name for p in out.rglob("*"))
    got = _night(out, forge, dry_run=True)
    assert (got[1]["result"], got[2]["result"]) == ("updated", "listed") and forge.writes == []
    assert [n for n in sorted(p.name for p in out.rglob("*")) if n not in before] == []


def test_a_profile_is_refused(out: Path, forge: FakeForge, monkeypatch) -> None:
    from auditor import profile

    def refuse(what: str) -> None:
        raise profile.ProfileRefused(what)

    monkeypatch.setattr(profile, "refuse", refuse)
    with pytest.raises(profile.ProfileRefused):
        _night(out, forge)


# ── the sweeper's call, and GitHub's answer ──────────────────────────────────

@pytest.mark.parametrize("stale, said, failed", [
    ({"stale": 3, "updated": 2}, "stale PRs: stale 3, updated 2", ""),
    ({"error": "OSError: /a/path"}, "stale PRs: error", "stale PRs error")])
def test_the_sweeper_runs_it_first_and_records_it(tmp_path: Path, monkeypatch, stale, said, failed) -> None:
    order, recorded = [], {}
    monkeypatch.setattr(awaiting_evidence, "run", lambda *a, **k: order.append("evidence") or {"counts": {}, "outcomes": []})
    monkeypatch.setattr(standing_agents, "record_quietly", lambda *a, **k: recorded.update(k))
    got = awaiting_evidence.run_quietly(tmp_path, stale=lambda _out: order.append("stale") or stale)
    assert order == ["stale", "evidence"] and got["stale_prs"] == stale
    assert said in recorded["note"] and recorded["failed"] == failed and "/a/path" not in str(recorded)


def test_one_bad_pr_does_not_fail_the_sweepers_run(tmp_path: Path, monkeypatch) -> None:
    recorded: dict = {}
    monkeypatch.setattr(stale_prs, "run", lambda *a, **k: {"stale": 9, "counts": {"updated": 5, "error": 1}})
    monkeypatch.setattr(awaiting_evidence, "run", lambda *a, **k: {"counts": {}, "outcomes": []})
    monkeypatch.setattr(standing_agents, "record_quietly", lambda *a, **k: recorded.update(k))
    awaiting_evidence.run_quietly(tmp_path, stale=stale_prs.run_quietly)
    assert recorded["failed"] == "" and "updated 5, failed_prs 1" in recorded["note"]


def test_it_is_off_at_zero(tmp_path: Path, monkeypatch, set_limits) -> None:
    set_limits({"nightly.stale_prs": 0})
    monkeypatch.setattr(stale_prs, "run", lambda *a, **k: pytest.fail("it is off"))
    assert "off" in stale_prs.run_quietly(tmp_path)


def _answer(**kw) -> dict:
    head, tip = "a" * 40, "b" * 40
    return {"createdAt": "2027-01-01T00:00:00Z", "headRefOid": head, "baseRef": {"target": {"oid": tip}},
            "potentialMergeCommit": {"tree": {"oid": "t"}, "parents": {"nodes": [{"oid": tip, "tree": {"oid": "t"}},
                                                                                 {"oid": head, "tree": {"oid": "u"}}]}},
            "first": {"totalCount": 1, "nodes": [{"commit": {"oid": head, "authoredDate": "2026-12-31T00:00:00Z"}}]},
            "last": {"nodes": [{"commit": {"oid": head, "committedDate": "2027-01-02T00:00:00Z"}}]},
            "comments": {"totalCount": 1, "nodes": [{"createdAt": "2027-01-03T00:00:00Z", "body": "x",
                                                    "authorAssociation": "NONE",
                                                    "author": {"login": "box", "__typename": "Bot"}}]}, **kw}


def test_githubs_answer_is_read_and_an_old_test_merge_proves_nothing() -> None:
    a = stale_prs.read_activity(_answer())
    assert a.adds_nothing and a.all_commits and a.comments[0]["user"] == {"login": "box[bot]", "type": "Bot"}
    assert stale_prs.last_progress(a) == datetime(2027, 1, 2, tzinfo=UTC)
    assert not stale_prs.read_activity(_answer(baseRef={"target": {"oid": "c" * 40}})).adds_nothing  # dev moved on
    assert not stale_prs.read_activity(_answer(potentialMergeCommit=None)).adds_nothing
    with pytest.raises(LookupError):
        stale_prs.read_activity({})


def test_the_real_hub_pins_the_update_to_the_head_it_read(monkeypatch) -> None:
    calls = []
    hub = stale_prs.StaleHub(token="t")
    monkeypatch.setattr(hub, "_call", lambda *a, **k: calls.append(a) or {})
    hub.update_branch(SLUG, 7, "a" * 40)
    assert calls == [("PUT", f"/repos/{SLUG}/pulls/7/update-branch", {"expected_head_sha": "a" * 40})]
