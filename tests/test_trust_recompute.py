"""``ai-audit trust recompute`` (#641): the trust metrics, cost efficiency, comparisons, ranks and action record
recomputed after the pack loop and just before the nightly tags, with no model call; a failed recompute fails the run
(and so the tags' unit), and the tag route refuses on the trust report it left stale."""
from __future__ import annotations

import functools
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import cli
from auditor import autonomy, trust_metrics, trust_recompute

ROOT = Path(__file__).resolve().parents[1]
UNITS = ROOT / "contrib/systemd/user"


@pytest.fixture
def no_model(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every way the auditor reaches a paid model, made to fail loudly and record that it was tried."""
    import anthropic

    from auditor import llm_client, outside_models, spend_ledger

    tried: list[str] = []

    def refuse(name: str):
        def _f(*a, **k):
            tried.append(name)
            raise AssertionError(f"the recompute reached {name}")
        return _f

    monkeypatch.setattr(anthropic.Anthropic, "__init__", refuse("anthropic.Anthropic"))
    monkeypatch.setattr(llm_client.LLMClient, "__init__", refuse("LLMClient"))
    monkeypatch.setattr(outside_models.OutsideClient, "__init__", refuse("OutsideClient"))
    for name in ("record", "record_usage"):
        monkeypatch.setattr(spend_ledger.SpendLedger, name, refuse(f"SpendLedger.{name}"))
    try:
        from conductor import llm as conductor_llm
    except ImportError:  # pragma: no cover
        conductor_llm = None
    for name in ("completion", "tool_turn"):
        if conductor_llm is not None and hasattr(conductor_llm, name):
            monkeypatch.setattr(conductor_llm, name, refuse(f"conductor.llm.{name}"))
    return tried


@pytest.fixture
def local(tmp_path: Path, memdb, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An output dir, an empty findings DB, no mirrors and no GitHub token: the recompute reads only these."""
    from auditor import merge_poll

    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors: []\n")
    monkeypatch.setattr(trust_metrics, "refresh", functools.partial(trust_metrics.refresh, mirrors_path=mirrors))
    monkeypatch.setattr(merge_poll, "github_token", lambda: "")
    return tmp_path


def test_the_recompute_runs_every_step_with_no_model_call_and_is_idempotent(local: Path, no_model: list[str]) -> None:
    before = datetime.now(UTC)
    first = trust_recompute.run(local)
    assert first["ok"] and first["failed"] == [], first
    assert list(first["steps"]) == list(trust_recompute.STEPS)
    assert no_model == []
    report = trust_metrics.load_report(local)
    assert report and datetime.fromisoformat(report["generated_at"]) >= before  # what the tag route reads is fresh
    ranks = json.loads((local / autonomy.STATE_NAME).read_text())["units"]
    for name in ("cost_efficiency.json", "comparisons.json"):
        assert (local / name).exists(), name
    second = trust_recompute.run(local)
    assert second["ok"] and no_model == []
    assert json.loads((local / autonomy.STATE_NAME).read_text())["units"] == ranks  # a second run moves no rank


def test_a_failed_trust_build_fails_the_run_skips_the_ranks_and_the_tag_refuses(local: Path, monkeypatch,
                                                                             no_model: list[str], capsys) -> None:
    from auditor import server_tag

    old = datetime.now(UTC) - timedelta(hours=6)
    kept = {"generated_at": old.isoformat(), "by_unit": {}, "marker": "the last good report"}
    (local / trust_metrics.REPORT_NAME).write_text(json.dumps(kept))

    def lost(*a, **k):
        raise trust_metrics.LostInputs("trust refresh refused, the last report is kept: no scans")

    monkeypatch.setattr(trust_metrics, "refresh", lost)
    ran: list[str] = []
    monkeypatch.setattr(autonomy, "refresh_quietly", lambda out: ran.append("autonomy") or {})
    rep = trust_recompute.run(local)
    assert not rep["ok"] and rep["failed"][:2] == ["trust_metrics", "autonomy"], rep
    assert "LostInputs" in rep["steps"]["trust_metrics"]["error"] and "skipped" in rep["steps"]["autonomy"]
    assert ran == [] and json.loads((local / trust_metrics.REPORT_NAME).read_text()) == kept
    # the CLI exits non-zero, so the tags' unit (ExecStartPre without "-") never reaches its ExecStart
    monkeypatch.setattr(sys, "argv", ["ai-audit", "trust", "recompute"])
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "_enforce_cli_role", lambda *a, **k: None)
    with pytest.raises(SystemExit, match="failed: trust_metrics"):
        cli.main()
    assert "trust_metrics    FAILED" in capsys.readouterr().out
    # and whatever the timers do, the tag route won't judge harm on the report the failed run left
    o = server_tag.Outcome(repo="demo", level="nightly")
    assert server_tag._fresh(o, kept, datetime.now(UTC)) is False and o.codes == ["harm_record_stale"]


def test_a_failed_pr_listing_fails_the_run_and_keeps_the_last_report(local: Path, monkeypatch) -> None:
    """With a token the agent PRs are listed strictly: the build would keep the cached list and date the report now,
    so the tag route would take a report without the night's PRs for a fresh one."""
    from auditor import merge_poll

    kept = {"generated_at": (datetime.now(UTC) - timedelta(hours=6)).isoformat(), "by_unit": {}}
    (local / trust_metrics.REPORT_NAME).write_text(json.dumps(kept))
    monkeypatch.setattr(merge_poll, "github_token", lambda: "a-token")

    def down(*a, **k):
        raise RuntimeError("GitHub answered 502")

    monkeypatch.setattr(trust_metrics, "refresh_prs", down)
    rep = trust_recompute.run(local)
    assert rep["failed"][:2] == ["trust_metrics", "autonomy"], rep
    assert "502" in rep["steps"]["trust_metrics"]["error"]
    assert json.loads((local / trust_metrics.REPORT_NAME).read_text()) == kept


def test_with_a_token_the_prs_are_listed_once_before_the_build(local: Path, monkeypatch) -> None:
    from auditor import merge_poll

    calls: list[object] = []
    monkeypatch.setattr(merge_poll, "github_token", lambda: "a-token")
    monkeypatch.setattr(trust_metrics, "refresh_prs", lambda out, **k: calls.append("prs") or [])
    built = trust_metrics.refresh
    monkeypatch.setattr(trust_metrics, "refresh",
                        lambda out, **k: calls.append(k.get("refresh_github")) or built(out, **k))
    rep = trust_recompute.run(local)
    assert "trust_metrics" not in rep["failed"], rep
    assert calls == ["prs", False]


def test_trust_metrics_switched_off_fails_the_recompute(local: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_TRUST_METRICS", "0")
    rep = trust_recompute.run(local)
    assert "trust_metrics" in rep["failed"] and "AI_AUDIT_TRUST_METRICS" in rep["steps"]["trust_metrics"]["error"]


def test_the_recompute_imports_no_model_client() -> None:
    src = (ROOT / "auditor/trust_recompute.py").read_text()
    for name in ("llm_client", "outside_models", "anthropic", "fix_loop", "pack_loop", "conductor"):
        assert name not in src.split('"""', 2)[2], name


def _lines(unit: str, key: str) -> list[str]:
    return [ln.split("=", 1)[1] for ln in (UNITS / unit).read_text().splitlines() if ln.startswith(f"{key}=")]


def test_the_units_recompute_after_the_pack_loop_and_before_the_tags_failing_closed() -> None:
    cmd = "%h/ai-code-auditor/.venv/bin/ai-audit trust recompute"
    # after the pack loop: best effort ("-"), the tags' own recompute is the one that gates
    assert _lines("ai-audit-pack-loop.service", "ExecStartPost") == [f"-{cmd}"]
    # before the tags: no "-", so a failed recompute fails the unit and `tag nightly` never runs
    assert _lines("ai-audit-tag-nightly.service", "ExecStartPre") == [cmd]
    assert _lines("ai-audit-tag-nightly.service", "ExecStart") == ["%h/ai-code-auditor/.venv/bin/ai-audit tag nightly"]
