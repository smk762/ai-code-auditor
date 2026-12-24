"""The oracle of tests/split_oracle.py over the judging code: a slice of its grid here, the whole grid with
``SPLIT_ORACLE=full`` (about 13 minutes of CPU). Its module docstring has the truth rule and what it leaves out."""
from __future__ import annotations

import os
import random
from collections import defaultdict
from pathlib import Path

from tests import split_oracle as oracle

FULL = os.environ.get("SPLIT_ORACLE") == "full"
SLICE = 600

# Wrong verdicts the judging code gives today, in the slice and in the whole grid: projects judged wrong under at
# least one draw. A lower count is progress: lower the number here with it. A higher one is a regression.
#   unseen  passed, and the split run never failed the test the patch broke, so nothing was there to judge
#   excused passed, though the split run did fail that test
#   blamed  failed, though the patch broke nothing
KNOWN = {"slice": {"unseen": 36, "excused": 14, "blamed": 87}, "full": {"unseen": 940, "excused": 298, "blamed": 1707}}


def test_the_judge_gives_no_more_wrong_verdicts_than_known(tmp_path: Path) -> None:
    cases = [c for c in oracle.grid() if oracle.truth(c)[0] != "unscored"]
    if not FULL:
        cases = random.Random(1865).sample(cases, SLICE)
    wrong: dict[str, set[str]] = defaultdict(set)
    for case in cases:
        bad = oracle.truth(case)[0] == "bad"
        for v in oracle.verdicts(case, tmp_path, draws=oracle.DRAWS if FULL else 2):
            if v["said"] == ("pass" if bad else "blame"):
                wrong[("excused" if v["shown"] else "unseen") if bad else "blamed"].add(case.id)
    known = KNOWN["full" if FULL else "slice"]
    worse = {kind: (len(wrong[kind]), most, sorted(wrong[kind])[:20]) for kind, most in known.items()
             if len(wrong[kind]) > most}
    assert not worse, worse


def _picked(*ids: str) -> list[oracle.Case]:
    found = {c.id: c for c in oracle.grid() if c.id in ids}
    return [found[i] for i in ids]


def test_real_pytest_fails_what_the_truth_says(tmp_path: Path) -> None:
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


def test_a_judge_that_passes_or_blames_everything_is_caught() -> None:
    """The grid holds enough of both verdicts, on every axis, for a broken judge to show."""
    by_axis: dict[tuple[str, str], set[str]] = defaultdict(set)
    for case in oracle.grid():
        for axis in ("leans", "state", "options", "event"):
            by_axis[axis, getattr(case, axis)].add(oracle.truth(case)[0])
    assert all({"good", "bad"} <= seen for seen in by_axis.values()), by_axis
