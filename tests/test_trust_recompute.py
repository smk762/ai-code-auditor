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
    from auditor import llm_client, outside_models, spend_ledger

    tried: list[str] = []

    def refuse(name: str):
        def _f(*a, **k):
            tried.append(name)
            raise AssertionError(f"the recompute reached {name}")
        return _f

    # by name: the provider-client guard (#760) reads a reference to the SDK's constructor as building one
    monkeypatch.setattr("anthropic.Anthropic.__init__", refuse("anthropic.Anthropic"))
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
    monkeypatch.setattr(merge_poll, "github_token", lambda: "read-token")

    def listed(out, **kw):  # GitHub answers with no agent PRs
        (Path(out) / trust_metrics.PRS_CACHE_NAME).write_text(json.dumps(
            {"fetched_at": datetime.now(UTC).isoformat(), "prs": []}))
        return []

    monkeypatch.setattr(trust_metrics, "refresh_prs", listed)
    return tmp_path


def test_the_recompute_runs_every_step_with_no_model_call_and_is_idempotent(local: Path, no_model: list[str]) -> None:
    before = datetime.now(UTC)
    first = trust_recompute.run(local)
    assert first["ok"] and first["failed"] == [], first
    assert list(first["steps"]) == list(trust_recompute.STEPS)
    assert no_model == []
    report = trust_metrics.load_report(local)
    assert report and datetime.fromisoformat(report["generated_at"]) >= before  # what the tag route reads is fresh
    assert datetime.fromisoformat(report["prs_fetched_at"]) >= before  # and so is the PR list it was built from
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


def test_a_pr_list_that_cant_be_refetched_fails_the_run_and_keeps_the_report(local: Path, monkeypatch,
                                                                             no_model: list[str]) -> None:
    """#641: a report rebuilt on the cached PR list would carry a new generated_at on old PRs, and the tag route's
    age check would pass it. No token, or a listing that fails: the run fails and the last report stays."""
    from auditor import merge_poll, server_tag

    old = datetime.now(UTC) - timedelta(hours=6)
    kept = {"generated_at": old.isoformat(), "prs_fetched_at": old.isoformat(), "by_unit": {}}
    (local / trust_metrics.REPORT_NAME).write_text(json.dumps(kept))
    (local / trust_metrics.PRS_CACHE_NAME).write_text(json.dumps({"fetched_at": old.isoformat(), "prs": []}))

    def refused(*a, **k):
        raise RuntimeError("GitHub GraphQL 403: rate limited")

    monkeypatch.setattr(trust_metrics, "refresh_prs", refused)
    for token, said in (("read-token", "rate limited"), ("", "GITHUB_TOKEN")):
        monkeypatch.setattr(merge_poll, "github_token", lambda t=token: t)
        rep = trust_recompute.run(local)
        assert not rep["ok"] and rep["failed"][:2] == ["trust_metrics", "autonomy"], rep
        assert said in rep["steps"]["trust_metrics"]["error"], rep["steps"]["trust_metrics"]
        assert json.loads((local / trust_metrics.REPORT_NAME).read_text()) == kept
    # a report someone rebuilt on the old list, with a fresh generated_at, is still stale to the tag route
    o = server_tag.Outcome(repo="demo", level="nightly")
    rebuilt = {**kept, "generated_at": datetime.now(UTC).isoformat()}
    assert server_tag._fresh(o, rebuilt, datetime.now(UTC)) is False and o.codes == ["harm_record_stale"]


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
