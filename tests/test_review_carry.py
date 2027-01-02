"""auditor/review_carry.py: an earlier commit's review counts for a PR's head only when git shows that nothing but ``dev``
came in and the PR's own change is the same. Each way around that is built as a real repository here (no network)."""
from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

import pytest

from auditor import check_runs, pack_loop, pre_merge_review, review_carry, unblock

ROOT = Path(__file__).resolve().parents[1]
LINES = [f"line {i}" for i in range(40)]
REVIEWED_AT, LATER = "2027-01-01T10:00:00Z", "2027-01-01T11:00:00Z"


class Forge:
    """A repository on disk with a ``dev`` and a PR branch ``pr`` whose one commit was reviewed (``self.reviewed``)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self.git("init", "-q", "-b", "dev")
        self.git("config", "uploadpack.allowFilter", "true")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        self.write("app.py", LINES)
        self.write("other.py", LINES)
        (path / "logo.bin").write_bytes(b"\0\1\2" * 50)
        self.commit("start")
        self.git("checkout", "-q", "-b", "pr")
        self.edit("app.py", 20, "reviewed")
        (path / "logo.bin").write_bytes(b"\0\1\3" * 50)
        (path / "new.py").write_text("one\r\ntwo")
        self.reviewed = self.commit("the PR's change")

    def git(self, *args: str, ok: tuple[int, ...] = (0,)) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        got = subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=self.path, text=True,
                             capture_output=True, timeout=60, env={**env, "GIT_CONFIG_GLOBAL": os.devnull})
        assert got.returncode in ok, got.stderr + got.stdout
        return got.stdout.strip()

    def write(self, name: str, lines: list[str]) -> None:
        (self.path / name).write_text("\n".join(lines) + "\n")

    def edit(self, name: str, at: int, text: str) -> None:
        lines = (self.path / name).read_text().splitlines()
        lines[at] = text
        self.write(name, lines)

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def on_dev(self, change: Callable[[], object], back: str = "pr") -> str:
        """*change* committed on ``dev``."""
        self.git("checkout", "-q", "dev")
        change()
        sha = self.commit("dev moves")
        self.git("checkout", "-q", back)
        return sha

    def merge(self, ref: str = "dev", *, ok: tuple[int, ...] = (0,), commit: bool = True) -> str:
        self.git("merge", "-q", "--no-ff", *([] if commit else ["--no-commit"]), "-m", "Merge dev", ref, ok=ok)
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def forge(tmp_path: Path) -> Forge:
    return Forge(tmp_path / "forge")


def _carried(forge: Forge, head: str, *reviewed: str) -> review_carry.Carry:
    with review_carry.fetched(f"file://{forge.path}", "dev", head) as repo:
        return review_carry.carried(repo, head, reviewed or (forge.reviewed,))


def _dev_elsewhere(f: Forge) -> None:
    """dev moves as it usually does: another file, and another part of the PR's own file, which shifts its lines."""
    f.on_dev(lambda: (f.edit("other.py", 3, "dev"), f.edit("app.py", 2, "dev\nand more")))


def clean(f: Forge) -> None:
    _dev_elsewhere(f)
    f.merge()
    f.on_dev(lambda: f.edit("other.py", 30, "dev again"))
    f.merge()


def evil_merge_in_a_reviewed_file(f: Forge) -> None:
    _dev_elsewhere(f)
    f.merge(commit=False)
    f.edit("app.py", 30, "slipped in")
    f.commit("Merge dev")


def evil_merge_in_another_file(f: Forge) -> None:
    _dev_elsewhere(f)
    f.merge(commit=False)
    f.edit("other.py", 30, "slipped in")
    f.commit("Merge dev")


def evil_merge_that_drops_devs_change(f: Forge) -> None:
    """The PR's diff shows it only as a line of dev's that the PR takes back."""
    _dev_elsewhere(f)
    f.git("merge", "-q", "-s", "ours", "-m", "Merge dev", "dev")


def resolved_conflict(f: Forge) -> None:
    f.on_dev(lambda: f.edit("app.py", 20, "dev's line"))
    f.merge(ok=(1,), commit=False)
    f.write("app.py", [*LINES[:20], "reviewed", *LINES[21:]])
    f.commit("Merge dev")


def commit_and_its_revert(f: Forge) -> None:
    f.edit("app.py", 30, "unreviewed")
    f.commit("more")
    f.git("revert", "--no-edit", "HEAD")
    _dev_elsewhere(f)
    f.merge()


def own_commit_after_the_merge(f: Forge) -> None:
    clean(f)
    f.edit("other.py", 10, "tiny")
    f.commit("tiny")


def empty_commit(f: Forge) -> None:
    f.git("commit", "-q", "--allow-empty", "-m", "rerun CI")


def merge_of_another_branch(f: Forge) -> None:
    f.git("checkout", "-q", "-b", "side", "dev")
    f.edit("other.py", 3, "never on dev")
    f.commit("side")
    f.git("checkout", "-q", "pr")
    f.merge("side")


def merge_of_a_branch_cut_from_dev_that_dev_later_took(f: Forge) -> None:
    """What came in is on dev, but dev never was at it: only as a merge's second parent."""
    merge_of_another_branch(f)
    f.git("checkout", "-q", "dev")
    f.merge("side")
    f.git("checkout", "-q", "pr")


def octopus(f: Forge) -> None:
    f.git("checkout", "-q", "-b", "side", "dev")
    f.write("side.py", ["x"])
    f.commit("side")
    _dev_elsewhere(f)
    f.git("merge", "-q", "-m", "Merge dev", "dev", "side")


def force_push_that_drops_it(f: Forge) -> None:
    f.git("checkout", "-q", "-B", "pr", "dev")
    f.edit("app.py", 20, "reviewed")
    f.commit("the PR's change, again")


def dev_moved_the_file(f: Forge) -> None:
    f.on_dev(lambda: f.git("mv", "app.py", "moved.py"))
    f.merge()
    assert "reviewed" in (f.path / "moved.py").read_text()  # git follows the move without a conflict


def dev_changed_the_line_next_to_it(f: Forge) -> None:
    f.on_dev(lambda: f.edit("app.py", 22, "dev, two lines down"))
    f.merge()


def dev_made_part_of_the_change(f: Forge) -> None:
    f.on_dev(lambda: f.edit("app.py", 20, "reviewed"))
    f.merge()


def stacked_on_a_pr_that_landed(f: Forge) -> None:
    """The reviewer read both changes as one. Once the parent is on dev, what is left was never shown on its own."""
    f.git("checkout", "-q", "-B", "parent", "dev")
    f.edit("other.py", 10, "a guard")
    f.commit("the parent's change")
    f.git("checkout", "-q", "-B", "pr")
    f.edit("other.py", 10, LINES[10])
    f.edit("app.py", 20, "the child's")
    f.reviewed = f.commit("the child's change, which takes the guard out")
    f.git("checkout", "-q", "dev")
    f.merge("parent")
    f.git("checkout", "-q", "pr")
    _dev_elsewhere(f)
    f.merge()


def stacked_on_an_open_pr(f: Forge) -> None:
    f.git("checkout", "-q", "-b", "parent", "dev")
    f.edit("other.py", 10, "the parent's")
    f.commit("the parent's change")
    f.git("checkout", "-q", "pr")
    f.merge("parent")


def dev_as_the_first_parent(f: Forge) -> None:
    _dev_elsewhere(f)
    f.git("checkout", "-q", "-B", "tmp", "dev")
    f.merge("pr")
    f.git("checkout", "-q", "-B", "pr", "tmp")


REFUSED = {
    evil_merge_in_a_reviewed_file: "git's own merge doesn't", evil_merge_in_another_file: "git's own merge doesn't",
    evil_merge_that_drops_devs_change: "git's own merge doesn't", resolved_conflict: "resolved by hand",
    commit_and_its_revert: "the branch's own", own_commit_after_the_merge: "the branch's own",
    empty_commit: "the branch's own", merge_of_another_branch: "never was at",
    merge_of_a_branch_cut_from_dev_that_dev_later_took: "never was at", octopus: "the branch's own",
    force_push_that_drops_it: "the branch's own", dev_moved_the_file: "not what it was",
    dev_changed_the_line_next_to_it: "not what it was", dev_made_part_of_the_change: "not what it was",
    stacked_on_a_pr_that_landed: "one state of dev", stacked_on_an_open_pr: "never was at",
    dev_as_the_first_parent: "never was at",
}


@pytest.mark.parametrize("build,why", [(clean, ""), *REFUSED.items()], ids=lambda v: getattr(v, "__name__", ""))
def test_only_the_clean_merge_of_dev_keeps_the_review(forge: Forge, build, why: str) -> None:
    build(forge)
    got = _carried(forge, forge.git("rev-parse", "pr"))
    if build is clean:
        assert got == review_carry.Carry(commit=forge.reviewed)
    else:
        assert got.commit == "" and why in got.why


def test_a_commit_of_another_pr_covers_nothing(forge: Forge) -> None:
    forge.git("checkout", "-q", "-b", "another", "dev")
    forge.edit("app.py", 20, "reviewed")
    another = forge.commit("the same change on another PR")
    forge.git("checkout", "-q", "pr")
    clean(forge)
    head = forge.git("rev-parse", "pr")
    assert _carried(forge, head, another).commit == ""
    assert _carried(forge, head, "f" * 40).commit == ""  # one that doesn't exist


@pytest.mark.parametrize("was,now", [
    (b"a\r\n", b"a\n"), (b"a\n", b"a"), (b"\0one", b"\0two"), (b"caf\xc3\xa9", b"caf\xe9"), (b"-- a\n", b"++ a\n")])
def test_a_change_is_compared_by_its_bytes(forge: Forge, was: bytes, now: bytes) -> None:
    made = []
    for content in (was, now):
        forge.git("checkout", "-q", "--detach", "dev")
        (forge.path / "f").write_bytes(content)
        made.append(forge.commit("f"))
    forge.git("checkout", "-q", "--detach", "dev")
    (forge.path / "f").write_bytes(was)
    (forge.path / "f").chmod(0o755)
    made.append(forge.commit("f, executable"))
    repo = review_carry.Repo(forge.path / ".git")
    was_, now_, executable = (review_carry.change(repo, "dev", c) for c in made)
    assert was_ and len({tuple(was_), tuple(now_), tuple(executable)}) == 3


def test_what_cant_be_read_carries_nothing(forge: Forge, monkeypatch: pytest.MonkeyPatch) -> None:
    clean(forge)
    head = forge.git("rev-parse", "pr")
    for name, value in (("MAX_DIFF_BYTES", 10), ("BUDGET_S", 0.0)):
        with monkeypatch.context() as m, pytest.raises(review_carry.Unreadable):
            m.setattr(review_carry, name, value)
            _carried(forge, head)
    with pytest.raises(review_carry.Unreadable), review_carry.fetched(f"file://{forge.path}/gone", "dev", head):
        pass
    with pytest.raises(review_carry.Unreadable), review_carry.fetched(f"file://{forge.path}", "dev", "--all"):
        pass
    monkeypatch.setattr(review_carry, "MAX_MERGES", 1)
    assert "more than 1" in _carried(forge, head).why


# ── the status ───────────────────────────────────────────────────────────────


def _marker(sha: str, *, by: str = "OWNER", at: str = REVIEWED_AT, tail: str = "") -> dict:
    return {"author_association": by, "created_at": at, "user": {"type": "User", "login": "r"},
            "body": pre_merge_review.MARKER.format(sha=sha, level="high") + f"\nPre-merge review: 3{tail}"}


@pytest.fixture
def status(forge: Forge, monkeypatch: pytest.MonkeyPatch) -> Callable[..., dict]:
    """Runs the job's ``main`` on the forge's PR and returns the status it set."""
    real = review_carry.fetched

    @contextmanager
    def local(url: str, branch: str, head: str):
        assert url == "https://github.com/o/r.git"
        with real(f"file://{forge.path}", branch, head) as repo:
            yield repo

    monkeypatch.setattr(review_carry, "fetched", local)

    def run(comments: list[dict], events: list[dict] | None | Exception = None) -> dict:
        head = forge.git("rev-parse", "pr")
        sent: dict[str, str] = {}

        def gh(*args: str):
            path = next(a for a in args if a.lstrip("/").startswith("repos/")).lstrip("/")
            if "/statuses/" in path:
                assert path.endswith(head)
                sent.update(a.split("=", 1) for a in args if "=" in a)
                return None
            if path.endswith("/pulls/9"):
                return {"state": "open", "number": 9, "head": {"sha": head}, "base": {"ref": "dev"}, "title": "x",
                        "body": "", "user": {"type": "User", "login": "a"}}
            if "/issues/9/events" in path and isinstance(events, Exception):
                raise events
            rows = {"pulls/9/files": [{"filename": "auditor/agent_tokens.py", "additions": 3}],
                    "issues/9/comments": comments, "issues/9/events": events or []}
            found = next((v for k, v in rows.items() if f"/{k}" in path), [])
            return [found] if "--slurp" in args else found

        monkeypatch.setattr(pre_merge_review, "_gh", gh)
        assert pre_merge_review.main(["--repo", "o/r", "--pr", "9"]) == 0
        return sent

    return run


def test_the_status_names_the_commit_reviewed_and_every_reader_agrees(forge: Forge, status) -> None:
    clean(forge)
    head = forge.git("rev-parse", "pr")
    got = status([_marker(forge.reviewed, tail="; dropped by the review's cap: 7.")])
    assert got["state"] == "success" and len(got["description"]) <= 140
    assert got["description"].startswith(
        f"reviewed at high on {forge.reviewed[:12]}, only dev merged in up to {head[:12]}, its cap dropped 7 finding(s)")
    assert "merge policy" in got["description"]  # why it is needed is worked out on the head, as before

    def view(state: str) -> dict:
        return {"state": "OPEN", "mergeable": "MERGEABLE", "labels": [], "isDraft": False, "statusCheckRollup": [
            {"__typename": "CheckRun", "name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"__typename": "StatusContext", "context": got["context"], "state": state}]}

    # the review bot and the unblock list start a review where this says so; the merge route and the queue count reds
    green, red = view(got["state"].upper()), view("FAILURE")
    assert unblock.state_of(green) == "green" and not pack_loop.review_only(green)
    assert unblock.state_of(red) == "review" and pack_loop.review_only(red)
    assert not any(check_runs.is_red(c) for c in check_runs.current(green["statusCheckRollup"]))


def test_nothing_else_decides_by_a_marker() -> None:
    """They agree because only the status is read. A module that starts to read markers has to ask ``carry`` too."""
    readers = {p.name for p in (ROOT / "auditor").rglob("*.py")
               if any(name in p.read_text(encoding="utf-8") for name in ("review_marker(", "earlier_markers(", "pre_merge_review.MARKER_RE"))}
    # a record says what one commit carries; the stale-PR duty dates progress by a marker and leaves the head it names
    # alone, and reads whether a review is needed from the status (``unblock.state_of``)
    assert readers == {"pre_merge_review.py", "review_records.py", "stale_prs.py"}


def test_an_untrusted_marker_carries_nothing(forge: Forge, status, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("auditor.github_auth.merge_identity", lambda: "")
    clean(forge)
    for by in ("NONE", "CONTRIBUTOR"):
        assert status([_marker(forge.reviewed, by=by)])["state"] == "failure"
    quoted = _marker(forge.reviewed)
    assert status([{**quoted, "body": "> " + quoted["body"]}])["state"] == "failure"


def test_a_marker_from_before_a_change_of_base_carries_nothing(forge: Forge, status) -> None:
    clean(forge)
    for event in ("base_ref_changed", "automatic_base_change_succeeded", "base_ref_force_pushed"):
        moved = [{"event": "labeled", "created_at": LATER}, {"event": event, "created_at": LATER}]
        assert status([_marker(forge.reviewed)], moved)["state"] == "failure", event
        assert status([_marker(forge.reviewed, at="2027-01-01T12:00:00Z")], moved)["state"] == "success", event


def test_events_github_doesnt_give_carry_nothing(forge: Forge, status) -> None:
    clean(forge)
    assert status([_marker(forge.reviewed)], subprocess.CalledProcessError(1, "gh"))["state"] == "failure"
    assert status([_marker(forge.reviewed)], [{"event": "base_ref_changed", "created_at": None}])["state"] == "failure"


def test_a_review_of_the_head_itself_asks_git_nothing(forge: Forge, status, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_carry, "fetched", lambda *a: pytest.fail("no need to look for an earlier review"))
    assert status([_marker(forge.reviewed)])["description"].startswith(f"reviewed at high on {forge.reviewed[:12]} (")
    assert status([])["state"] == "failure"


def test_a_stack_parent_whose_review_still_counts_is_left_out_of_the_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """The parent's own status is green then, so the child's size reads it as reviewed too."""
    parent, head, old = "b" * 40, "a" * 40, "c" * 40

    def gh(*args: str):
        path = args[-1]
        if "--slurp" in args:
            return [[_marker(old)]]  # the parent's comments
        if "/compare/" in path:
            return {"files": [{"filename": "auditor/x.py", "additions": 3}]}
        if not path.endswith("page=1"):
            return []
        return [{"sha": parent}, {"sha": head}] if "/commits" in path else [
            {"number": 7, "head": {"sha": parent}, "base": {"ref": "dev"}}]

    monkeypatch.setattr(pre_merge_review, "_gh", gh)
    files = [{"filename": "auditor/x.py", "additions": 900}]
    for commit, added in ((old, 3), ("", 900)):
        monkeypatch.setattr(pre_merge_review, "carry", lambda *a, c=commit: review_carry.Carry(commit=c))
        assert pre_merge_review.own_size("o/r", 9, {"head": {"sha": head}}, files).added == added


def test_a_push_sets_the_status_again_without_a_comment() -> None:
    text = (ROOT / ".github/workflows/pre-merge-review.yml").read_text(encoding="utf-8")
    assert "types: [opened, synchronize, reopened, edited, ready_for_review]" in text
    assert "github.event_name == 'pull_request' ||" in text
