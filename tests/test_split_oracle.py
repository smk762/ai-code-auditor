"""The oracle of tests/split_oracle.py over the judging code: a slice of its grid here, the whole grid with
``SPLIT_ORACLE=full`` (about 20 minutes of CPU, and nothing runs it by itself). Its module docstring has the truth rule
and what it leaves out."""
from __future__ import annotations

import hashlib
import os
import random
import subprocess
from collections import defaultdict
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

import pytest

from tests import split_oracle as oracle

FULL = os.environ.get("SPLIT_ORACLE") == "full"
SLICE = 600

# The projects the judging code gets wrong today for a repo in validate.split_repos, under at least one draw:
#   unseen         passed, and the split run never failed the test the patch broke, so nothing was there to judge
#   excused        passed, though the split run did fail that test
#   blamed         failed, though the patch broke nothing
#   unjudged-bad   not judged at all (an env gap), and the patch breaks a test
#   unjudged-good  not judged at all, and it breaks none
# The slice's are named in a file, one a line, and any difference fails: one gone wrong, or one put right. When the
# judging code changes them on purpose, ``python -m tests.test_split_oracle`` writes the file again; its diff is the
# change to review. The whole grid's are too many to name: a count and a hash of the ids.
KNOWN = Path(__file__).with_name("split_oracle_known.txt")
KNOWN_FULL = {"unseen": (733, "7853fd9a10db1172"), "excused": (327, "a53b3608db3c375b"), "blamed": (2295, "4e1fd2d9bf3ab217"),
              "unjudged-bad": (561, "e01391b4e3135042"), "unjudged-good": (426, "d2bc7e31f063e115")}

# What validate_patch says of a repo that isn't in validate.split_repos, and every pytest run it asks for, as one hash.
# Taken from dev at fd93c36c with validate.test_workers: 1, before the list existed (``one_process(..., workers=1)`` with
# that code). Judging one-process runs differently on purpose changes it: say so in the PR that updates it.
ONE_PROCESS = {"slice": "51d4737523a72852", "full": "c02e9be41b02d89a"}


def _cases(*, scored: bool, full: bool = FULL) -> list[oracle.Case]:
    cases = [c for c in oracle.grid() if not scored or oracle.truth(c)[0] != "unscored"]
    return cases if full else random.Random(1865).sample(cases, SLICE)


def _wrong(cases: list[oracle.Case], work: Path, *, draws: int = 2) -> dict[str, set[str]]:
    wrong: dict[str, set[str]] = {kind: set() for kind in oracle.KINDS}
    for case in cases:
        for kind in oracle.wrong_kinds(oracle.truth(case)[0], oracle.verdicts(case, work, draws=draws)):
            wrong[kind].add(case.id)
    return wrong


def _known() -> dict[str, set[str]]:
    known: dict[str, set[str]] = {kind: set() for kind in oracle.KINDS}
    for line in KNOWN.read_text(encoding="utf-8").splitlines():
        kind, _, case = line.partition(" ")
        known[kind].add(case)
    return known


def _changes(wrong: dict[str, set[str]], known: dict[str, set[str]]) -> dict[str, dict[str, list[str]]]:
    return {kind: {"added": sorted(wrong[kind] - known[kind]), "removed": sorted(known[kind] - wrong[kind])}
            for kind in oracle.KINDS if wrong[kind] != known[kind]}


def one_process(work: Path, *, workers: int = 2) -> str:
    seen = hashlib.sha256()
    for case in _cases(scored=False):
        said = oracle.verdicts(case, work, workers=workers, listed=False, draws=oracle.DRAWS if FULL else 1)
        seen.update(repr((case.id, [(v["said"], v["asked"]) for v in said])).encode())
    return seen.hexdigest()[:16]


def test_the_judge_gets_wrong_exactly_the_projects_it_is_known_to(tmp_path: Path) -> None:
    if not FULL:
        if changes := _changes(_wrong(_cases(scored=True), tmp_path), _known()):
            pytest.fail("\n".join(f"{kind}, {how}: {case}" for kind, both in changes.items()
                                  for how, cases in both.items() for case in cases))
        return
    wrong = _wrong(_cases(scored=True), tmp_path, draws=oracle.DRAWS)
    got = {kind: (len(ids), hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()[:16]) for kind, ids in wrong.items()}
    assert got == KNOWN_FULL, "to name the projects, compare tests/split_oracle.py --out on this code and the code before"


def test_a_failing_tests_message_is_not_read_as_a_run_timeout(tmp_path: Path) -> None:
    """No project of the slice passes because its failing tests say "timed out": the same draw passes without the words."""
    for case in _cases(scored=True, full=False):
        for seed in range(2):
            if oracle.judge(case, tmp_path, seed=seed, says=": request timed out after 30s").said == "pass":
                assert oracle.judge(case, tmp_path, seed=seed).said == "pass", (case.id, seed)


def test_a_repo_not_listed_is_judged_as_one_process_was_before_the_list(tmp_path: Path) -> None:
    assert one_process(tmp_path) == ONE_PROCESS["full" if FULL else "slice"]


@pytest.mark.parametrize("listed,args", [(True, []), (False, ["-n", "2"])])
def test_measuring_the_wrong_kind_of_run_is_an_error(tmp_path: Path, monkeypatch, listed: bool, args: list[str]) -> None:
    from auditor import validator

    monkeypatch.setattr(validator, "parallel_args", lambda root, python: args)
    with pytest.raises(oracle.NotMeasured):
        oracle.judge(next(oracle.grid()), tmp_path, listed=listed)


def _picked(*ids: str) -> list[oracle.Case]:
    found = {c.id: c for c in oracle.grid() if c.id in ids}
    return [found[i] for i in ids]


def test_real_pytest_fails_what_the_truth_says(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")  # a CI may set it; the lines read must have no colour codes
    cases = [c for c in oracle.grid() if c.event == "none"]
    for case in random.Random(3).sample(cases, 60 if FULL else 6):
        assert not oracle.one_process_matches(case, tmp_path)


def test_the_replay_gives_the_verdict_real_pytest_runs_give(tmp_path: Path) -> None:
    """Projects whose verdict doesn't depend on which worker runs which test."""
    for n, case in enumerate(_picked("none/passes/break-s/none/none", "none/u-fails/nothing/none/none",
                                     "none/s-unloadable/fix-base/none/none", "none/passes/break-u/random-id/none",
                                     "none/passes/s-crashes/-n 2/none")):
        replayed = {oracle.judge(case, tmp_path / "replay", seed=s).said for s in range(20)}
        assert replayed == {oracle.judge(case, tmp_path / "real", seed=n, real=True).said}, case.id


def test_the_grid_holds_both_verdicts_on_every_axis() -> None:
    by_axis: dict[tuple[str, str], set[str]] = defaultdict(set)
    count = 0
    for case in oracle.grid():
        count += 1
        for axis in ("leans", "state", "options", "event"):
            by_axis[axis, getattr(case, axis)].add(oracle.truth(case)[0])
    assert count > 0, "oracle.grid() is empty"
    assert all({"good", "bad"} <= seen for seen in by_axis.values()), by_axis


@pytest.mark.parametrize("answer,shows_as", [({"passed": True}, "excused"), ({"passed": False}, "blamed"),
                                             ({"passed": False, "skipped_reason": "not judged"}, "unjudged-bad")])
def test_a_judge_that_gives_every_patch_one_answer_is_caught(tmp_path: Path, monkeypatch, answer: dict[str, object],
                                                             shows_as: str) -> None:
    from auditor import validator

    judge = validator.validate_patch_tree
    monkeypatch.setattr(validator, "validate_patch_tree", lambda *a, **k: replace(judge(*a, **k), **answer))
    cases = _cases(scored=True, full=False)[:80]
    ids = {c.id for c in cases}
    known = {kind: found & ids for kind, found in _known().items()}
    assert len(_changes(_wrong(cases, tmp_path), known)[shows_as]["added"]) >= 10


def test_a_run_nobody_reads_changes_no_other_run(tmp_path: Path, monkeypatch) -> None:
    """The draws of one run don't depend on the runs before it, unless the same run was asked for before."""
    cases = _cases(scored=True, full=False)[:80]
    before = _wrong(cases, tmp_path)
    replay, extra = oracle.Pytest.__call__, []

    def one_more(self, cmd, **how):
        runs, printed, now = list(self.runs), list(self.printed), self.now
        with suppress(subprocess.TimeoutExpired):
            replay(self, [*cmd[:cmd.index("pytest") + 1], "--", "tests/test_a.py", "tests/test_c.py"], **how)
        extra.append(self.runs[-1])
        self.runs, self.printed, self.now = runs, printed, now
        return replay(self, cmd, **how)

    monkeypatch.setattr(oracle.Pytest, "__call__", one_more)
    assert _wrong(cases, tmp_path) == before
    assert extra


def test_zero_count_selects_requested_comparison_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                     capsys: pytest.CaptureFixture[str]) -> None:
    class Pool:
        def __init__(self, jobs: int):
            self.jobs = jobs

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def map(self, function, tasks):
            assert tasks[0][0].startswith(expected_kind + ":0:")
            return [[{"truth": "good", "wrong": ""}] for _ in tasks]

    for option, expected_kind in (("--real", "real"), ("--check-truth", "truth")):
        monkeypatch.setattr("multiprocessing.Pool", Pool)
        monkeypatch.setattr("sys.argv", ["split_oracle.py", "--out", str(tmp_path / "out"), option, "0"])
        oracle.main()
        assert "no difference from real pytest" in capsys.readouterr().out


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        now = _wrong(_cases(scored=True, full=False), Path(tmp))
    KNOWN.write_text("".join(f"{kind} {case}\n" for kind in oracle.KINDS for case in sorted(now[kind])), encoding="utf-8")
