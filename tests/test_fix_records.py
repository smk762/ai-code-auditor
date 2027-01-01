"""Was a pack fix corrected before it merged (#713)? Read from validate_patch's record and the mirror, on a real repo."""
from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path

import pytest

from auditor import fix_records, merge_trust
from auditor import trust_metrics as tm

ROOT = Path(__file__).resolve().parents[1]
FIXER, REVIEWER = "fix-loop:grok-4.7", "claude-code:claude-opus-5.5"
BEFORE, MERGED, AFTER = "2026-12-10T08:00:00+00:00", "2026-12-10T09:00:00+00:00", "2026-12-10T10:00:00+00:00"


class Repo:
    """A mirror with one PR branch; :meth:`validate` records a run on the branch as it stands."""

    def __init__(self, tmp_path: Path) -> None:
        self.path, self.out = tmp_path / "a", tmp_path / "reports"
        self.path.mkdir()
        self.out.mkdir()
        self.runs: list[dict] = []
        self.git("init", "-q", "-b", "dev")
        self.write("x.py", "".join(f"line {i}\n" for i in range(40)))
        self.commit("base")
        self.git("checkout", "-q", "-b", "pr")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=self.path, check=True,
                              capture_output=True, text=True, timeout=60).stdout

    def write(self, name: str, text: str) -> None:
        (self.path / name).write_text(text)

    def edit(self, old: str, new: str) -> None:
        self.write("x.py", (self.path / "x.py").read_text().replace(old, new))

    def commit(self, msg: str) -> None:
        self.git("add", ".")
        self.git("commit", "-q", "-m", msg)

    def validate(self, agent: str, at: str = BEFORE, pack: str = "p1") -> None:
        self.validate_packs(agent, [pack], at=at)

    def validate_packs(self, agent: str, packs: list[str], at: str = BEFORE) -> None:
        self.runs.append({"at": at, "repo": "a", "agent": agent, "packs": [{"id": p, "class": ""} for p in packs],
                          "fingerprint": merge_trust.fingerprint(self.git("diff", "dev...HEAD"))})

    def dev_moves(self) -> None:
        self.git("checkout", "-q", "dev")
        self.edit("line 30\n", "line 30 on dev\n")
        self.commit("dev moves")
        self.git("checkout", "-q", "pr")

    def merge(self, *flags: str, packs: tuple[str, ...] = ("p1",)) -> dict:
        # Credit whoever last validated the diff that is about to merge, the same record production reads.
        fp = merge_trust.fingerprint(self.git("diff", "dev...HEAD"))
        credited = "unknown"
        for run in reversed(self.runs):
            if run.get("fingerprint") == fp:
                credited = str(run.get("agent") or "unknown")
                break
        self.git("checkout", "-q", "dev")
        self.git("merge", "-q", *(flags or ("--no-ff", "-m", "Merge pull request #1")), "pr")
        if flags:
            self.git("commit", "-q", "-m", "Fix (#1)")
        sha = self.git("rev-parse", "HEAD").strip()
        pr = {"url": "u1", "repo": "a", "merge_sha": sha, "merged_at": MERGED, "pack_ids": list(packs)}
        (self.out / tm.PRS_CACHE_NAME).write_text(json.dumps({"prs": [pr]}))
        (self.out / merge_trust.RECORD_NAME).write_text("".join(json.dumps(r) + "\n" for r in self.runs))
        tm.write_attribution(self.out, {"u1": {"agent": credited}}, at=MERGED)
        return fix_records.refresh(self.out, mirrors={"a": self.path})


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def _fix(repo: Repo, agent: str = FIXER) -> None:
    repo.edit("line 5\n", "line five\n")
    repo.commit("fix")
    repo.validate(agent)


def test_a_fix_that_merged_as_validated_is_clean(repo: Repo) -> None:
    _fix(repo)
    rep = repo.merge()
    assert rep["by_agent"][FIXER]["clean"] == rep["by_agent"][FIXER]["prs"] == 1


@pytest.mark.parametrize(("revalidated_by", "counts_against"), [
    ("", "nobody"), (REVIEWER, "another"), (FIXER, "by_self")])
def test_the_first_validated_diff_names_the_author_whoever_validated_last(repo: Repo, revalidated_by: str,
                                                                          counts_against: str) -> None:
    _fix(repo)
    repo.edit("line five\n", "line 5, fixed properly\n")
    repo.commit("fix review finding")
    if revalidated_by:
        repo.validate(revalidated_by)
    credited = revalidated_by or "unknown"
    rep = repo.merge()
    assert list(rep["by_agent"]) == [FIXER]
    assert rep["by_agent"][FIXER]["corrected"] == 1
    assert rep["by_agent"][FIXER]["corrected_credited_to"] == {counts_against: 1}
    assert [r["credited"] for r in rep["prs"]] == [credited]


def test_growing_the_pr_or_merging_dev_is_not_a_correction(repo: Repo) -> None:
    _fix(repo)
    repo.edit("line 20\n", "line twenty\n")
    repo.commit("fix another pack")
    repo.validate(REVIEWER, pack="p2")
    repo.dev_moves()
    repo.git("merge", "-q", "--no-edit", "dev")
    rep = repo.merge(packs=("p1", "p2"))
    assert rep["by_agent"][FIXER]["extended"] == 1 and rep["by_agent"][FIXER]["corrected"] == 0


def test_merging_dev_alone_leaves_the_fix_clean(repo: Repo) -> None:
    _fix(repo)
    repo.dev_moves()
    repo.git("merge", "-q", "--no-edit", "dev")
    assert repo.merge()["by_agent"][FIXER]["clean"] == 1


def test_dev_making_the_same_change_is_not_a_correction(repo: Repo) -> None:
    repo.edit("line 5\n", "line five\n")
    _fix_at_20 = ("line 20\n", "line twenty\n")
    repo.edit(*_fix_at_20)
    repo.commit("fix")
    repo.validate(FIXER)
    repo.git("checkout", "-q", "dev")
    repo.edit(*_fix_at_20)
    repo.commit("the same change on dev")
    repo.git("checkout", "-q", "pr")
    repo.git("merge", "-q", "--no-edit", "dev")
    assert repo.merge()["by_agent"][FIXER]["clean"] == 1


@pytest.mark.parametrize("resolved", ["line five\n", "line 5 on dev\n", "line five, and dev's\n"])
def test_a_conflict_resolved_inside_the_fix_is_a_correction(repo: Repo, resolved: str) -> None:
    repo.edit("line 20\n", "line twenty\n")
    _fix(repo)
    repo.git("checkout", "-q", "dev")
    repo.edit("line 5\n", "line 5 on dev\n")
    repo.commit("dev changes the same line")
    repo.git("checkout", "-q", "pr")
    repo.git("merge", "-q", "--no-commit", "-X", "ours", "dev")
    repo.edit("line five\n", resolved)
    repo.commit("merge dev by hand")
    assert repo.merge()["by_agent"][FIXER]["corrected"] == 1


def test_a_blank_line_is_not_a_change(repo: Repo) -> None:
    _fix(repo)
    repo.edit("line five\n", "line five\n\n")
    repo.commit("space it out")
    assert repo.merge()["by_agent"][FIXER]["clean"] == 1


def test_changing_a_requirement_of_the_fix_is_a_correction(repo: Repo) -> None:
    repo.write("requirements.txt", "lib==2\n")
    _fix(repo)
    repo.write("requirements.txt", "lib==3\n")
    repo.commit("pin another version")
    assert repo.merge()["by_agent"][FIXER]["corrected"] == 1


def test_a_refresh_out_of_time_leaves_the_rest_for_the_next(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _fix(repo)
    monkeypatch.setattr(fix_records, "BUDGET_S", -1)
    rep = repo.merge()
    assert rep["prs"] == [] and rep["left_out"] == {"not reached in time": 1}
    monkeypatch.undo()
    assert len(fix_records.refresh(repo.out, mirrors={"a": repo.path})["prs"]) == 1


def test_changing_only_the_fixs_test_is_counted_apart(repo: Repo) -> None:
    (repo.path / "tests").mkdir()
    repo.write("tests/test_x.py", "def test_x():\n    assert fixed()\n")
    _fix(repo)
    repo.write("tests/test_x.py", "def test_x():\n    assert fixed() is True\n")
    repo.commit("tighten the test")
    assert repo.merge()["by_agent"][FIXER]["tests_docs"] == 1


def test_a_run_after_the_merge_or_on_another_pack_names_no_author(repo: Repo) -> None:
    repo.edit("line 5\n", "line five\n")
    repo.commit("fix")
    repo.validate(FIXER, at=AFTER)
    repo.validate(REVIEWER, pack="p9")
    rep = repo.merge()
    assert rep["by_agent"] == {} and rep["unmatched"] == 1


def test_a_run_resolving_several_of_the_prs_packs_is_judged_once(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """Listed under each of the PR's packs, it must not reach judge twice: judge counts the runs it is given."""
    repo.edit("line 5\n", "line five\n")
    repo.commit("fix")
    repo.validate_packs(FIXER, ["p1", "p2"])
    seen: list[list[dict]] = []
    real = fix_records.judge

    def counting(path, pr, runs):
        seen.append(list(runs))
        return real(path, pr, runs)

    monkeypatch.setattr(fix_records, "judge", counting)
    rep = repo.merge(packs=("p1", "p2"))
    assert [len(runs) for runs in seen] == [1]
    assert rep["by_agent"][FIXER]["clean"] == 1


def test_a_squash_is_left_out_and_said_so(repo: Repo) -> None:
    _fix(repo)
    rep = repo.merge("--squash")
    assert rep["prs"] == [] and rep["left_out"] == {"squashed": 1}


def test_a_judged_pr_is_kept_without_its_mirror_and_takes_todays_credit(repo: Repo) -> None:
    _fix(repo)
    repo.merge()
    tm.write_attribution(repo.out, {"u1": {"agent": FIXER}}, at=MERGED)
    rep = fix_records.refresh(repo.out, mirrors={})
    assert [r["outcome"] for r in rep["prs"]] == ["clean"] and rep["prs"][0]["credited"] == FIXER


def test_a_non_string_agent_is_credited_to_itself_when_it_is_the_one_credited() -> None:
    row = {"agent": 12345, "outcome": "corrected", "credited": "12345"}
    assert fix_records.summary([row])["12345"]["corrected_credited_to"] == {"by_self": 1}


def test_a_rate_needs_enough_prs_and_the_text_says_who_it_counts_against() -> None:
    row = {"agent": FIXER, "outcome": "corrected", "credited": "unknown"}
    few = fix_records.summary([row])
    assert few[FIXER]["corrected_rate"] is None
    many = fix_records.summary([row] * 5 + [{**row, "outcome": "clean"}] * 15)
    assert many[FIXER]["corrected_rate"] == 0.25
    text = fix_records.render({"by_agent": many, "generated_at": MERGED, "unmatched": 2, "left_out": {"squashed": 1}})
    assert "25%" in text and "nobody 5" in text and "1 squashed" in text
    assert "No fix records yet" in fix_records.render({})


def test_no_trust_or_merge_path_reads_the_records() -> None:
    """Information only until the owner decides otherwise on #713: the recompute writes them, the CLI prints them."""
    readers = set()
    for path in [*(ROOT / "auditor").rglob("*.py"), *(ROOT / "scripts").rglob("*.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            named = ([a.name for a in node.names] + [getattr(node, "module", None) or ""]
                     if isinstance(node, ast.Import | ast.ImportFrom) else
                     [node.value] if isinstance(node, ast.Constant) and isinstance(node.value, str) else [])
            if any(n in ("fix_records", "auditor.fix_records", "fix_records.json") for n in named):
                readers.add(path.relative_to(ROOT).as_posix())
    assert readers == {"auditor/fix_records.py", "auditor/trust_recompute.py"}
