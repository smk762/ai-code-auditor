"""The prompt gate's retention set (#278): proven MEDIUM+ issues, each in its code unit at the commit that still
had the bug, read from the mirrors without writing them; an arm retains an issue matched in either run; the
incumbent's retained count is the sample size, and a candidate losing one of them fails."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from auditor import prompt_gate as pg
from auditor import prompt_retention as pr
from auditor.contracts import CodeUnit
from auditor.llm_client import PROMPTS
from tests.test_prompt_gate import WHY, _issue, _load_eval

INC, CAND = "haiku-v2", "haiku-v3"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _mirror(root: Path, name: str, files: dict[str, str]) -> tuple[Path, str]:
    """A mirror whose first commit has *files*; a later commit rewrites every one. Returns it and the first sha."""
    m = root / name
    m.mkdir(parents=True)
    _git(m, "init", "-q", "-b", "dev")
    _git(m, "config", "user.email", "t@example.com")
    _git(m, "config", "user.name", "t")
    for rel, text in files.items():
        (m / rel).parent.mkdir(parents=True, exist_ok=True)
        (m / rel).write_text(text)
    _git(m, "add", "-A")
    _git(m, "commit", "-q", "-m", "buggy")
    base = _git(m, "rev-parse", "HEAD")
    for rel in files:
        (m / rel).write_text("def fixed():\n    return 0\n")
    _git(m, "commit", "-q", "-am", "fix")
    return m, base


def _pack(out: Path, pid: str, *, repo: str, repo_path: str, file: str, line: int = 1, symbol: str = "",
          severity: str = "MEDIUM", status: str = "resolved", kind: str = "repro", base_sha: str = "a" * 40,
          needs_repro: bool | None = None) -> dict:
    d = out / "agent_packs"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{pid}.yaml").write_text(yaml.safe_dump({
        "work_item_id": pid, "status": status, "priority": {"severity": severity},
        "repo": {"name": repo, "path": repo_path},
        "location": {"file_path": f"{repo_path}/{file}", "line": line, "evidence": symbol},
        "narrative": {"title": f"title {pid}", "description": f"description {pid}"},
        "verification": {"evidence": {"kind": kind, "base_sha": base_sha,
                                      **({} if needs_repro is None else {"needs_repro": needs_repro})}}}))
    return {"id": pid, "status": status, "severity": severity, "repo": repo}


def _index(out: Path, entries: list[dict]) -> None:
    (out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": entries}))


def test_only_medium_plus_repro_packs_with_a_base_sha_and_a_scanned_file_are_eligible(tmp_path: Path) -> None:
    rp = "/home/u/mirrors/r"
    entries = [
        _pack(tmp_path, "pack-ok", repo="r", repo_path=rp, file="a.py", severity="HIGH"),
        _pack(tmp_path, "pack-low", repo="r", repo_path=rp, file="a.py", severity="LOW"),
        _pack(tmp_path, "pack-open", repo="r", repo_path=rp, file="a.py", status="open"),
        _pack(tmp_path, "pack-waived", repo="r", repo_path=rp, file="a.py", kind="waiver"),
        _pack(tmp_path, "pack-nosha", repo="r", repo_path=rp, file="a.py", base_sha=""),
        _pack(tmp_path, "pack-doc", repo="r", repo_path=rp, file="README.md"),
        _pack(tmp_path, "pack-outside", repo="r", repo_path=rp, file="../a.py"),
        _pack(tmp_path, "pack-unrelated", repo="r", repo_path=rp, file="a.py"),
        _pack(tmp_path, "pack-labelled", repo="r", repo_path=rp, file="b/c.ts"),
        # a contract fix a test proved (#1032) is not a bug the scan must re-find; a bug pack's repro is
        _pack(tmp_path, "pack-contract", repo="r", repo_path=rp, file="a.py", needs_repro=False),
        _pack(tmp_path, "pack-bug", repo="r", repo_path=rp, file="a.py", needs_repro=True),
    ]
    _index(tmp_path, entries)
    got = pr.eligible(tmp_path, fidelity={"pack-unrelated": "unrelated", "pack-labelled": "exercises_the_bug"})
    assert [(k.pack, k.rel_path, k.severity) for k in got] == [("pack-bug", "a.py", "MEDIUM"),
                                                                ("pack-labelled", "b/c.ts", "MEDIUM"),
                                                                ("pack-ok", "a.py", "HIGH")]
    # a file outside the repo whose path the pack names can't be placed in it
    assert pr._relative("/elsewhere/a.py", rp) == "" and pr._relative(f"{rp}/../x.py", rp) == ""


SRC = ("import os\n\n\ndef helper(x):\n    return x\n\n\ndef buggy(path):\n    \"\"\"Doc.\"\"\"\n"
       "    return open(path).read()\n")


def test_the_unit_is_cut_at_base_sha_by_its_symbol_and_the_mirror_is_never_written(tmp_path: Path) -> None:
    m, base = _mirror(tmp_path, "r", {"pkg/mod.py": SRC})
    head, status = _git(m, "rev-parse", "HEAD"), _git(m, "status", "--porcelain")
    # the model's line counts from the unit's top (3), which in the file is inside helper: the symbol wins
    known = pr.Known(pack="p", repo="r", severity="MEDIUM", title="t", description="d", rel_path="pkg/mod.py",
                     line=3, symbol="buggy", base_sha=base)
    unit, why = pr.cut_unit(known, m)
    assert why == "" and unit is not None
    assert unit.symbol == "buggy" and "open(path).read()" in unit.raw_text  # the buggy code, not the fix
    assert unit.file_path == str(m / "pkg/mod.py") and (unit.start_line, unit.end_line) == (8, 10)
    # no symbol: the smallest unit holding the line
    assert pr.cut_unit(pr.Known(**{**known.__dict__, "symbol": "", "line": 5}), m)[0].symbol == "helper"
    assert pr.cut_unit(pr.Known(**{**known.__dict__, "rel_path": "gone.py"}), m) == (None, "file not at base_sha")
    assert pr.cut_unit(pr.Known(**{**known.__dict__, "rel_path": "../x.py"}), m)[0] is None
    assert (_git(m, "rev-parse", "HEAD"), _git(m, "status", "--porcelain")) == (head, status)


def test_the_sample_is_stratified_seeded_and_takes_one_pack_per_unit(tmp_path: Path) -> None:
    funcs = "".join(f"def f{i}(x):\n    return x + {i}\n\n\n" for i in range(8))
    mirrors, cands = {}, []
    for repo in ("big", "small", "tiny"):
        m, base = _mirror(tmp_path, repo, {"m.py": funcs})
        mirrors[repo] = m
        n = {"big": 8, "small": 3, "tiny": 1}[repo]
        cands += [pr.Known(pack=f"{repo}-{i}", repo=repo, severity="MEDIUM", title="t", description="d",
                           rel_path="m.py", line=1, symbol=f"f{i}", base_sha=base) for i in range(n)]
    # two packs on one unit: only one is taken
    cands.append(pr.Known(**{**cands[0].__dict__, "pack": "big-dup"}))
    picked, _ = pr.sample(cands, 100, 7, mirrors)
    by_repo = {r: sum(k.repo == r for k, _ in picked) for r in mirrors}
    assert by_repo == {"big": 4, "small": 3, "tiny": 1}
    assert len({u.id for _, u in picked}) == len(picked)
    assert [k.pack for k, _ in pr.sample(cands, 100, 7, mirrors)[0]] == [k.pack for k, _ in picked]  # seeded
    short, _ = pr.sample(cands, 3, 7, mirrors)
    assert {k.repo for k, _ in short} == {"big", "small", "tiny"}  # repos take turns
    assert pr.sample(cands, 5, 7, {"big": mirrors["big"]})[1]["no mirror"] == 4


# ── the gate's rule ──────────────────────────────────────────────────────────────────────────────────────

def _row(pack: str, sev: str, *found: str, judged: bool = True) -> dict:
    return {"unit": f"u-{pack}", "issue_key": pack, "severity": sev, "found_by": sorted(found), "judged": judged}


def _kept(n: int, *found: str) -> list[dict]:
    return [_row(f"p{i}", "MEDIUM", *found) for i in range(n)]


def test_an_arm_retains_an_issue_matched_in_either_run_and_the_worst_grade_counts() -> None:
    labels1, labels2 = {"F1": INC, "F2": CAND}, {"F1": CAND, "F2": INC, "F3": "elsewhere"}
    row = pg.retention_row("u", {"pack": "p", "severity": "MEDIUM"}, [
        ({"known_issue_severity": "LOW", "matching_findings": ["F1", "F9"]}, labels1),
        ({"known_issue_severity": "HIGH", "matching_findings": ["F1", "F3"]}, labels2)], [INC, CAND])
    assert row["found_by"] == [INC, CAND] and row["severity"] == "HIGH" and row["runs"] == [[INC], [CAND]]
    unread = pg.retention_row("u", {"pack": "p"}, [(None, {})], [INC, CAND])
    assert unread["judged"] is False and unread["severity"] == "NONE"


def test_a_retained_issue_the_candidate_loses_fails_and_the_sample_is_what_the_incumbent_retains() -> None:
    random_issues = [_issue("g", "won", "HIGH", CAND)]  # a gain on the random sample, which has few MEDIUM+
    rows = [*_kept(20, INC, CAND), _row("lost", "HIGH", INC)]
    r = pg.decide(random_issues, [], INC, CAND, retention=rows)
    assert r["status"] == "fail" and r["blocking"] == ["u-lost::lost"] and r["sample_n"] == 21
    assert r["retention"]["refind_rate"] == {INC: 1.0, CAND: round(20 / 21, 4)}
    waived = pg.decide(random_issues, [], INC, CAND, {"u-lost::lost": WHY}, retention=rows)
    assert waived["status"] == "pass"
    # a random-sample MEDIUM+ loss still blocks beside the set
    both = pg.decide([*random_issues, _issue("x", "gone", "MEDIUM", INC)], [], INC, CAND,
                     {"u-lost::lost": WHY}, retention=rows)
    assert both["status"] == "fail" and both["blocking"] == ["x::gone"]


def test_below_20_retained_is_insufficient_and_a_regraded_or_unread_issue_leaves_the_set() -> None:
    gain = [_issue("g", "won", "HIGH", CAND)]
    rows = [*_kept(19, INC, CAND), _row("low", "LOW", INC), _row("none", "NONE", INC),
            _row("unread", "NONE", judged=False), _row("missed", "MEDIUM", CAND)]
    r = pg.decide(gain, [], INC, CAND, retention=rows)
    assert r["status"] == "insufficient" and r["sample_n"] == 19 and "retains 19" in r["reason"]
    ret = r["retention"]
    assert (ret["units"], ret["unjudged"], ret["regraded_below_medium"], ret["medium_known"]) == (23, 1, 2, 20)
    assert ret["kept_only_by_candidate"] == ["u-missed::missed"]
    assert pg.decide(gain, [], INC, CAND, retention=[*rows, _row("20th", "MEDIUM", INC, CAND)])["status"] == "pass"


def test_the_set_alone_never_passes_a_candidate() -> None:
    r = pg.decide([], [], INC, CAND, retention=_kept(25, INC, CAND))
    assert r["status"] == "insufficient" and "no random sample" in r["reason"]
    assert pg.decide([], [], INC, CAND, retention=[*_kept(25, INC, CAND), _row("l", "MEDIUM", INC)])[
        "status"] == "fail"


def test_the_cli_decides_again_with_the_retention_set(tmp_path: Path) -> None:
    rows = [*_kept(20, INC, CAND), _row("lost", "HIGH", INC)]
    issues = [_issue("g", "won", "HIGH", CAND)]
    pg.write(tmp_path, issues, [], pg.decide(issues, [], INC, CAND, retention=rows), retention=rows,
             extra={"retention_reruns": 3})
    assert pg.read_retention(tmp_path) == rows and pg.read_retention(tmp_path / "nowhere") is None
    assert pg.main([str(tmp_path)]) == 1
    assert pg.main([str(tmp_path), "--waive", f"u-lost::lost={WHY}"]) == 0
    rep = json.loads((tmp_path / pg.GATE_NAME).read_text())
    assert rep["status"] == "pass" and rep["retention"]["n"] == 21 and rep["retention_reruns"] == 3


def test_the_trust_gate_reads_the_retention_sample_size() -> None:
    from auditor import trust_eval

    rep = {"status": "pass", "medium_known": 3, "sample_n": 25, "candidate": CAND, "incumbent": INC}
    gate = {g.id: g for g in trust_eval.build_gates({}, None, prompt_promotion=rep)}["prompts.promotion"]
    assert gate.status == "pass" and gate.n == 25


# ── model_eval.py --retention, end to end with a fake model ─────────────────────────────────────────

# What each arm reports per unit and run, and whether the matcher says it describes the known issue:
# u1 both find it; v3 misses u2 once and finds it on the rerun; v3 never finds u3; u4 only v3 finds.
REPORTS = {
    (INC, "u1"): [["hit"], ["hit"]], (CAND, "u1"): [["hit"], ["hit"]],
    (INC, "u2"): [["hit"], ["hit"]], (CAND, "u2"): [["other"], ["hit"]],
    (INC, "u3"): [["hit"], ["hit"]], (CAND, "u3"): [[], ["other"]],
    (INC, "u4"): [[], []], (CAND, "u4"): [["hit"], ["hit"]],
}
REPORTS_UNITS = ("u1", "u2", "u3", "u4")


def test_retention_runs_both_arms_reruns_disagreements_and_matches_blind(tmp_path: Path, monkeypatch) -> None:
    mod = _load_eval(monkeypatch)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(pg, "MIN_MEDIUM", 2)
    units = {u: CodeUnit(id=u, repo="r", file_path=f"{u}.py", symbol="f", kind="function", language="python",
                         start_line=1, end_line=3, raw_text="def f(x):\n    return run(x)\n") for u in REPORTS_UNITS}
    known = {u: pr.Known(pack=f"pack-{u}", repo="r", severity="MEDIUM", title=f"known-{u}", description="bad",
                         rel_path=f"{u}.py", line=2, symbol="f", base_sha="b" * 40) for u in units}
    monkeypatch.setattr(mod, "sample_units", lambda *a, **k: pytest.fail("--n 0 samples no random units"))
    monkeypatch.setattr(mod, "sample_retention",
                        lambda n, seed, packs_dir: [(known[u], units[u], str(tmp_path), "briefing") for u in units])
    monkeypatch.setattr(mod.anthropic, "Anthropic", lambda **k: object())
    runs: dict = {}
    match_prompts: list[str] = []

    def fake_call(client, arm, content, max_tokens, schema=None):
        if arm.name == "matcher":
            match_prompts.append(content)
            assert schema is mod.MATCH_SCHEMA
            found = re.findall(r"\[(F\d+)\][^\n]*\ntitle: (\S+)", content)
            return {"cost": 0.02, "text": json.dumps({"known_issue_severity": "MEDIUM", "reason": "r",
                                                      "matching_findings": [f for f, t in found if t == "hit"]})}
        assert arm.name != "judge"
        uid = next(u for u in units if f"{u}.py" in content)
        assert PROMPTS[arm.prompt][:200] in content
        n = runs[(arm.name, uid)] = runs.get((arm.name, uid), 0) + 1
        return {"cost": 0.001, "text": json.dumps([{"title": k, "severity": "MEDIUM", "line": 2}
                                                   for k in REPORTS[(arm.name, uid)][n - 1]])}

    monkeypatch.setattr(mod, "call", fake_call)
    monkeypatch.setattr(sys, "argv", ["model_eval.py", "--sync", "--n", "0", "--arms", f"{INC},{CAND}",
                                      "--compare", f"{INC}:{CAND}", "--retention", "4"])
    assert mod.main() == 0

    assert runs == {(a, u): 1 if u == "u1" else 2 for a, u in REPORTS}  # only disagreements reviewed again
    assert len(match_prompts) == 4 + 3
    for text in match_prompts:  # the matcher never sees which instructions an arm had
        assert PROMPTS["v2"][:200] not in text and PROMPTS["v3"][:200] not in text
        assert INC not in text and CAND not in text
    [run_dir] = list((tmp_path / "reports" / "model_eval").iterdir())
    rows = {r["issue_key"]: r for r in pg.read_retention(run_dir)}
    assert {k: r["found_by"] for k, r in rows.items()} == {
        "pack-u1": [INC, CAND], "pack-u2": [INC, CAND], "pack-u3": [INC], "pack-u4": [CAND]}
    rep = json.loads((run_dir / pg.GATE_NAME).read_text())
    assert rep["status"] == "fail" and rep["blocking"] == ["u3::pack-u3"] and rep["retention_reruns"] == 3
    assert rep["retention"]["n"] == 3 and rep["retention"]["refind_rate"] == {INC: 0.75, CAND: 0.75}
    matched = [json.loads(ln) for ln in (run_dir / "matches_retention.jsonl").read_text().splitlines()]
    assert {(m["run"], m["unit"]) for m in matched} == {(1, u) for u in units} | {(2, u) for u in ("u2", "u3", "u4")}
    assert all({f["id"] for f in m["shown"]} == set(m["labels"]) for m in matched)
    assert "Retention set: 4 units" in (run_dir / "summary.md").read_text()


def test_a_failed_arm_review_is_not_scored_as_a_miss(tmp_path: Path, monkeypatch) -> None:
    mod = _load_eval(monkeypatch)
    unit = CodeUnit(id="u", repo="r", file_path="u.py", symbol="f", kind="function", language="python",
                    start_line=1, end_line=2, raw_text="def f():\n    return 1\n")
    known = pr.Known(pack="pack-u", repo="r", severity="MEDIUM", title="t", description="d", rel_path="u.py",
                     line=1, symbol="f", base_sha="b" * 40)

    def fake_many(_client, phase, jobs, concurrency=6):
        if phase.endswith("review"):
            return {job.key: {"error": "timeout"} for job in jobs}
        return {job.key: {"text": json.dumps({"known_issue_severity": "MEDIUM", "reason": "r",
                                              "matching_findings": []})} for job in jobs}

    monkeypatch.setattr(mod, "call_many", fake_many)
    arms = {n: mod.Arm(n, "claude-haiku-5-5", "low", "v2" if n == INC else "v3") for n in (INC, CAND)}
    rkey = mod.retention_key(known, unit)
    rows, _cost, redo = mod.run_retention(
        object(), (INC, CAND), arms, [(known, unit)],
        {("v2", rkey): "p", ("v3", rkey): "p"}, {rkey: "code"}, tmp_path, 1)
    assert redo == 0 and rows[0]["judged"] is False and rows[0]["severity"] == "NONE"


def test_retention_needs_compare_and_a_dry_run_calls_nothing(tmp_path: Path, monkeypatch, capsys) -> None:
    mod = _load_eval(monkeypatch)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["model_eval.py", "--n", "0", "--retention", "4"])
    assert mod.main() == 2
    unit = CodeUnit(id="u1", repo="r", file_path="u1.py", symbol="f", kind="function", language="python",
                    start_line=1, end_line=2, raw_text="def f(x):\n    return x\n")
    k = pr.Known(pack="p", repo="r", severity="HIGH", title="t", description="d", rel_path="u1.py", line=1,
                 symbol="f", base_sha="b" * 40)
    monkeypatch.setattr(mod, "sample_retention", lambda *a: [(k, unit, str(tmp_path), "briefing")])
    monkeypatch.setattr(mod.anthropic, "Anthropic", lambda **kw: pytest.fail("a dry run makes no client"))
    monkeypatch.setattr(sys, "argv", ["model_eval.py", "--n", "0", "--arms", f"{INC},{CAND}",
                                      "--compare", f"{INC}:{CAND}", "--retention", "1", "--dry-run"])
    assert mod.main() == 0
    assert "match calls $" in capsys.readouterr().out
