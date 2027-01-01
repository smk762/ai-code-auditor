"""Production tag deploys in .github/workflows/pages.yml are gated on a passing Tests run."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from auditor import yamlio

ROOT = Path(__file__).resolve().parents[1]
PAGES_YML = ROOT / ".github" / "workflows" / "pages.yml"


def _load_pages_workflow() -> dict:
    doc = yamlio.safe_load(PAGES_YML.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def _tag_gate_step(doc: dict) -> tuple[int, dict, int]:
    steps = doc["jobs"]["deploy"]["steps"]
    deploy_idx = next(
        i for i, s in enumerate(steps)
        if isinstance(s.get("with"), dict) and s["with"].get("step") == "deploy"
    )
    gate_idx, gate = next(
        (
            (i, s)
            for i, s in enumerate(steps)
            if isinstance(s.get("run"), str) and "actions/workflows/tests.yml/runs" in s["run"]
        ),
        (-1, {}),
    )
    return gate_idx, gate, deploy_idx


def _runs(**run: object) -> str:
    """The Tests runs GitHub lists for a commit: one, a finished push to dev unless *run* says otherwise; none without it."""
    one = {"id": 11, "event": "push", "head_branch": "dev", "status": "completed", **run}
    return json.dumps({"workflow_runs": [one] if run else []})


@pytest.mark.parametrize(
    ("runs_payload", "watch_rc", "want_ok"),
    [
        (_runs(), 0, False),
        (_runs(conclusion="failure"), 0, False),
        (_runs(conclusion="success"), 0, True),
        (_runs(conclusion="success", head_branch="main"), 0, True),
        (_runs(conclusion="success", event="pull_request", head_branch="feat/x"), 0, False),
        (_runs(conclusion="success", head_branch="landing/1"), 0, False),
        (_runs(status="in_progress", conclusion=None), 1, False),
    ],
    ids=["no_runs", "failed_run", "passing_run", "passing_main_run", "only_a_pr_run_passed", "only_a_landing_run_passed",
         "in_flight_watch_fails"],
)
def test_pages_production_tag_deploy_requires_passing_tests_run(
    tmp_path: Path,
    runs_payload: str,
    watch_rc: int,
    want_ok: bool,
) -> None:
    doc = _load_pages_workflow()
    perms = doc.get("permissions") or {}
    assert perms.get("actions") == "read"

    gate_idx, gate, deploy_idx = _tag_gate_step(doc)
    assert 0 <= gate_idx < deploy_idx, "pages.yml must gate tag deploys on Tests before deploying"
    cond = str(gate.get("if") or "")
    assert "push" in cond and "production" in cond

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    payload_file = tmp_path / "runs.json"
    payload_file.write_text(runs_payload, encoding="utf-8")
    fake_gh = fake_bin / "gh"
    fake_gh.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [ "$1" = "api" ]; then\n'
        '  cat "$FAKE_GH_RUNS_FILE"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "run" ] && [ "$2" = "watch" ]; then\n'
        '  exit "$FAKE_GH_WATCH_RC"\n'
        "fi\n"
        "exit 2\n",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "GITHUB_REPOSITORY": "smk762/ai-code-auditor",
        "SHA": "0123456789abcdef0123456789abcdef01234567",
        "GH_TOKEN": "ghs_fake",
        "FAKE_GH_RUNS_FILE": str(payload_file),
        "FAKE_GH_WATCH_RC": str(watch_rc),
    }
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", gate["run"]],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if want_ok:
        assert proc.returncode == 0, proc.stderr + proc.stdout
    else:
        assert proc.returncode != 0


@pytest.mark.parametrize(("environment", "denylist", "builds"), [
    ("production", "", False), ("production", "a-name", True), ("staging", "", True)])
def test_a_production_build_needs_the_denylist(tmp_path: Path, environment: str, denylist: str, builds: bool) -> None:
    steps = _load_pages_workflow()["jobs"]["deploy"]["steps"]
    build = next(s for s in steps if "demo/build.py" in str(s.get("run") or ""))
    names = {"${{ secrets.OPSEC_DENYLIST }}": denylist, "${{ steps.plan.outputs.environment }}": environment}
    built = tmp_path / "built"
    fake_python = tmp_path / "python"
    fake_python.write_text(f"#!/usr/bin/env bash\necho \"${{AI_AUDIT_OPSEC_DENYLIST:-}}\" > '{built}'\n", encoding="utf-8")
    fake_python.chmod(0o755)
    env = {**{k: v for k, v in os.environ.items() if k != "AI_AUDIT_OPSEC_DENYLIST"},
           **{k: names.get(v, "") for k, v in build["env"].items()},
           "PATH": f"{tmp_path}:{os.environ.get('PATH', '')}", "RUNNER_TEMP": str(tmp_path)}
    proc = subprocess.run(["bash", "-eo", "pipefail", "-c", build["run"]], env=env, capture_output=True, text=True,
                          timeout=15, check=False)
    assert (proc.returncode == 0, built.exists()) == (builds, builds), proc.stdout + proc.stderr
    if denylist:
        assert Path(built.read_text(encoding="utf-8").strip()).read_text(encoding="utf-8") == f"{denylist}\n"
