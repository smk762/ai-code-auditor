"""scripts/overflow_eval.py: what is written beside a public prompt is as clean as the prompt (no model calls)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor.contracts import CodeUnit
from auditor.public_scope import PublicScope

ROOT = Path(__file__).resolve().parents[1]


def _load(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("overflow_eval_script", ROOT / "scripts" / "overflow_eval.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def test_the_returned_unit_is_scrubbed_and_gated_like_the_prompt(tmp_path: Path, monkeypatch) -> None:
    oe = _load(monkeypatch)
    root = Path("/home/builder/svc")  # nothing is read from it: the scanner and chunker are faked
    body = ("def call_backend(x):\n    # talks to hidden-repo on secret-host, built in /home/builder/svc/app.py\n"
            + "    x = run(x)\n" * 40)
    unit = CodeUnit(id="u1", repo="svc", file_path=f"{root}/app.py", symbol="call_backend", kind="function",
                    language="python", start_line=1, end_line=42, raw_text=body, raw_text_hash="h",
                    ast_features={"imports": ["hidden-repo.client"]})
    monkeypatch.setattr(oe, "ECOSYSTEM_DOC", tmp_path / "missing.md")
    monkeypatch.setattr(oe, "load_ecosystem_config",
                        lambda: SimpleNamespace(repos=[SimpleNamespace(name="svc", enabled=True)]))
    monkeypatch.setattr(oe, "resolve_scan_root", lambda repo: root)
    monkeypatch.setattr(oe, "scan_repo", lambda repo: ["app.py"])
    monkeypatch.setattr(oe, "build_repo_briefing", lambda name, root: "briefing")
    monkeypatch.setattr(oe, "extract_code_units", lambda name, f: [unit])

    class FakeLLM:  # the production prompt quotes the unit's source
        def __init__(self, **kw):
            pass

        def build_prompt(self, u, repo_path):
            return f"review {u.file_path}\n{u.raw_text}"

    monkeypatch.setattr(oe, "LLMClient", FakeLLM)
    scope = PublicScope(visibility=lambda r: "public" if r == "svc" else "private", denylist=["secret-host"],
                        repos=["svc", "hidden-repo"], opted_in=lambda r: True)
    picked, skipped, pool = oe.public_prompts(1, seed=1, risky_share=0.0, scope=scope)
    assert pool == 1 and list(picked) == ["u1"], skipped
    written = json.dumps(picked)
    prompt = picked["u1"]["prompt"]
    for leak in ("hidden-repo", "secret-host", "/home/builder"):
        assert leak not in written, f"{leak!r} reached the output"
        assert leak not in prompt, f"{leak!r} reached the prompt"
    opted_out = PublicScope(visibility=lambda r: "public", denylist=["secret-host"],
                            repos=["svc"], opted_in=lambda r: False)
    gated, gated_skipped, _ = oe.public_prompts(1, seed=1, risky_share=0.0, scope=opted_out)
    assert gated == {} and gated_skipped == {"repo not opted in": 1}
    u = picked["u1"]["unit"]
    assert u["file_path"] == "app.py" and u["raw_text_hash"] == "h" and u["start_line"] == 1
    assert "talks to an external service on an internal host" in u["raw_text"]
    assert oe._unit(u).raw_text == u["raw_text"]  # still a CodeUnit the parser can read


def test_a_unit_whose_own_text_fails_the_gate_is_skipped(tmp_path: Path, monkeypatch) -> None:
    oe = _load(monkeypatch)
    unit = CodeUnit(id="u1", repo="svc", file_path="app.py", symbol="f", kind="function",
                    language="python", start_line=1, end_line=2,
                    raw_text="def f():\n    # owner_ops@corp.example\n    pass\n" * 30)
    monkeypatch.setattr(oe, "ECOSYSTEM_DOC", tmp_path / "missing.md")
    monkeypatch.setattr(oe, "load_ecosystem_config",
                        lambda: SimpleNamespace(repos=[SimpleNamespace(name="svc", enabled=True)]))
    monkeypatch.setattr(oe, "resolve_scan_root", lambda repo: tmp_path)
    monkeypatch.setattr(oe, "scan_repo", lambda repo: ["app.py"])
    monkeypatch.setattr(oe, "build_repo_briefing", lambda name, root: "briefing")
    monkeypatch.setattr(oe, "extract_code_units", lambda name, f: [unit])

    class FakeLLM:  # this prompt leaves the source comment out, so only the unit carries it
        def __init__(self, **kw):
            pass

        def build_prompt(self, u, repo_path):
            return f"review {u.file_path}"

    monkeypatch.setattr(oe, "LLMClient", FakeLLM)
    scope = PublicScope(visibility=lambda r: "public", denylist=["secret-host"], repos=["svc"], opted_in=lambda r: True)
    picked, skipped, _ = oe.public_prompts(1, seed=1, risky_share=0.0, scope=scope)
    assert picked == {}
    assert skipped == {"opsec gate: email address": 1}


def _judge_dir(tmp_path: Path) -> Path:
    unit = {"id": "u", "repo": "svc", "file_path": "app.py", "symbol": "f", "kind": "function",
            "language": "python", "start_line": 1, "end_line": 2, "raw_text": "def f(): pass"}
    out = tmp_path / "run"
    out.mkdir()
    (out / "prompts.json").write_text(json.dumps({u: {"prompt": f"review {u}", "unit": {**unit, "id": u}} for u in ("u1", "u2")}))
    (out / "raw.jsonl").write_text("")
    return out


JUDGED = json.dumps({"findings": [], "missed_issues": []})


def test_a_failed_call_keeps_every_paid_result_and_is_recorded_once(tmp_path: Path, monkeypatch) -> None:
    # pack-ai-code-auditor-46de83e8e7, -5e22d1ac79: one failing baseline or judge call no longer discards the
    # rest, and a call me.call already recorded is not recorded (or budget-checked) a second time
    oe = _load(monkeypatch)
    from auditor.spend_ledger import get_ledger

    out = _judge_dir(tmp_path)
    calls = []

    def call(client, arm, content, max_tokens, schema=None):
        calls.append((arm.name, content))
        if "u1" in content:
            raise RuntimeError("API down")
        get_ledger().record("eval", arm.model, 10, 10, note="me.call")  # what the real me.call records
        return {"text": JUDGED if schema else "[]", "input_tokens": 10, "output_tokens": 10, "cost": 0.01}

    monkeypatch.setattr(oe.me, "call", call)
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda **kw: None))
    assert oe.step_judge(SimpleNamespace(judge=str(out))) == 0
    raw = [json.loads(line) for line in (out / "raw.jsonl").read_text().splitlines()]
    assert [(r["arm"], r["unit"]) for r in raw] == [(oe.BASELINE.name, "u2")]  # u1 left for the next run
    judged = {j["unit"]: j for j in map(json.loads, (out / "judgements.jsonl").read_text().splitlines())}
    assert judged["u2"]["judgement"] == {"findings": [], "missed_issues": []}
    assert judged["u1"]["judgement"] is None and "API down" in judged["u1"]["error"]
    assert len(get_ledger().rows_since(0)) == 2  # u2's baseline and judge, once each

    calls.clear()  # a rerun pays only for what is missing: u2's judgement is reused
    oe.step_judge(SimpleNamespace(judge=str(out)))
    assert [arm for arm, c in calls if "review u2" in c] == [], calls  # neither re-reviewed nor re-judged


def test_a_call_that_fails_early_does_not_report_the_previous_calls_metadata(tmp_path: Path, monkeypatch) -> None:
    # pack-ai-code-auditor-a834896948: one client serves every prompt, and a call that raised before it set
    # `last` (no key, the budget check) carried the previous prompt's tokens and cost into its error record
    oe = _load(monkeypatch)

    class FakeClient:
        def __init__(self, *a, **kw):
            self.last = {}
            self.n = 0

        def complete(self, system, user, **kw):
            self.n += 1
            if self.n == 1:  # sent and billed, then the reply failed
                self.last = {"cached": False, "input_tokens": 900, "output_tokens": 50, "cost": 0.5}
                raise RuntimeError("bad gateway")
            raise RuntimeError("lane budget reached")  # refused before anything was sent

    monkeypatch.setattr(oe, "OutsideClient", FakeClient)
    prompts = {"u1": {"prompt": "p1", "unit": {}}, "u2": {"prompt": "p2", "unit": {}}}
    res = oe.run_outside(tmp_path, prompts, ["m"], pace_s=0)
    assert res[("m", "u1")]["cost"] == 0.5
    second = res[("m", "u2")]
    assert "budget" in second["error"] and "cost" not in second and "input_tokens" not in second


def test_a_model_that_cannot_start_is_an_error_result_and_the_others_still_run(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-0f6eeb12fa: the client was built outside the per-prompt try, so one model's setup
    failure escaped pool.map and the whole run, the other models' results included, was lost."""
    oe = _load(monkeypatch)

    class FakeClient:
        def __init__(self, model, *a, **kw):
            if model == "broken":
                raise ValueError("no key for broken")
            self.last = {}

        def complete(self, system, user, **kw):
            self.last = {"cached": True}
            return "[]"

    monkeypatch.setattr(oe, "OutsideClient", FakeClient)
    prompts = {"u1": {"prompt": "p1", "unit": {}}, "u2": {"prompt": "p2", "unit": {}}}
    monkeypatch.setattr(oe, "_parse_findings_json", lambda text, unit: [])
    monkeypatch.setattr(oe, "_unit", lambda d: None)
    res = oe.run_outside(tmp_path, prompts, ["ok", "broken"], pace_s=0)
    assert res[("ok", "u1")]["parse_ok"] and res[("ok", "u2")]["parse_ok"]
    assert [res[("broken", u)]["error"] for u in prompts] == ["ValueError: no key for broken"] * 2


def test_malformed_judge_json_is_a_failed_judgement_and_is_retried(tmp_path: Path, monkeypatch) -> None:
    # a reply that parses but is not an object with list-valued findings and missed_issues used to be
    # written, then crash aggregation, and be reloaded and crash again on every rerun
    oe = _load(monkeypatch)
    payloads = (
        {"findings": []},  # missing missed_issues: KeyError
        {"findings": "x", "missed_issues": []},  # findings not a list: TypeError
        ["not", "an", "object"],  # not an object: TypeError
    )
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda **kw: None))
    for i, payload in enumerate(payloads):
        sub = tmp_path / f"p{i}"
        sub.mkdir()
        out = _judge_dir(sub)
        calls: list[str] = []

        def call(client, arm, content, max_tokens, schema=None, payload=payload, calls=calls):
            if schema is not None:
                calls.append(content)
                return {"text": json.dumps(payload), "cost": 0.01}
            return {"text": "[]", "cost": 0.01}

        monkeypatch.setattr(oe.me, "call", call)
        assert oe.step_judge(SimpleNamespace(judge=str(out))) == 0
        judged = {j["unit"]: j for j in map(json.loads, (out / "judgements.jsonl").read_text().splitlines())}
        assert judged["u1"]["judgement"] is None and judged["u2"]["judgement"] is None
        assert ", 0 judged by" in (out / "judged.md").read_text()
        n = len(calls)
        assert oe.step_judge(SimpleNamespace(judge=str(out))) == 0
        assert len(calls) == n + 2  # None is not a reusable judgement: both units are retried


def test_a_cached_malformed_judgement_is_retried_not_reused(tmp_path: Path, monkeypatch) -> None:
    # a judgements.jsonl already holding a truthy bad object must not be reloaded into aggregation
    oe = _load(monkeypatch)
    out = _judge_dir(tmp_path)
    seen: list[str] = []

    def call(client, arm, content, max_tokens, schema=None):
        if schema is not None:
            seen.append(content)
        return {"text": JUDGED if schema else "[]", "cost": 0.01}

    monkeypatch.setattr(oe.me, "call", call)
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda **kw: None))
    assert oe.step_judge(SimpleNamespace(judge=str(out))) == 0
    lines = []
    for line in (out / "judgements.jsonl").read_text().splitlines():
        d = json.loads(line)
        if d["unit"] == "u1":
            d["judgement"] = {"findings": {"id": "F1"}, "missed_issues": []}
        lines.append(json.dumps(d))
    (out / "judgements.jsonl").write_text("\n".join(lines) + "\n")
    seen.clear()
    assert oe.step_judge(SimpleNamespace(judge=str(out))) == 0
    assert [c for c in seen if "review u1" in c] and not [c for c in seen if "review u2" in c]
    judged = {j["unit"]: j for j in map(json.loads, (out / "judgements.jsonl").read_text().splitlines())}
    assert judged["u1"]["judgement"] == {"findings": [], "missed_issues": []}
    assert judged["u2"]["judgement"] == {"findings": [], "missed_issues": []}


def test_a_judgement_is_not_reused_for_other_findings_under_the_same_labels(tmp_path: Path, monkeypatch) -> None:
    # pack-ai-code-auditor-491dd05662: the labels (F1 -> arm) depend only on the unit and each arm's finding
    # count, so an arm re-run to a different finding kept them and the old verdicts were credited to it
    oe = _load(monkeypatch)
    out = _judge_dir(tmp_path)

    def raw(title: str) -> None:
        finding = {"title": title, "severity": "HIGH", "line": 1, "description": title, "recommendation": ""}
        (out / "raw.jsonl").write_text("".join(
            json.dumps({"arm": oe.BASELINE.name, "unit": u, "parse_ok": True, "findings": [finding]}) + "\n"
            for u in ("u1", "u2")))

    judged = []

    def call(client, arm, content, max_tokens, schema=None):
        judged.append(content)
        verdict = {"id": "F1", "verdict": "real", "issue_key": "k", "true_severity": "HIGH"}
        return {"text": json.dumps({"findings": [verdict], "missed_issues": []}), "cost": 0.01}

    monkeypatch.setattr(oe.me, "call", call)
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda **kw: None))
    raw("an off-by-one")
    oe.step_judge(SimpleNamespace(judge=str(out)))
    assert len(judged) == 2
    oe.step_judge(SimpleNamespace(judge=str(out)))
    assert len(judged) == 2  # unchanged findings: both judgements reused
    raw("a missing lock")
    oe.step_judge(SimpleNamespace(judge=str(out)))
    assert len(judged) == 4 and all("a missing lock" in c for c in judged[2:])


def test_an_interrupted_judge_keeps_paid_judgements_not_yet_reached(tmp_path: Path, monkeypatch) -> None:
    # the finally rewrite used to keep only units stored this run, so a cached judgement the pool had
    # not reached was dropped and the next run paid for it again
    oe = _load(monkeypatch)
    out = _judge_dir(tmp_path)
    shown = hashlib.sha256(json.dumps([], sort_keys=True).encode()).hexdigest()
    paid = {
        "u1": {"judgement": {"findings": [], "missed_issues": []}, "cost": 1.25, "labels": {}, "shown": "stale"},
        "u2": {"judgement": {"findings": [{"id": "F1", "verdict": "real"}], "missed_issues": []},
               "cost": 2.5, "labels": {}, "shown": shown, "note": "paid"},
    }
    (out / "judgements.jsonl").write_text("".join(
        json.dumps({"unit": uid, **row}) + "\n" for uid, row in paid.items()))

    real_pool = oe.ThreadPoolExecutor
    state = {"n": 0}

    class PartialPool:
        def __init__(self, n):
            self._inner = real_pool(n)
            state["n"] += 1
            self._which = state["n"]

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

        def map(self, fn, items):
            if self._which == 1:  # baselines finish; the judge pool is what gets interrupted
                return self._inner.map(fn, items)
            fn(list(items)[0])  # u1 is re-judged; u2 is never reached
            raise KeyboardInterrupt

    judge_calls: list[str] = []

    def call(client, arm, content, max_tokens, schema=None):
        if schema is not None:
            judge_calls.append(content)
        return {"text": JUDGED if schema else "[]", "cost": 0.01}

    monkeypatch.setattr(oe, "ThreadPoolExecutor", PartialPool)
    monkeypatch.setattr(oe.me, "call", call)
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda **kw: None))
    try:
        oe.step_judge(SimpleNamespace(judge=str(out)))
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("expected the judge pool to be interrupted")

    lines = (out / "judgements.jsonl").read_text().splitlines()
    judged = {j["unit"]: j for j in map(json.loads, lines)}
    assert len(lines) == len(judged) == 2
    assert judged["u2"]["cost"] == 2.5 and judged["u2"]["note"] == "paid"
    assert judged["u2"]["shown"] == shown and judged["u2"]["labels"] == {}
    assert judged["u2"]["judgement"]["findings"][0]["verdict"] == "real"
    assert any("review u1" in c for c in judge_calls)
    assert not any("review u2" in c for c in judge_calls)

    monkeypatch.setattr(oe, "ThreadPoolExecutor", real_pool)
    judge_calls.clear()
    assert oe.step_judge(SimpleNamespace(judge=str(out))) == 0
    assert not any("review u2" in c for c in judge_calls)  # shown survived, so the paid judgement is reused


def test_run_outside_empty_models_returns_empty(tmp_path: Path, monkeypatch) -> None:
    """An empty model list must not start a thread pool (ThreadPoolExecutor(0) raises)."""
    oe = _load(monkeypatch)
    prompts = {"u1": {"prompt": "review this", "unit": {"id": "u1"}}}
    assert oe.run_outside(tmp_path, prompts, [], 0.0) == {}


def test_a_unit_with_no_answered_call_does_not_lower_the_average_latency(monkeypatch) -> None:
    """pack-ai-code-auditor-29a5b792e1: a missing unit, and one whose call failed before an answer, counted as 0 s."""
    oe = _load(monkeypatch)
    results = {("m", "u1"): {"cached": False, "latency_s": 4.0, "attempts": 2, "parse_ok": True},
               ("m", "u2"): {"error": "RuntimeError: no key", "parse_ok": False, "findings": []},
               ("m", "u3"): {"cached": True, "latency_s": 0.0, "attempts": 0, "parse_ok": True}}
    [row] = oe.arm_rows(["m"], ["u1", "u2", "u3", "missing"], results)
    assert row["latency_s"] == 4.0
    assert (row["units"], row["errors"], row["retried"]) == (4, 1, 1)


def test_a_dry_run_of_the_judge_prices_what_is_left_and_sends_nothing(tmp_path: Path, monkeypatch, capsys) -> None:
    oe = _load(monkeypatch)

    def call(client, arm, content, max_tokens, schema=None):
        if "u1" in content:
            raise RuntimeError("API down")
        return {"text": JUDGED if schema else "[]", "input_tokens": 10, "output_tokens": 10, "cost": 0.01}

    def no(*a, **kw):
        raise AssertionError("a dry run calls nothing")

    def dry_run() -> str:
        before = {f.name: f.read_bytes() for f in out.iterdir()}
        monkeypatch.setattr(oe.me, "call", no)
        monkeypatch.setattr("auditor.llm_client.anthropic_sdk_client", no)
        monkeypatch.setattr(sys, "argv", ["overflow_eval.py", "--judge", str(out), "--dry-run"])
        assert oe.main() == 0
        assert {f.name: f.read_bytes() for f in out.iterdir()} == before
        return capsys.readouterr().out

    out = _judge_dir(tmp_path)
    prompts = json.loads((out / "prompts.json").read_text())
    for p in prompts.values():
        p["prompt"] += " x" * 35_000  # ~20k input tokens
    (out / "prompts.json").write_text(json.dumps(prompts))
    text = dry_run()
    assert f"2 baseline calls on {oe.BASELINE.model}" in text and f"2 judge calls on {oe.me.JUDGE.model}" in text
    first = float(text.split("rough cost estimate $")[1].split()[0])
    # each unit's prompt is read once by each model, and each answer is priced at its expected length
    (b_in, b_out), (j_in, j_out) = (oe.me.PRICES[m][:2] for m in (oe.BASELINE.model, oe.me.JUDGE.model))
    floor = 2 * (20_000 * (b_in + j_in) + oe.BASELINE_OUT_TOKENS * b_out + oe.JUDGE_OUT_TOKENS * j_out) / 1e6
    assert floor <= first <= floor * 1.3

    monkeypatch.setattr("auditor.llm_client.anthropic_sdk_client", lambda **kw: None)
    monkeypatch.setattr(oe.me, "call", call)  # u2 gets both its results; u1 fails and stays to be paid for
    oe.step_judge(SimpleNamespace(judge=str(out)))
    capsys.readouterr()
    text = dry_run()
    assert "1 baseline calls" in text and "1 judge calls" in text
    assert abs(float(text.split("rough cost estimate $")[1].split()[0]) - first / 2) <= 0.01


def test_two_runs_in_the_same_second_do_not_share_an_output_directory(tmp_path: Path, monkeypatch, capsys) -> None:
    """pack-ai-code-auditor-400ac50828: the directory name was a one-second timestamp and mkdir took
    exist_ok=True, so a second run in that same second reused the first run's directory, overwrote
    its prompts.json, and write_raw() then overwrote raw results that came from billed calls."""
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    oe = _load(monkeypatch)
    monkeypatch.setattr(oe, "configured_models", lambda: ["gemini/x"])
    monkeypatch.setattr(oe, "PublicScope", lambda *a, **kw: object())  # public_prompts is faked below
    prompts: dict[str, dict] = {"u1": {"prompt": "review u1", "unit": {"id": "u1"}}}

    class Frozen(datetime):  # both invocations start in the very same second
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 2, 3, 4, 5)

    monkeypatch.setattr(oe, "datetime", Frozen)
    monkeypatch.setattr(oe, "public_prompts", lambda n, seed, risky_share, scope: (dict(prompts), {}, 1))

    def one_run() -> Path:
        monkeypatch.setattr(sys, "argv", ["overflow_eval.py", "--dry-run"])
        assert oe.main() == 0
        return Path(capsys.readouterr().out.strip().split(" prompts written to ")[1])

    first = one_run()
    paid = '{"arm": "gemini/x", "unit": "u1", "cost": 1.5, "parse_ok": true}\n'
    (first / "raw.jsonl").write_text(paid)  # results already paid for by the first run
    prompts["u1"]["prompt"] = "review u1 again"
    second = one_run()

    assert second != first, "the second run reused the directory the first run was writing into"
    assert json.loads((first / "prompts.json").read_text())["u1"]["prompt"] == "review u1"
    assert (first / "raw.jsonl").read_text() == paid
    assert json.loads((second / "prompts.json").read_text())["u1"]["prompt"] == "review u1 again"


def test_a_baseline_call_that_answers_with_an_error_is_asked_again(tmp_path: Path, monkeypatch) -> None:
    """``me.call`` returns a refused or failed request. Stored, it read as a review with no findings, for good."""
    oe = _load(monkeypatch)
    out = _judge_dir(tmp_path)
    asked: list[str] = []
    down = True

    def call(client, arm, content, max_tokens, schema=None):
        if arm.name == oe.BASELINE.name:
            asked.append(content)
            if down and "u1" in content:
                return {"error": "APIConnectionError: down", "latency_s": 0.1, "cost": 0.0}
        return {"text": JUDGED if schema else "[]", "cost": 0.01}

    monkeypatch.setattr(oe.me, "call", call)
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda **kw: None))
    # a run made before the fix may hold such a line already
    (out / "raw.jsonl").write_text(json.dumps({"arm": oe.BASELINE.name, "unit": "u1", "error": "old", "findings": []}) + "\n")
    assert oe.step_judge(SimpleNamespace(judge=str(out))) == 0
    assert sorted(oe.read_raw(out)) == [(oe.BASELINE.name, "u2")]
    down = False
    asked.clear()
    assert oe.step_judge(SimpleNamespace(judge=str(out))) == 0
    assert asked == ["review u1"] and len(oe.read_raw(out)) == 2


@pytest.mark.parametrize("name", ["raw.jsonl", "judgements.jsonl"])
def test_a_result_that_cannot_be_written_costs_none_of_those_on_disk(tmp_path: Path, monkeypatch, name: str) -> None:
    oe = _load(monkeypatch)
    out = _judge_dir(tmp_path)
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda **kw: None))
    monkeypatch.setattr(oe.me, "call", lambda client, arm, content, max_tokens, schema=None: {
        "text": JUDGED if schema else "[]", "cost": 0.01})
    oe.step_judge(SimpleNamespace(judge=str(out)))
    paid = (out / name).read_text()
    units = json.loads((out / "prompts.json").read_text())
    (out / "prompts.json").write_text(json.dumps(units | {"u3": {**units["u1"], "prompt": "review u3"}}))

    def odd(client, arm, content, max_tokens, schema=None):
        wrong = (schema is None) == (name == "raw.jsonl")
        return {"text": JUDGED if schema else "[]", "cost": {1} if wrong else 0.01}  # json has no set

    monkeypatch.setattr(oe.me, "call", odd)
    with pytest.raises(TypeError):
        oe.step_judge(SimpleNamespace(judge=str(out)))
    assert (out / name).read_text() == paid


def test_a_judgement_line_cut_off_by_a_killed_run_is_judged_again(tmp_path: Path, monkeypatch) -> None:
    oe = _load(monkeypatch)
    out = _judge_dir(tmp_path)
    judged: list[str] = []

    def call(client, arm, content, max_tokens, schema=None):
        if schema:
            judged.append(content)
        return {"text": JUDGED if schema else "[]", "cost": 0.01}

    monkeypatch.setattr(oe.me, "call", call)
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda **kw: None))
    oe.step_judge(SimpleNamespace(judge=str(out)))
    kept, cut = (out / "judgements.jsonl").read_text().splitlines()
    (out / "judgements.jsonl").write_text(f"{kept}\n[1]\n{cut[:-9]}")
    judged.clear()
    assert oe.step_judge(SimpleNamespace(judge=str(out))) == 0
    assert len(judged) == 1 and json.loads(cut)["unit"] in judged[0]
    assert len(oe.paid_judgements(out)) == 2


def test_a_risky_unit_refused_once_is_counted_once(tmp_path: Path, monkeypatch) -> None:
    oe = _load(monkeypatch)
    units = [CodeUnit(id=f"u{i}", repo="svc", file_path="app.py", symbol="f", kind="function", language="python",
                      start_line=1, end_line=2, raw_text="def f(x):\n    return eval(x)  # owner@corp.example\n" * 10)
             for i in range(3)]
    monkeypatch.setattr(oe, "ECOSYSTEM_DOC", tmp_path / "missing.md")
    monkeypatch.setattr(oe, "load_ecosystem_config",
                        lambda: SimpleNamespace(repos=[SimpleNamespace(name="svc", enabled=True)]))
    monkeypatch.setattr(oe, "resolve_scan_root", lambda repo: tmp_path)
    monkeypatch.setattr(oe, "scan_repo", lambda repo: ["app.py"])
    monkeypatch.setattr(oe, "build_repo_briefing", lambda name, root: "briefing")
    monkeypatch.setattr(oe, "extract_code_units", lambda name, f: units)
    monkeypatch.setattr(oe.me, "RISKY", re.compile("eval"))
    scope = PublicScope(visibility=lambda r: "public", denylist=["secret-host"], repos=["svc"], opted_in=lambda r: True)
    picked, skipped, _ = oe.public_prompts(4, seed=1, risky_share=0.5, scope=scope)
    assert picked == {} and skipped == {"opsec gate: email address": 3}
