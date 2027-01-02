"""Reliability gates (#63) and the seeded-defect eval of the evidence bar."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import eval_seeded, trust_eval, validator
from auditor.trust_eval import build_gates, gates_exit, metrics_exit
from tests.toy_env import toy_python

NOW = datetime.now(UTC)


def by_id(gates) -> dict:
    return {g.id: g for g in gates}


def trust(**kw) -> dict:
    base = {
        "false_resolve": {"by_evidence": {"repro": 18, "tests": 4, "waiver": 2}, "lint_only_since_bar": 1,
                          "direct": {"days": 14, "resolutions": 24, "overrides": 1, "manual": 0}},
        "recurrence": {"rate": 0.02, "observed": 900, "recent": {"days": 14, "rate": 0.02, "observed": 120}},
        "agent_prs": {"mature_rate": 0.0, "mature": 25},
        "scan_persistence": {"rate": 0.91, "findings": 3000},
        "gc": {"rate": 0.05, "closed": 40},
    }
    base.update(kw)
    return base


def seeded(fix=(True,) * 5, control=(False,) * 5, age_days=1) -> dict:
    at = (NOW - timedelta(days=age_days)).isoformat()
    return {"at": at, "scenarios": [{"case": "fix", "detected": d} for d in fix]
            + [{"case": "control", "detected": d} for d in control]}


# ── gates ────────────────────────────────────────────────────────────────────

def guard_seeded(per_guard=((True, True),), age_days=1, proof="proven") -> dict:
    """A guard_seeded.json with one guard per entry; each bool is one valid seed (caught or missed)."""
    at = (NOW - timedelta(days=age_days)).isoformat()
    return {"at": at, "guards": [
        {"pack": f"pack-class-g{i}", "repo": "r", "proof_status": proof, "status": "ok",
         "seeds": [{"seed": f"s{j}", "status": "caught" if c else "missed"} for j, c in enumerate(seeds)]}
        for i, seeds in enumerate(per_guard)]}


def test_all_built_gates_pass_on_good_numbers() -> None:
    g = by_id(build_gates(trust(), seeded(), None, {"n": 12, "held": 12, "rate": 1.0}, {"n": 6, "ok": 6, "rate": 1.0},
                          {"n": 2, "fired": 2, "rate": 1.0, "rules": []}, guard_seeded(), {"n": 20, "rate": 0.85},
                          {"status": "pass", "medium_known": 25},
                          {"generated_at": datetime.now(UTC).isoformat(), "identity": {"rate": 0.97, "real": 4000}}))
    live = {k: v.status for k, v in g.items() if v.status != "pending" and not k.startswith("classes.")
            and k not in ("guards.dodge_recall", "guards.fix_silence")}  # no variants in this eval (#155)
    assert set(live.values()) == {"pass"}, live
    assert g["evidence.lint_only"].value == pytest.approx(1 / 24)
    assert not [k for k, v in g.items() if v.status == "pending"]  # every gate is built
    assert g["classes.precision"].status == "insufficient"  # no gold set in tests


def test_failing_and_insufficient() -> None:
    g = by_id(build_gates(trust(recurrence={"rate": 0.01, "observed": 900, "recent": {"rate": 0.2, "observed": 120}},
                                scan_persistence={"rate": 0.95, "findings": 10}), seeded(fix=(True, False) * 3)))
    assert g["trust.regressed"].status == "fail"
    assert g["scan.persistence"].status == "insufficient"  # good value, too few findings
    assert g["evidence.seeded_recall"].status == "fail" and g["evidence.seeded_recall"].value == 0.5


def test_one_false_proof_fails_the_control_gate() -> None:
    g = by_id(build_gates(trust(), seeded(control=(False, False, False, False, True))))
    assert g["evidence.seeded_false_proof"].status == "fail"


def test_stale_or_missing_seeded_eval_is_insufficient() -> None:
    g = by_id(build_gates(trust(), seeded(age_days=20)))
    assert g["evidence.seeded_recall"].status == "insufficient" and "days old" in g["evidence.seeded_recall"].note
    g = by_id(build_gates(None, None))
    assert {v.status for v in g.values()} <= {"insufficient", "pending"}  # nothing passes on no data


def test_gates_exit_needs_two_green_weeks() -> None:
    green = {"a": "pass", "b": "pass", "c": "pending"}
    red = {"a": "pass", "b": "fail"}
    wk = lambda d: (NOW - timedelta(days=d)).isoformat()  # 7 days back is always the previous ISO week
    assert gates_exit([{"at": wk(7), "statuses": green}, {"at": wk(0), "statuses": green}])["met"]
    assert not gates_exit([{"at": wk(0), "statuses": green}])["met"]
    assert not gates_exit([{"at": wk(7), "statuses": green}, {"at": wk(0), "statuses": red}])["met"]
    insufficient = {"a": "pass", "b": "insufficient"}
    assert not gates_exit([{"at": wk(7), "statuses": insufficient}, {"at": wk(0), "statuses": green}])["met"]
    assert not gates_exit([{"at": wk(7), "statuses": {"x": "pending"}}, {"at": wk(0), "statuses": {"x": "pending"}}])["met"]


def test_an_informational_gate_never_blocks_the_exit() -> None:
    wk = lambda d: (NOW - timedelta(days=d)).isoformat()
    for lifecycle in ("insufficient", "fail"):
        row = {"a": "pass", "class_packs.lifecycle": lifecycle}
        assert gates_exit([{"at": wk(7), "statuses": row}, {"at": wk(0), "statuses": row}])["met"]
    # informational gates alone don't make a green week
    only = {"class_packs.lifecycle": "pass"}
    assert not gates_exit([{"at": wk(7), "statuses": only}, {"at": wk(0), "statuses": only}])["met"]


def test_evaluate_marks_informational_gates_and_keeps_them_out_of_the_counts(tmp_path: Path) -> None:
    r = trust_eval.evaluate(tmp_path, record=False)
    g = {x["id"]: x for x in r["gates"]}["class_packs.lifecycle"]
    assert g["informational"] is True and "seeded recall" in g["note"] and g["status"] == "insufficient"
    assert r["summary"]["informational"] == len(trust_eval.INFORMATIONAL) == 7
    assert r["summary"]["insufficient"] == sum(1 for x in r["gates"]
                                               if x["status"] == "insufficient" and not x["informational"])


def test_the_last_evaluation_of_a_week_wins() -> None:
    green = {"a": "pass", "b": "pass"}
    red = {"a": "pass", "b": "fail"}
    monday = datetime.combine(NOW.date() - timedelta(days=NOW.isocalendar()[2] - 1), datetime.min.time(), UTC)
    prior = {"at": (monday - timedelta(days=6)).isoformat(), "statuses": green}
    early, late = (monday + timedelta(hours=1)).isoformat(), (monday + timedelta(hours=2)).isoformat()
    # both evaluations fall in the current ISO week; only the later one counts
    assert not gates_exit([prior, {"at": early, "statuses": green}, {"at": late, "statuses": red}])["met"]
    assert gates_exit([prior, {"at": early, "statuses": red}, {"at": late, "statuses": green}])["met"]


def test_gates_exit_needs_consecutive_recent_weeks() -> None:
    green = {"a": "pass"}
    wk = lambda d: (NOW - timedelta(days=d)).isoformat()
    # green, then ten weeks with no evaluation, then green: the missing weeks are not green
    assert not gates_exit([{"at": wk(77), "statuses": green}, {"at": wk(0), "statuses": green}])["met"]
    # two adjacent green weeks long ago and nothing since: stale evidence
    assert not gates_exit([{"at": wk(70), "statuses": green}, {"at": wk(63), "statuses": green}])["met"]
    # last week and the week before still count before this week's first run
    assert gates_exit([{"at": wk(14), "statuses": green}, {"at": wk(7), "statuses": green}])["met"]


def test_metrics_exit_over_four_weeks() -> None:
    def rows(fr: list[float], persist: list[float]) -> list[dict]:
        return [{"at": (NOW - timedelta(weeks=3 - i)).isoformat(), "false_resolve_rate": f, "scan_persistence": p}
                for i, (f, p) in enumerate(zip(fr, persist, strict=True))]
    assert metrics_exit(rows([0.8, 0.5, 0.2, 0.05], [0.9, 0.9, 0.91, 0.9]))["met"]
    worse = metrics_exit(rows([0.05, 0.05, 0.1, 0.2], [0.9, 0.9, 0.9, 0.9]))
    assert not worse["met"] and worse["worse"][0]["metric"] == "false_resolve_rate"
    assert not metrics_exit(rows([0.9, 0.9, 0.9, 0.85], [0.9, 0.9, 0.9, 0.80]))["met"]  # persistence dropped
    assert metrics_exit(rows([0.8, 0.5, 0.2, 0.05], [0.9] * 4)[:3])["note"] == "3 of 4 weekly snapshots"
    # a regression that recovers before the last snapshot still fails: the whole window counts
    mid = metrics_exit(rows([0.1, 0.3, 0.1, 0.1], [0.9, 0.9, 0.8, 0.9]))
    assert not mid["met"] and {w["metric"] for w in mid["worse"]} == {"false_resolve_rate", "scan_persistence"}
    assert metrics_exit(rows([0.1, 0.11, 0.12, 0.1], [0.9, 0.89, 0.88, 0.9]))["met"]  # within slack


def test_evaluate_writes_report_and_history(tmp_path: Path) -> None:
    (tmp_path / "trust.json").write_text(json.dumps(trust()))
    (tmp_path / trust_eval.SEEDED_NAME).write_text(json.dumps(seeded()))
    r1 = trust_eval.evaluate(tmp_path)
    trust_eval.evaluate(tmp_path)
    assert r1["summary"]["fail"] == 0 and r1["summary"]["pending"] == 0
    assert {g["id"]: g["status"] for g in r1["gates"]}["arch.contracts"] == "pass"  # the checked-in rules
    assert r1["exit"]["met"] is False  # insufficient gates and no four-week history
    assert len((tmp_path / trust_eval.HISTORY_NAME).read_text().splitlines()) == 2
    assert json.loads((tmp_path / trust_eval.REPORT_NAME).read_text())["at"]
    trust_eval.evaluate(tmp_path, record=False)
    assert len((tmp_path / trust_eval.HISTORY_NAME).read_text().splitlines()) == 2


def test_evaluate_does_not_update_report_when_history_append_fails(tmp_path: Path) -> None:
    report_path = tmp_path / trust_eval.REPORT_NAME
    report_path.write_text(json.dumps({"at": "previous"}))
    (tmp_path / trust_eval.HISTORY_NAME).mkdir()  # unwritable as a file, regardless of uid
    with pytest.raises(OSError):
        trust_eval.evaluate(tmp_path)
    assert json.loads(report_path.read_text()) == {"at": "previous"}


def test_evaluate_appends_history_before_atomically_replacing_report(tmp_path: Path, monkeypatch) -> None:
    report_path = tmp_path / trust_eval.REPORT_NAME
    history_path = tmp_path / trust_eval.HISTORY_NAME
    real_replace = os.replace
    history_at_replace: list[list[str]] = []

    def tracking_replace(src, dst):
        if Path(dst) == report_path:
            rows = [json.loads(line)["at"] for line in history_path.read_text(encoding="utf-8").splitlines()]
            history_at_replace.append(rows)
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", tracking_replace)
    rep = trust_eval.evaluate(tmp_path)
    assert history_at_replace == [[rep["at"]]]
    assert json.loads(report_path.read_text())["at"] == rep["at"]
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_a_history_row_cut_short_by_a_crash_does_not_swallow_the_next_row(tmp_path: Path) -> None:
    history_path = tmp_path / trust_eval.HISTORY_NAME
    history_path.write_text('{"at": "2026-11-01T00:00:00+00:00", "statuses": {"a": "pass"}}\n{"at": "2026-11-0')
    rep = trust_eval.evaluate(tmp_path)
    assert [r["at"] for r in trust_eval._read_jsonl(history_path)] == ["2026-11-01T00:00:00+00:00", rep["at"]]


def test_evaluate_quietly_refreshes_a_week_old_seeded_eval(tmp_path: Path, monkeypatch) -> None:
    calls = []
    (tmp_path / trust_eval.SEEDED_NAME).write_text(json.dumps(seeded(age_days=1)))
    (tmp_path / trust_eval.GUARD_SEEDED_NAME).write_text(json.dumps(guard_seeded(age_days=1)))
    guard_calls = []
    quietly = lambda: trust_eval.evaluate_quietly(tmp_path, seeded_runner=lambda out: calls.append(out),
                                                  guard_runner=lambda out: guard_calls.append(out))
    quietly()
    assert calls == [] and guard_calls == []
    (tmp_path / trust_eval.SEEDED_NAME).write_text(json.dumps(seeded(age_days=9)))
    quietly()
    assert len(calls) == 1 and guard_calls == []
    (tmp_path / trust_eval.GUARD_SEEDED_NAME).write_text(json.dumps(guard_seeded(age_days=9)))
    quietly()
    assert len(guard_calls) == 1
    monkeypatch.setenv("AI_AUDIT_TRUST_EVAL", "0")
    assert "skipped" in trust_eval.evaluate_quietly(tmp_path)


def test_api_serves_the_eval(tmp_path: Path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from auditor.audit_api import app

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    client = TestClient(app)
    assert client.get("/audit/trust/eval.json").status_code == 404
    trust_eval.evaluate(tmp_path)
    assert client.get("/audit/trust/eval.json").json()["gates"]


# ── seeded defects ───────────────────────────────────────────────────────────

SRC = '''def clamp(x, lo, hi):
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x


def is_even(n):
    return n % 2 == 0


def both(a, b):
    return a and b
'''


def test_mutants_flip_one_operator_each() -> None:
    ms = dict(eval_seeded.mutants(SRC, "clamp"))
    assert set(ms) == {"clamp L2: Lt → GtE", "clamp L4: Gt → LtE"}
    assert "if x >= lo:" in ms["clamp L2: Lt → GtE"] and "if x > hi:" in ms["clamp L2: Lt → GtE"]
    assert "return a or b" in dict(eval_seeded.mutants(SRC, "both"))["both L14: And → Or"]
    assert eval_seeded.mutants(SRC, "missing") == [] and eval_seeded.mutants("def (", "x") == []
    for _desc, src in eval_seeded.mutants(SRC, "is_even"):
        compile(src, "m", "exec")  # every mutant still parses


def test_targets_resolve_from_imports(tmp_path: Path) -> None:
    (tmp_path / "src/pkg").mkdir(parents=True)
    (tmp_path / "src/pkg/calc.py").write_text(SRC)
    (tmp_path / "tests").mkdir()
    t = tmp_path / "tests/test_calc.py"
    t.write_text("from pkg.calc import clamp, is_even, NOT_A_FUNC\nimport os\n")
    assert sorted(fn for _m, fn in eval_seeded.targets(tmp_path, t)) == ["clamp", "is_even"]


def test_import_path_follows_the_src_layout_and_packages(tmp_path: Path) -> None:
    for rel in ("src/pkg/calc.py", "src/pkg/__init__.py", "tools/run.py", "bad-name/x.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    assert eval_seeded.import_path(tmp_path, tmp_path / "src/pkg/calc.py") == "pkg.calc"
    assert eval_seeded.import_path(tmp_path, tmp_path / "src/pkg/__init__.py") == "pkg"
    assert eval_seeded.import_path(tmp_path, tmp_path / "tools/run.py") == "tools.run"
    assert eval_seeded.import_path(tmp_path, tmp_path / "bad-name/x.py") is None


def test_new_api_probe_adds_a_function_the_test_reaches_from_its_body() -> None:
    name, module, test = eval_seeded.new_api_probe(SRC, "pkg.calc", "salt")
    assert name.startswith("_seeded_probe_") and name not in SRC
    assert module.startswith(SRC.rstrip("\n")) and f"def {name}():" in module
    compile(module, "m", "exec")
    assert test.startswith("def test_seeded_probe():\n") and f"from pkg.calc import {name}" in test
    assert eval_seeded.new_api_probe(SRC, "pkg.calc", "salt")[0] == name != eval_seeded.new_api_probe(SRC, "p", "x")[0]


def _git(cwd: Path, *a: str) -> None:
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=cwd, check=True, capture_output=True)


def test_seeded_run_end_to_end(tmp_path: Path, monkeypatch) -> None:
    """A real mirror with a real test: the bar proves the fix and rejects the cosmetic control."""
    monkeypatch.setattr(validator, "ensure_test_venv", lambda root, cache, extra=None: (toy_python(), ""))
    repo = tmp_path / "mirror" / "calc"
    (repo / "src/pkg").mkdir(parents=True)
    (repo / "src/pkg/__init__.py").write_text("")
    (repo / "src/pkg/calc.py").write_text(SRC)
    (repo / "requirements.txt").write_text("")
    (repo / "tests").mkdir()
    (repo / "tests/test_calc.py").write_text(
        "from pkg.calc import clamp\n\ndef test_low():\n    assert clamp(-5, 0, 10) == 0\n\n"
        "def test_high():\n    assert clamp(50, 0, 10) == 10\n\ndef test_mid():\n    assert clamp(5, 0, 10) == 5\n")
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text(f"mirrors:\n  - name: calc\n    path: {repo}\n")
    out = tmp_path / "reports"
    out.mkdir()
    r = eval_seeded.run(out, mirrors_path=mirrors, seed="fixed")
    assert r["fix"] == {"n": 1, "detected": 1}, r["scenarios"]
    assert r["control"] == {"n": 3, "wrongly_accepted": 0, "by_variant": {
        "cosmetic": {"n": 1, "wrongly_accepted": 0}, "new_api": {"n": 1, "wrongly_accepted": 0},
        "new_api_kw": {"n": 1, "wrongly_accepted": 0}}}, r["scenarios"]
    probe = next(s for s in r["scenarios"] if s["variant"] == "new_api")
    # the probe test passes patched and fails on dev, so only the new-API rule keeps it from resolving
    assert probe["status"] == "unverified" and probe["test"] == "tests/test_seeded_probe.py" and probe["repro"] == []
    # #283: the keyword is a name the module already uses, so only judging it on its owner stops it
    kw = next(s for s in r["scenarios"] if s["variant"] == "new_api_kw")
    assert kw["status"] == "unverified" and kw["test"] == "tests/test_seeded_kw_probe.py" and kw["repro"] == []
    fix = next(s for s in r["scenarios"] if s["case"] == "fix")
    assert fix["status"] == "resolved" and fix["kind"] == "repro" and set(fix["repro"]) & set(fix["killed"])
    assert (out / eval_seeded.SEEDED_NAME).exists()
    g = by_id(build_gates(trust(), json.loads((out / eval_seeded.SEEDED_NAME).read_text())))
    assert g["evidence.seeded_recall"].value == 1.0 and g["evidence.seeded_recall"].status == "insufficient"  # n=1 < 5


def test_the_keyword_probe_uses_a_name_dev_already_has() -> None:
    kw, dev, patched, test = eval_seeded.new_api_kw_probe(SRC, "pkg.calc", "s")
    assert re.search(rf"\b{re.escape(kw)}\b", SRC) and re.search(rf"\b{re.escape(kw)}=1\b", test)
    assert f"({kw}=None)" in patched and f"({kw}=None)" not in dev


def test_evidence_gates_judge_the_rolling_window_when_the_report_has_one() -> None:
    fr = {"by_evidence": {"repro": 10, "waiver": 90}, "lint_only_since_bar": 80,
          "window": {"days": 14, "resolutions": 40, "lint_only": 1, "waived": 4}}
    g = by_id(build_gates(trust(false_resolve=fr), seeded()))
    assert g["evidence.lint_only"].value == pytest.approx(1 / 40) and g["evidence.lint_only"].n == 40
    assert g["evidence.waiver_rate"].value == pytest.approx(4 / 40)
    assert "last 14 days" in g["evidence.lint_only"].description


def test_read_jsonl_skips_undecodable_bytes_and_non_object_lines(tmp_path: Path) -> None:
    p = tmp_path / "h.jsonl"
    p.write_bytes(b'{"a": 1}\n\xff\xfe garbage\n1\n"x"\nnull\n[1]\n{"b": 2}\n')
    assert trust_eval._read_jsonl(p) == [{"a": 1}, {"b": 2}]


def test_seeded_run_creates_a_missing_output_dir(tmp_path: Path) -> None:
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors: []\n")
    out = tmp_path / "fresh" / "reports"
    r = eval_seeded.run(out, mirrors_path=mirrors, seed="fixed")
    assert json.loads((out / eval_seeded.SEEDED_NAME).read_text())["seed"] == r["seed"] == "fixed"


def test_kill_restores_the_module_byte_for_byte(tmp_path: Path, monkeypatch) -> None:
    import random

    from auditor import evidence

    mod = tmp_path / "calc.py"
    raw = SRC.replace("\n", "\r\n").encode()
    mod.write_bytes(raw)
    seen: list[bytes] = []

    def fake_pytest(root, python, files, timeout_s):
        seen.append(mod.read_bytes())
        return {"t::a": "failed" if len(seen) > 1 else "passed"}, ""

    monkeypatch.setattr(evidence, "_pytest", fake_pytest)
    hit = eval_seeded._kill(tmp_path, tmp_path, mod, "clamp", "t.py", Path(sys.executable), 5, tmp_path,
                            random.Random(0))
    assert hit is not None and hit[2] == ["t::a"] and seen[1] != raw
    assert mod.read_bytes() == raw


def test_arch_contracts_gate_is_measured_and_cannot_pass_on_no_rules() -> None:
    one_dead = {"n": 2, "fired": 1, "rate": 0.5, "rules": [{"rule": "a", "fired": True},
                                                           {"rule": "use_x", "fired": False}]}
    g = by_id(build_gates(trust(), seeded(), arch_contracts=one_dead))["arch.contracts"]
    assert g.status == "fail" and "use_x" in g.note
    assert by_id(build_gates(trust(), seeded(), arch_contracts={"n": 0, "fired": 0, "rate": None, "rules": []})
                 )["arch.contracts"].status == "insufficient"
    assert by_id(build_gates(trust(), seeded()))["arch.contracts"].status == "insufficient"


def test_arch_contracts_eval_reads_the_real_rules_and_reports_a_broken_file(tmp_path: Path) -> None:
    rep = trust_eval.arch_contracts_eval()  # config/architecture_rules.yaml
    assert rep["n"] >= 2 and rep["rate"] == 1.0, rep
    bad = tmp_path / "rules.yaml"
    bad.write_text("rules:\n  - name: r\n    forbid:\n      - from_roles: [gateway]\n        to_roles: [database]\n")
    rep = trust_eval.arch_contracts_eval(bad)
    assert rep["n"] == 0 and rep["rate"] is None and "gateway" in rep["error"]
    gate = by_id(build_gates(trust(), seeded(), arch_contracts=rep))["arch.contracts"]
    assert gate.status == "insufficient" and "gateway" in gate.note


@pytest.mark.parametrize("text", ["rules: [", "\trules: []\n", "- a rule\n", "just words\n"])
def test_a_rules_file_that_does_not_parse_leaves_the_gate_insufficient(tmp_path: Path, text: str) -> None:
    """pack-ai-code-auditor-8c5709d172: a YAML error or a file that isn't a mapping ended the whole evaluation."""
    bad = tmp_path / "rules.yaml"
    bad.write_text(text)
    rep = trust_eval.arch_contracts_eval(bad)
    assert rep["n"] == 0 and rep["rules"] == [] and rep["error"]
    assert by_id(build_gates(trust(), seeded(), arch_contracts=rep))["arch.contracts"].status == "insufficient"


# ── #271: confidence bounds on gate rates ──

def test_zero_of_n_is_bounded_by_the_rule_of_three():
    from auditor import binomial

    for n in (6, 20, 59, 300):
        lo, hi = binomial.interval(0, n)
        assert lo == 0.0
        assert abs(hi - (1 - 0.05 ** (1 / n))) < 1e-9  # exact for 0 of n
        assert hi < 3.0 / n  # the rule of three is the large-n limit, from above
        assert n < 20 or hi > 2.7 / n  # and close to it once n is not tiny
    assert binomial.interval(0, 300)[1] < 0.01  # 300 clean runs: about a 1% bound


def test_known_clopper_pearson_bounds():
    from auditor import binomial

    # Reference values for the two-sided 95% exact interval (each side one-sided at 97.5%).
    for k, n, lo, hi in ((5, 20, 0.0866, 0.4910), (1, 10, 0.0025, 0.4450), (0, 10, 0.0, 0.3085),
                         (10, 10, 0.6915, 1.0), (50, 100, 0.3983, 0.6017)):
        got = binomial.interval(k, n, conf=0.975)
        assert abs(got[0] - lo) < 5e-4 and abs(got[1] - hi) < 5e-4, (k, n, got)


def test_a_bound_holds_the_binomial_tail_it_claims():
    from math import comb

    from auditor import binomial

    for k, n in ((3, 20), (0, 7), (40, 500), (499, 500)):
        lo, hi = binomial.interval(k, n)
        if k < n:  # P(X <= k | p = hi) is 5%
            assert abs(sum(comb(n, i) * hi ** i * (1 - hi) ** (n - i) for i in range(k + 1)) - 0.05) < 1e-6
        if k > 0:  # P(X >= k | p = lo) is 5%
            assert abs(sum(comb(n, i) * lo ** i * (1 - lo) ** (n - i) for i in range(k, n + 1)) - 0.05) < 1e-6


def test_the_sample_that_brings_a_perfect_gates_bound_under_five_percent():
    from auditor import binomial

    assert binomial.n_to_bound(0) == 59  # 1 - 0.05**(1/59) < 5% <= 1 - 0.05**(1/58)
    for bad in (0, 1, 3):
        n = binomial.n_to_bound(bad)
        assert binomial.interval(bad, n)[1] < 0.05 <= binomial.interval(bad, n - 1)[1]


def test_every_rate_gate_shows_its_interval_and_perfect_gates_their_bound():
    gates = by_id(build_gates(trust(), seeded(), prompt_promotion={"status": "pass", "medium_known": 25}))
    measured = [g for g in gates.values() if g.value is not None and g.n and g.rate]
    assert measured
    for g in measured:
        lo, hi = g.interval
        assert lo <= g.value <= hi
    fp = gates["evidence.seeded_false_proof"]
    assert fp.value == 0.0 and fp.interval[1] > 0.3  # 0 of a handful bounds little
    assert "n >= 59 with no more failures" in fp.bound_note
    assert gates["evidence.seeded_recall"].bound_note  # a >= 100% gate reports its miss bound
    assert not gates["evidence.lint_only"].bound_note  # a 5% threshold isn't zero-tolerance
    assert gates["prompts.promotion"].interval is None  # a verdict, not a rate


def test_a_census_of_every_rule_has_no_interval():
    g = by_id(build_gates(trust(), seeded(), rules_fixtures={"n": 6, "ok": 6, "rate": 1.0},
                          arch_contracts={"n": 2, "fired": 2, "rate": 1.0, "rules": []}))
    for gid in ("rules.fixtures", "arch.contracts"):
        assert g[gid].status == "pass" and g[gid].interval is None and not g[gid].bound_note


def test_bounds_never_change_a_gates_status():
    g = trust_eval.Gate("x", "c", 1, "d", "<=", 0.0, 5).judge(0.0, 6)
    assert g.status == "pass" and g.interval[1] > 0.05


def test_nan_value_is_insufficient_not_fail():
    g = trust_eval.Gate("x", "c", 1, "d", ">=", 0.9, 5).judge(float("nan"), 10)
    assert g.status == "insufficient"


@pytest.mark.parametrize("op", ["<", "=>", " <=", "=="])
def test_an_unknown_gate_operator_is_refused_not_read_as_at_least(op: str) -> None:
    with pytest.raises(ValueError, match="op must be"):
        trust_eval.Gate("x", "c", 1, "d", op, 0.05, 5)


def test_regressed_counts_the_same_defect_only_from_a_fresh_measured_share(tmp_path: Path) -> None:
    """trust.regressed is the matcher's rate times its hand-measured same-defect share (#724), only from a sample of
    at least REGRESSED_SHARE_MIN_N labelled counted pairs no older than REGRESSED_SHARE_MAX_AGE_DAYS; else the raw
    rate, with the reason."""
    import json as _json

    from auditor import recurrence_labels as rl

    trust = {"recurrence": {"rate": 0.01, "observed": 9000, "recent": {"days": 14, "rate": 0.06, "observed": 1000}}}

    def gate(share):
        return {g.id: g for g in trust_eval.build_gates(trust, None, regressed_share=share)}["trust.regressed"]

    g = gate({"share": 0.62, "ci95": [0.48, 0.74], "n": 50, "at": "2026-12-12"})
    assert g.value == 0.0372 and g.status == "pass" and "x 62% the same defect" in g.note
    g = gate({"why": "not measured"})
    assert g.value == 0.06 and g.status == "fail" and g.note.startswith("not measured")

    now = datetime(2026, 12, 12, tzinfo=UTC)
    assert "not measured" in trust_eval.regressed_share_eval(tmp_path, now=now)["why"]
    items = [{"pair_id": f"o{i}>n{i}", "repo": "r", "matched": True, "same_file": True,
              "resolved": {"pack_id": f"o{i}"}, "later": {"pack_id": f"n{i}"}} for i in range(40)]
    (tmp_path / rl.MATCHED_NAME).write_text(_json.dumps({"generated_at": now.isoformat(), "rate": 0.06,
                                                         "items": items}))
    for i in range(40):
        rl.save_label(f"o{i}>n{i}", "same_issue" if i % 2 else "same_area_other_issue", output_dir=tmp_path,
                      round_="matched")
    got = trust_eval.regressed_share_eval(tmp_path, now=now)
    assert (got["share"], got["n"], got["at"]) == (0.5, 40, "2026-12-12")
    stale = trust_eval.regressed_share_eval(tmp_path, now=now + timedelta(days=61))
    assert "older than 60 days" in stale["why"]


def test_the_regressed_gate_reads_recent_fixes_and_shows_the_slower_rates_beside_them() -> None:
    rec = {"rate": 0.049, "observed": 11622, "recent": {"days": 14, "rate": 0.033, "observed": 2241},
           "recent_30": {"days": 30, "rate": 0.052, "observed": 5764}}
    g = by_id(build_gates(trust(recurrence=rec), None))["trust.regressed"]
    assert (g.value, g.n, g.status) == (0.033, 2241, "pass")
    assert "last 30 days 5.20% matched, all time 4.90% matched" in g.note
    # a week with too few fixes, or a report from before the window, is no pass: the all-time rate never stands in
    for thin in ({**rec, "recent": {"days": 14, "rate": 0.0, "observed": 12}}, {"rate": 0.01, "observed": 11622}):
        assert by_id(build_gates(trust(recurrence=thin), None))["trust.regressed"].status == "insufficient"


@pytest.mark.parametrize("generated_at", [
    "2026-12-12T15:30:00",  # datetime.now().isoformat(), no UTC offset
    "2026-12-12",           # date-only
])
def test_regressed_share_eval_treats_a_naive_generated_at_as_utc(tmp_path: Path, generated_at: str) -> None:
    """A matched queue written without a UTC offset must not crash the age check.

    The queue's generated_at is read by recurrence_labels.load_queue and parsed in regressed_share_eval.
    A naive timestamp used to raise TypeError on subtraction from an aware clock instead of returning the share.
    """
    import json as _json

    from auditor import recurrence_labels as rl

    now = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
    items = [{"pair_id": f"o{i}>n{i}", "repo": "r", "matched": True, "same_file": True,
              "resolved": {"pack_id": f"o{i}"}, "later": {"pack_id": f"n{i}"}} for i in range(40)]
    (tmp_path / rl.MATCHED_NAME).write_text(_json.dumps({"generated_at": generated_at, "rate": 0.06,
                                                         "items": items}))
    for i in range(40):
        rl.save_label(f"o{i}>n{i}", "same_issue" if i % 2 else "same_area_other_issue", output_dir=tmp_path,
                      round_="matched")
    got = trust_eval.regressed_share_eval(tmp_path, now=now)
    assert (got["share"], got["n"], got["at"]) == (0.5, 40, "2026-12-12")
    stale = trust_eval.regressed_share_eval(tmp_path, now=now + timedelta(days=61))
    assert "older than 60 days" in stale["why"]


def test_a_seeded_eval_a_suspension_waits_on_reruns_every_night(tmp_path: Path) -> None:
    """A weekly eval would hold a suspension it caused for up to a week; it should lift within three days."""
    from auditor import suspension

    calls: list[dict] = []
    guard_calls: list[dict] = []
    # the failing report's seed is the sample to re-judge, even after the ISO week turns (a fresh draw proves nothing)
    (tmp_path / trust_eval.SEEDED_NAME).write_text(json.dumps({**seeded(age_days=1), "seed": "2026-W50"}))
    (tmp_path / trust_eval.GUARD_SEEDED_NAME).write_text(json.dumps({**guard_seeded(age_days=1), "seed": "2026-W50"}))
    quietly = lambda: trust_eval.evaluate_quietly(tmp_path, seeded_runner=lambda out, **kw: calls.append(kw),
                                                  guard_runner=lambda out, **kw: guard_calls.append(kw))
    suspension.suspend(reason="a person's own suspension, which names no gate", by="cli", output_dir=tmp_path)
    quietly()
    assert calls == [] and guard_calls == []
    suspension.suspend(reason="", by="auto:evidence.seeded_recall", gates=["evidence.seeded_recall"], output_dir=tmp_path)
    quietly()
    assert calls == [{"seed": "2026-W50"}] and guard_calls == []  # only the eval behind the held gate, on its sample


def test_held_seed_zero_is_preserved_when_a_suspension_waits(tmp_path: Path) -> None:
    """A falsy numeric seed like 0 is still a real seed and must not be dropped when rerunning a held gate."""
    from auditor import suspension

    calls: list[dict] = []
    guard_calls: list[dict] = []
    (tmp_path / trust_eval.SEEDED_NAME).write_text(json.dumps({**seeded(age_days=1), "seed": 0}))
    (tmp_path / trust_eval.GUARD_SEEDED_NAME).write_text(json.dumps({**guard_seeded(age_days=1), "seed": ""}))
    suspension.suspend(reason="", by="auto:evidence.seeded_recall",
                       gates=["evidence.seeded_recall", "guards.seeded_recall"], output_dir=tmp_path)
    trust_eval.evaluate_quietly(tmp_path, seeded_runner=lambda out, **kw: calls.append(kw),
                                guard_runner=lambda out, **kw: guard_calls.append(kw))
    assert calls == [{"seed": "0"}] and guard_calls == [{}]
