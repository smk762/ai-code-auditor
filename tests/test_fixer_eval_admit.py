"""scripts/fixer_eval_admit.py: a timeout or one repo's failure must not leak containers or end the run."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import fixer_eval_admit as fa  # noqa: E402


def test_a_timed_out_phase_removes_its_container_and_reports_the_repo(tmp_path, monkeypatch) -> None:
    # pack-ai-code-auditor-3718ace557
    docker = []

    def fake_run(cmd, **kw):
        docker.append(cmd)
        if cmd[1] == "run":
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    args = argparse.Namespace(out=tmp_path, packs=tmp_path, mirrors=tmp_path, hours=0.001)
    res = fa.one("r", args)
    assert res["repo"] == "r" and "timed out" in res["error"]
    name = docker[0][docker[0].index("--name") + 1]
    assert ["docker", "rm", "-f", name] in docker


def test_one_failing_repo_leaves_the_others_and_the_summary(tmp_path, monkeypatch, capsys) -> None:
    # pack-ai-code-auditor-e342f7a630
    def one(repo, args):
        if repo == "bad":
            raise OSError("mirror unreadable")
        return {"repo": repo, "verdicts": {}}
    monkeypatch.setattr(fa, "one", one)
    monkeypatch.setattr(sys, "argv", ["fixer_eval_admit.py", "--out", str(tmp_path), "--repos", "bad,good",
                                      "--jobs", "1"])
    fa.main()
    out = capsys.readouterr().out
    first, second = (json.loads(line) for line in out.splitlines()[:2])
    assert first["repo"] == "bad" and "mirror unreadable" in first["error"]
    assert second == {"repo": "good", "verdicts": {}}
    assert out.rstrip().endswith("{}")  # the summary still printed


def test_repos_are_stripped_and_each_runs_once(tmp_path, monkeypatch, capsys) -> None:
    # pack-ai-code-auditor-c4294f6a17: "--repos 'a, b,'" ran ' b' (no such mirror) and an empty name
    ran = []
    monkeypatch.setattr(fa, "one", lambda repo, args: ran.append(repo) or {"repo": repo, "verdicts": {}})
    monkeypatch.setattr(sys, "argv", ["fixer_eval_admit.py", "--out", str(tmp_path), "--repos", "a, b,,a ,",
                                      "--jobs", "1"])
    fa.main()
    assert ran == ["a", "b"]
