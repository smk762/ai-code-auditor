"""The judge check (#634): the eval judge scored apart on known-real and known-false findings."""
from __future__ import annotations

import dataclasses
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

from auditor import judge_eval
from auditor.agent_pack import write_pack
from tests.test_agent_pack import _mk_pack

ROOT = Path(__file__).resolve().parents[1]
REASON = "Not a bug: the caller already checks the length before this runs, see line 12."


def _rows(real: dict[str, int], false: dict[str, int]) -> list[dict]:
    return ([{"set": "real", "verdict": v} for v, n in real.items() for _ in range(n)]
            + [{"set": "false", "verdict": v} for v, n in false.items() for _ in range(n)])


def test_a_judge_that_always_says_real_is_caught_by_the_false_set() -> None:
    """95% agreement on a set that is 95% real can still be a judge that never says false_positive."""
    res = judge_eval.score(_rows({"real": 40}, {"real": 40}))
    assert res["known_real"]["rate"] == 1.0
    assert res["known_false"]["rate"] == 0.0 and res["known_false"]["ci95"][1] < 0.1


def test_unclear_counts_as_wrong_and_a_failed_call_is_left_out() -> None:
    res = judge_eval.score(_rows({"real": 30, "unclear": 10, "": 5}, {"false_positive": 35}))
    r = res["known_real"]
    assert (r["n"], r["right"], r["failed"], r["rate"]) == (40, 30, 5, 0.75)
    assert r["verdicts"] == {"real": 30, "false_positive": 0, "unclear": 10}


def test_below_the_minimum_a_set_is_insufficient_with_no_interval() -> None:
    res = judge_eval.score(_rows({"real": judge_eval.MIN_PER_SET - 1}, {"false_positive": judge_eval.MIN_PER_SET}))
    assert res["known_real"]["status"] == "insufficient"
    assert res["known_real"]["rate"] is None and res["known_real"]["ci95"] is None
    assert res["known_false"]["status"] == "measured"
    assert "insufficient" in judge_eval.markdown(res, "m")


def test_verdict_reads_f1_only_and_a_failed_judgement_is_empty() -> None:
    assert judge_eval.verdict({"findings": [{"id": "F1", "verdict": "false_positive"}]}) == "false_positive"
    assert judge_eval.verdict({"findings": [{"id": "F2", "verdict": "real"}]}) == ""
    assert judge_eval.verdict({"findings": [{"id": "F1", "verdict": "maybe"}]}) == ""
    assert judge_eval.verdict(None) == ""


def _git(cwd: Path, *args: str, when: str = "") -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    if when:
        env |= {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def _mirror(tmp_path: Path) -> tuple[Path, str, str]:
    m = tmp_path / "mirror"
    m.mkdir()
    _git(m, "init", "-q", "-b", "dev")
    (m / "a.py").write_text("x = 1\n")
    _git(m, "add", ".")
    _git(m, "commit", "-qm", "one", when="2026-12-01T00:00:00+00:00")
    first = _git(m, "rev-parse", "HEAD")
    (m / "a.py").write_text("x = 2\n")
    _git(m, "commit", "-qam", "two", when="2026-12-03T00:00:00+00:00")
    return m, first, _git(m, "rev-parse", "HEAD")


def _pack(out: Path, pid: str, mirror: Path, *, source: str = "llm", status: str = "wontfix",
          file: str = "a.py") -> None:
    p = _mk_pack(pid, repo="r", severity="MEDIUM", status=status)
    p = dataclasses.replace(p, repo={"name": "r", "path": str(mirror), "base_branch": "dev"},
                            location={**p.location, "file_path": str(mirror / file), "line": 1},
                            provenance={"source": source})
    write_pack(p, out)


def _feedback(out: Path, pid: str, *rows: tuple[str, str]) -> None:
    d = out / "pack_feedback"
    d.mkdir(exist_ok=True)
    (d / f"{pid}.jsonl").write_text("".join(
        json.dumps({"pack_id": pid, "category": c, "message": m, "at": "2026-12-02T00:00:00+00:00"}) + "\n"
        for c, m in rows))


def test_known_false_takes_llm_packs_last_called_false_at_dev_when_the_agent_said_so(tmp_path: Path) -> None:
    out = tmp_path / "out"
    m, first, _ = _mirror(tmp_path)
    _pack(out, "pack-r-good", m)
    _feedback(out, "pack-r-good", ("false_positive", REASON))
    _pack(out, "pack-r-semgrep", m, source="semgrep")
    _feedback(out, "pack-r-semgrep", ("false_positive", REASON))
    _pack(out, "pack-r-resolved", m, status="resolved")
    _feedback(out, "pack-r-resolved", ("false_positive", REASON))
    _pack(out, "pack-r-terse", m)
    _feedback(out, "pack-r-terse", ("false_positive", "wrong, fine"))
    _pack(out, "pack-r-changed", m)
    _feedback(out, "pack-r-changed", ("false_positive", REASON), ("other", "on second look it may be real after all"))
    _pack(out, "pack-r-readme", m, file="README.md")
    _feedback(out, "pack-r-readme", ("false_positive", REASON))

    got, skipped = judge_eval.known_false(out, {"r": m})
    assert [k.pack for k in got] == ["pack-r-good"]
    assert got[0].base_sha == first and got[0].rel_path == "a.py"  # the code the agent read, not today's
    assert skipped == {"resolved since": 1, "no reason given": 1, "not a scanned source file": 1}


def test_dev_at_refuses_an_option_shaped_branch_or_a_bad_time(tmp_path: Path) -> None:
    m, _, second = _mirror(tmp_path)
    assert judge_eval.dev_at(m, "dev", "2026-12-04T00:00:00+00:00") == second
    assert judge_eval.dev_at(m, "-dev", "2026-12-04T00:00:00+00:00") is None
    assert judge_eval.dev_at(m, "dev", "--all") is None


def _script(monkeypatch):
    spec = importlib.util.spec_from_file_location("judge_eval_script", ROOT / "scripts" / "judge_eval.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def test_dry_run_prints_the_price_and_calls_nothing(tmp_path: Path, monkeypatch, capsys) -> None:
    """Without --yes (or with --dry-run) the run stops after the price and no client is made."""
    import anthropic

    from auditor.contracts import CodeUnit

    mod = _script(monkeypatch)
    unit = CodeUnit(id="u1", repo="r", file_path=str(tmp_path / "a.py"), language="python", symbol="f", kind="function",
                    start_line=1, end_line=2, raw_text="def f():\n    return 1\n", ast_features={})
    known = judge_eval.Known(pack="p1", repo="r", severity="MEDIUM", title="t", description="d", rel_path="a.py",
                             line=1, symbol="f", base_sha="0" * 40)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod.prompt_retention, "eligible", lambda *a, **k: [known])
    monkeypatch.setattr(mod.prompt_retention, "sample", lambda c, *a, **k: ([(x, unit) for x in c], {}))
    monkeypatch.setattr(mod.judge_eval, "known_false", lambda *a, **k: ([known], {}))
    monkeypatch.setattr(mod, "build_repo_briefing", lambda *a, **k: "")
    monkeypatch.setattr(mod, "resolve_repo_path", lambda r: tmp_path)

    def no_client(*a, **k):
        raise AssertionError("a model client was made")

    monkeypatch.setattr(anthropic, "Anthropic", no_client)
    monkeypatch.setattr(mod, "load_ecosystem_config",
                        lambda: type("E", (), {"repos": [type("R", (), {"name": "r", "enabled": True})()]})())
    for argv in (["--dry-run"], [], ["--dry-run", "--yes"]):
        monkeypatch.setattr(sys, "argv", ["judge_eval.py", *argv])
        assert mod.main() == 0
        assert "rough cost $" in capsys.readouterr().out


def test_exclude_leaves_out_an_earlier_samples_packs(tmp_path: Path, monkeypatch, capsys) -> None:
    """A held-out run draws from neither pool's earlier cases."""
    mod = _script(monkeypatch)
    seen: dict[str, list[str]] = {}
    a = judge_eval.Known(pack="p-seen", repo="r", severity="MEDIUM", title="t", description="d", rel_path="a.py",
                         line=1, symbol="f", base_sha="0" * 40)
    b = dataclasses.replace(a, pack="p-new")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "load_ecosystem_config", lambda: type("E", (), {"repos": []})())
    monkeypatch.setattr(mod.prompt_retention, "eligible", lambda *a_, **k: [a, b])
    monkeypatch.setattr(mod.judge_eval, "known_false", lambda *a_, **k: ([a, b], {}))

    def sample(c, *a_, **k):
        seen.setdefault("calls", []).append([x.pack for x in c])
        return [], {}

    monkeypatch.setattr(mod.prompt_retention, "sample", sample)
    prior = tmp_path / "sample.json"
    prior.write_text(json.dumps([{"set": "real", "pack": "p-seen"}]))
    monkeypatch.setattr(sys, "argv", ["judge_eval.py", "--dry-run", "--exclude", str(prior)])
    assert mod.main() == 1  # nothing sampled by the fake; what matters is what it was offered
    assert seen["calls"] == [["p-new"], ["p-new"]]


def test_nothing_that_resolves_closes_or_measures_packs_reads_it() -> None:
    root = ROOT / "auditor"
    for mod in ("evidence", "validator", "class_packs", "pack_gc", "revalidate", "agent_pack", "trust_eval",
                "trust_metrics", "autonomy", "extraction", "structure_packs", "outcome_causes", "harness_changes",
                "pack_classes", "repro_fidelity", "audit_api", "work", "mcp_server", "prompt_gate"):
        src = (root / f"{mod}.py").read_text(encoding="utf-8")
        assert "judge_eval" not in src, f"{mod}.py reads the judge check: it is a report, never evidence"
