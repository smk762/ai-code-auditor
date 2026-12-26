"""``ai-audit trust recompute`` (#641): the trust metrics, cost efficiency, comparisons, ranks and action record
recomputed after the pack loop and just before the nightly tags, with no model call; a failed recompute fails the run
(and so the tags' unit), and the tag route refuses on the trust report it left stale."""
from __future__ import annotations

import ast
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


def _install_no_model(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every way the auditor reaches a paid model, made to fail loudly and record that it was tried."""
    from auditor import llm_client, outside_models, spend_ledger
    from conductor import llm as conductor_llm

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
    for name in ("completion", "tool_turn"):
        monkeypatch.setattr(conductor_llm, name, refuse(f"conductor.llm.{name}"))
    return tried


@pytest.fixture
def no_model(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every way the auditor reaches a paid model, made to fail loudly and record that it was tried."""
    return _install_no_model(monkeypatch)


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
    assert second["ok"] and second["failed"] == [], second
    assert list(second["steps"]) == list(trust_recompute.STEPS)
    assert no_model == []
    assert json.loads((local / autonomy.STATE_NAME).read_text())["units"] == ranks  # a second run moves no rank


def test_a_failed_trust_build_fails_the_run_skips_the_ranks_and_the_tag_refuses(local: Path, monkeypatch,
                                                                             no_model: list[str], capsys) -> None:
    from auditor import server_tag

    old = datetime.now(UTC) - timedelta(hours=6)
    kept = {"generated_at": old.isoformat(), "by_unit": {}, "marker": "the last good report"}
    (local / trust_metrics.REPORT_NAME).write_text(json.dumps(kept))

    def lost(*a, **k):
        raise trust_metrics.LostInputs("trust refresh refused, the last report is kept: " + "x" * 500 + " WAY OUT")

    monkeypatch.setattr(trust_metrics, "refresh", lost)
    ran: list[str] = []
    monkeypatch.setattr(autonomy, "refresh_quietly", lambda out: ran.append("autonomy") or {})
    rep = trust_recompute.run(local)
    assert not rep["ok"] and rep["failed"][:2] == ["trust_metrics", "autonomy"], rep
    assert rep["steps"]["trust_metrics"]["error"].endswith("WAY OUT")  # the refusal ends with it: never cut off
    assert "LostInputs" in rep["steps"]["trust_metrics"]["error"] and "skipped" in rep["steps"]["autonomy"]
    assert ran == [] and json.loads((local / trust_metrics.REPORT_NAME).read_text()) == kept
    # the CLI exits non-zero, so the tags' unit (ExecStartPre without "-") never reaches its ExecStart
    monkeypatch.setattr(sys, "argv", ["ai-audit", "trust", "recompute"])
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "_enforce_cli_role", lambda *a, **k: None)
    with pytest.raises(SystemExit, match="failed: trust_metrics"):
        cli.main()
    out = capsys.readouterr().out
    assert "trust_metrics    FAILED" in out and "x WAY OUT\n" in out  # printed whole too, not cut at 300 characters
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


_MODEL_CLIENTS = ("llm_client", "outside_models", "anthropic", "fix_loop", "pack_loop", "conductor")


def _model_clients_in(src: str) -> list[str]:
    """Forbidden model-client names anywhere in *src*.

    The whole text is checked. ``src.split('\"\"\"', 2)[2]`` dropped every line above the first
    triple-quoted string, so an import written there never reached the assertion, and raised
    IndexError when the file had fewer than two such quotes — a broken check, not a clean module.
    """
    return [name for name in _MODEL_CLIENTS if name in src]


def test_the_recompute_imports_no_model_client() -> None:
    src = (ROOT / "auditor/trust_recompute.py").read_text()
    assert _model_clients_in(src) == []


def test_the_import_guard_sees_a_forbidden_import_above_the_docstring() -> None:
    """An import above the module docstring is still an import; a file with no docstring is still checked."""
    for name in _MODEL_CLIENTS:
        above = f'import {name}\n"""recompute, no model call"""\n\nx = 1\n'
        assert name in _model_clients_in(above), name
    # fewer than two """ used to raise IndexError, so the check could not say the module was clean
    assert _model_clients_in("x = 1\n") == []
    assert _model_clients_in('from auditor import outside_models\n"""doc"""\n') == ["outside_models"]


def test_no_model_fails_loudly_when_conductor_guard_target_is_missing() -> None:
    import conductor
    from conductor import llm as conductor_llm

    with pytest.MonkeyPatch.context() as outer:
        outer.setitem(sys.modules, "conductor", None)
        with pytest.MonkeyPatch.context() as inner, pytest.raises(ImportError):
            _install_no_model(inner)

    with pytest.MonkeyPatch.context() as outer:
        outer.delattr(conductor, "llm", raising=False)
        outer.setitem(sys.modules, "conductor.llm", None)
        with pytest.MonkeyPatch.context() as inner, pytest.raises(ImportError):
            _install_no_model(inner)

    for missing in ("completion", "tool_turn"):
        with pytest.MonkeyPatch.context() as outer:
            outer.delattr(conductor_llm, missing)
            with pytest.MonkeyPatch.context() as inner, pytest.raises(AttributeError):
                _install_no_model(inner)

    with pytest.MonkeyPatch.context() as mp:
        tried = _install_no_model(mp)
        for name in ("completion", "tool_turn"):
            with pytest.raises(AssertionError, match=rf"conductor\.llm\.{name}"):
                getattr(conductor_llm, name)()
        assert tried == ["conductor.llm.completion", "conductor.llm.tool_turn"]


def _lines(unit: str, key: str) -> list[str]:
    return [ln.split("=", 1)[1] for ln in (UNITS / unit).read_text().splitlines() if ln.startswith(f"{key}=")]


def test_the_units_recompute_after_the_pack_loop_and_before_the_tags_failing_closed() -> None:
    cmd = "%h/ai-code-auditor/.venv/bin/ai-audit trust recompute"
    # after the pack loop: best effort ("-"), the tags' own recompute is the one that gates
    assert _lines("ai-audit-pack-loop.service", "ExecStartPost") == [f"-{cmd}"]
    # before the tags: no "-", so a failed recompute fails the unit and `tag nightly` never runs
    assert _lines("ai-audit-tag-nightly.service", "ExecStartPre") == [cmd]
    assert _lines("ai-audit-tag-nightly.service", "ExecStart") == ["%h/ai-code-auditor/.venv/bin/ai-audit tag nightly"]


# ── dev fetched for granted repos, and one build at a time (#825) ─────────────

def _git(cwd: Path, *args: str) -> str:
    import subprocess

    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid", "PATH": "/usr/bin:/bin", "HOME": str(cwd)}
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture
def granted(local: Path, monkeypatch: pytest.MonkeyPatch):
    """A repo with a live tag grant: a bare origin with dev, its mirror cloned at the first commit, and a pusher."""
    from auditor import tag_grants

    monkeypatch.setenv("AI_AUDIT_VALIDATE_GIT_DIR", str(local / "cache"))
    remote, mirror, pusher = local / "remote.git", local / "mirror", local / "pusher"
    for d in (remote, pusher):
        d.mkdir()
    _git(remote, "init", "-q", "--bare", "-b", "dev")
    _git(pusher, "init", "-q", "-b", "dev")
    _git(pusher, "remote", "add", "origin", str(remote))
    (pusher / "a.py").write_text("A = 1\n")
    _git(pusher, "add", "-A")
    _git(pusher, "commit", "-q", "-m", "Add a (#7)")
    _git(pusher, "push", "-q", "origin", "dev")
    _git(local, "clone", "-q", "-b", "dev", str(remote), str(mirror))
    monkeypatch.setattr(trust_metrics, "mirror_paths", lambda *a, **k: {"demo": mirror})
    monkeypatch.setattr(tag_grants, "live", lambda *a, **k: [{"id": "g1", "repo": "demo", "level": "nightly"}])
    return remote, mirror, pusher


def test_the_build_reads_a_revert_that_landed_after_the_mirrors_sync_and_writes_no_mirror(granted, local) -> None:
    remote, mirror, pusher = granted
    _git(pusher, "revert", "--no-edit", "HEAD")
    _git(pusher, "push", "-q", "origin", "dev")
    tip, synced = _git(pusher, "rev-parse", "HEAD"), _git(mirror, "rev-parse", "origin/dev")
    tips = trust_recompute.dev_tips(local)
    assert tips["demo"][1] == tip != synced
    assert _git(mirror, "rev-parse", "origin/dev") == synced  # the mirror is as the nightly sync left it
    since = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    subjects = lambda log: [m.splitlines()[0] for _, _, m in log("demo", since)]
    assert subjects(trust_metrics.mirror_git_log({"demo": mirror})) == ["Add a (#7)"]
    assert subjects(trust_metrics.mirror_git_log({"demo": mirror}, tips)) == ['Revert "Add a (#7)"', "Add a (#7)"]
    # and the recompute hands the build those tips, without fetching into the mirror
    seen: dict = {}
    real = trust_metrics.mirror_git_log
    trust_metrics.mirror_git_log = lambda paths, dev_tips=None: seen.update(tips=dev_tips) or real(paths, dev_tips)
    head = _git(mirror, "rev-parse", "HEAD")
    refs = _git(mirror, "for-each-ref", "--format=%(refname) %(objectname)")
    try:
        assert trust_recompute.run(local)["ok"]
    finally:
        trust_metrics.mirror_git_log = real
    assert seen["tips"]["demo"][1] == tip
    assert _git(mirror, "rev-parse", "origin/dev") == synced  # the build wrote no mirror
    assert _git(mirror, "rev-parse", "HEAD") == head
    assert _git(mirror, "for-each-ref", "--format=%(refname) %(objectname)") == refs


def test_a_granted_repo_whose_dev_cant_be_fetched_fails_the_run_and_keeps_the_last_report(granted, local) -> None:
    import shutil

    remote, _mirror, _ = granted
    kept = {"generated_at": "2026-12-13T03:41:00+00:00", "by_unit": {}, "marker": "the last good report"}
    (local / trust_metrics.REPORT_NAME).write_text(json.dumps(kept))
    shutil.rmtree(remote)
    rep = trust_recompute.run(local)
    assert not rep["ok"] and rep["failed"][:2] == ["trust_metrics", "autonomy"], rep
    assert "demo" in rep["steps"]["trust_metrics"]["error"] and "fetched" in rep["steps"]["trust_metrics"]["error"]
    assert json.loads((local / trust_metrics.REPORT_NAME).read_text()) == kept


def test_a_granted_repo_with_no_mirror_fails_the_run(granted, local, monkeypatch) -> None:
    monkeypatch.setattr(trust_metrics, "mirror_paths", lambda *a, **k: {})
    rep = trust_recompute.run(local)
    assert not rep["ok"] and "demo: no mirror" in rep["steps"]["trust_metrics"]["error"]


def test_the_fetch_failure_names_every_repo_not_only_a_280_character_head(local, monkeypatch) -> None:
    """Several granted repos whose dev can't be fetched: the message drops no repo's name.

    The joined list was sliced with ``[:280]``, so with long fetch errors (``validate_base`` caps one at 300
    characters) the tail of the failing repos never reached the operator."""
    from auditor import tag_grants, validate_base

    repos = [f"repo-{i}" for i in range(4)]
    why = "git fetch failed: " + "connection reset by peer " * 5
    monkeypatch.setattr(trust_metrics, "mirror_paths", lambda *a, **k: {r: local / r for r in repos})
    monkeypatch.setattr(tag_grants, "live", lambda *a, **k: [
        {"id": f"g{i}", "repo": r, "level": "nightly"} for i, r in enumerate(repos)])
    monkeypatch.setattr(validate_base, "resolve_base", lambda *a, **k: validate_base.BaseRef(
        git_dir=None, ref="copy", source="mirror", fetch_error=why))
    with pytest.raises(RuntimeError) as raised:
        trust_recompute.dev_tips(local)
    message = str(raised.value)
    assert len(message) > 280, message  # the old slice would have cut into this list
    for repo in repos:
        assert f"{repo}: {why}" in message, repo
    # and the run's own report of that failure keeps them too (the step caps at trust_metrics.ERROR_CHARS)
    rep = trust_recompute.run(local)
    assert not rep["ok"] and rep["failed"][:2] == ["trust_metrics", "autonomy"], rep
    for repo in repos:
        assert f"{repo}: {why}" in rep["steps"]["trust_metrics"]["error"], repo


def test_the_recompute_and_the_batch_tail_hold_one_build_lock(local: Path, monkeypatch) -> None:
    import fcntl

    def held() -> bool:
        with (local / trust_metrics.BUILD_LOCK_NAME).open("w") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False

    during: list[bool] = []
    monkeypatch.setattr(autonomy, "refresh_quietly", lambda out: during.append(held()) or {})
    assert trust_recompute.run(local)["ok"] and during == [True] and not held()
    # the batch review's tail takes the same lock around the same five steps
    tail = ast.parse((ROOT / "pipelines/nightly_repo_audit.py").read_text())
    lock_nodes = [
        node for node in ast.walk(tail)
        if isinstance(node, ast.With)
        and any(ast.unparse(item.context_expr) == "build_lock(cfg.output_dir)" for item in node.items)
    ]
    assert len(lock_nodes) == 1
    calls = {
        ast.unparse(call)
        for stmt in lock_nodes[0].body
        for call in ast.walk(stmt)
        if isinstance(call, ast.Call)
    }
    for step in ("refresh_trust", "refresh_cost", "refresh_comparisons", "refresh_autonomy", "refresh_usage_store"):
        assert f"{step}(cfg.output_dir)" in calls, step


def test_a_step_no_tag_or_rank_reads_fails_without_stopping_the_tags(local: Path, monkeypatch, capsys) -> None:
    """#825: a malformed comparisons file must not cost a night's tags. The failure is said; the run is ok."""
    from auditor import comparison_report, cost_efficiency, usage_store

    assert trust_recompute.BLOCKING == ("trust_metrics", "autonomy")
    monkeypatch.setattr(comparison_report, "refresh_quietly", lambda out: {"error": "comparisons.yaml: bad"})
    monkeypatch.setattr(cost_efficiency, "refresh_quietly", lambda out: 1 / 0)
    monkeypatch.setattr(usage_store, "refresh_quietly", lambda out: {"error": "ledger unreadable"})
    rep = trust_recompute.run(local)
    assert rep["failed"] == ["cost_efficiency", "comparisons", "action_record"] and rep["blocking"] == [], rep
    assert rep["ok"] and trust_metrics.load_report(local)
    monkeypatch.setattr(sys, "argv", ["ai-audit", "trust", "recompute"])
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "_enforce_cli_role", lambda *a, **k: None)
    cli.main()  # exits 0: the tags' unit goes on
    assert "failed, not blocking the tags: cost_efficiency, comparisons, action_record" in capsys.readouterr().err
    # a failed rank step does stop them
    monkeypatch.setattr(autonomy, "refresh_quietly", lambda out: {"error": "policy unreadable"})
    rep = trust_recompute.run(local)
    assert not rep["ok"] and rep["blocking"] == ["autonomy"], rep
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    # the exit names the step that stopped the tags, and only it; the others are said apart (#831 review)
    assert str(stopped.value).endswith("failed: autonomy (this stops the tags)"), stopped.value
    assert "not blocking the tags: cost_efficiency, comparisons, action_record" in capsys.readouterr().err
