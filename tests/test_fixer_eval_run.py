"""scripts/fixer_eval_run.py: --up waits for the fixer proxy to be running (pack-ai-code-auditor-009a099471)."""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fixer_eval_run as fr

from auditor import agent_box, limits


def _network(cmd: list[str], options: dict[str, str] = agent_box.ISOLATED) -> str:
    """What docker prints for the calls that check the fixers' network; "" for any other."""
    if cmd[:2] == ["docker", "version"]:
        return "1.48\n"
    return json.dumps([{"Internal": True, "Options": options}]) if cmd[:3] == ["docker", "network", "inspect"] else ""


def _docker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, running: str) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        out = running if cmd[:2] == ["docker", "inspect"] else _network(cmd)
        err = "KeyError: 'ANTHROPIC_API_KEY'" if cmd[:2] == ["docker", "logs"] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr=err)

    monkeypatch.setattr(fr.subprocess, "run", fake_run)
    monkeypatch.setattr(fr.time, "sleep", lambda s: None)
    monkeypatch.setattr(fr, "PROXY_KEY", tmp_path / "proxy.key")
    return calls


def _args(tmp_path: Path) -> argparse.Namespace:
    return argparse.Namespace(total_usd=1.0, run_usd=0.5, ledger=tmp_path / "ledger")


def test_up_refuses_a_proxy_that_died_at_startup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _docker(monkeypatch, tmp_path, running="false\n")
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        fr.up(_args(tmp_path), "claude-opus-5-5")


def test_up_returns_once_the_proxy_stays_running(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = _docker(monkeypatch, tmp_path, running="true\n")
    clock = iter(range(100))
    monkeypatch.setattr(fr.time, "monotonic", lambda: float(next(clock)))
    fr.up(_args(tmp_path), "claude-opus-5-5")
    assert sum(c[:2] == ["docker", "inspect"] for c in calls) >= 2  # polled through the settle window


@pytest.mark.parametrize("there", [True, False])
def test_the_proxy_reads_the_hosts_own_spend_caps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, there: bool) -> None:
    """Without the mount the proxy meters against the default caps, whatever the host's own file says."""
    local = tmp_path / "limits" / "limits.yaml"
    local.parent.mkdir()
    if there:
        local.write_text("spend:\n  total_usd: 1\n", encoding="utf-8")
    monkeypatch.setenv(limits.LOCAL_ENV, str(local))
    calls = _docker(monkeypatch, tmp_path, running="true\n")
    monkeypatch.setattr(fr, "wait_running", lambda name: None)
    fr.up(_args(tmp_path), "claude-opus-5-5")
    [run] = [c for c in calls if c[:2] == ["docker", "run"]]
    assert (f"{local.parent}:/limits:ro" in run) is there
    assert (f"{limits.LOCAL_ENV}=/limits/limits.yaml" in run) is there


def test_up_refuses_a_broken_link_to_the_hosts_spend_caps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    link = tmp_path / "limits.yaml"
    link.symlink_to(tmp_path / "gone.yaml")
    monkeypatch.setenv(limits.LOCAL_ENV, str(link))
    calls = _docker(monkeypatch, tmp_path, running="true\n")
    with pytest.raises(limits.LimitsError, match="links to a file"):
        fr.up(_args(tmp_path), "claude-opus-5-5")
    assert not any(c[:2] == ["docker", "run"] for c in calls)


def test_up_refuses_a_network_with_a_host_address(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout=_network(cmd, {}), stderr="")

    monkeypatch.setattr(fr.subprocess, "run", fake_run)
    with pytest.raises(SystemExit, match=f"docker network rm {fr.NET}"):
        fr.up(_args(tmp_path), "claude-opus-5-5")
    # ["docker", "network", "rm", NET] has argv[1] == "network", so matching only argv[1] misses the rm
    # named in the SystemExit. Reject the sequence, not the second token alone.
    assert not [c for c in calls if "rm" in c or c[:2] == ["docker", "run"] or c[:3] == ["docker", "network", "rm"]]


@pytest.mark.parametrize("flags", [[], ["--up"]])
def test_a_paid_run_refuses_a_network_with_a_host_address(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                          flags: list[str]) -> None:
    """Without --up a run uses the network an earlier --up made, so it is checked there too, before any fixer starts."""
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout=_network(cmd, {}), stderr="")

    monkeypatch.setattr(fr.subprocess, "run", fake_run)
    monkeypatch.setattr(fr, "load_tasks", lambda _path: [])
    monkeypatch.setattr(fr, "pilot_per_run", lambda *_a: [0.1])
    loaded: list[str] = []
    monkeypatch.setattr(fr, "load_env_file", lambda: loaded.append("env"))
    with pytest.raises(SystemExit, match="gives the host an address"):
        fr.main(["--tasks", str(tmp_path), "--out", str(tmp_path / "o"), "--claude", "/bin/true", "--yes", *flags])
    # Same hole as up(): docker network rm is argv[1] == "network", which this allowlist would accept.
    assert {tuple(c[:3]) if c[1:2] == ["network"] else tuple(c[:2]) for c in calls} == {
        ("docker", "version"), ("docker", "network", "inspect")} and not (tmp_path / "o").exists()
    assert loaded == (["env"] if flags else [])  # --up mounts the limits file that .env may name


@pytest.mark.parametrize("fixers", ["claude-opus-5-5", "claude-opus-5-5:", ":medium", "a:low:x", "claude-opus-5-5:medium,"])
def test_a_fixer_without_its_effort_is_refused_at_the_command_line(capsys: pytest.CaptureFixture[str], fixers: str) -> None:
    """Read later, it would crash the run once the proxy is up and other fixers may have been paid for."""
    with pytest.raises(SystemExit) as stopped:
        fr.parse(["--tasks", "t", "--out", "o", "--claude", "c", "--fixers", fixers])
    assert stopped.value.code == 2 and "is not model:effort" in capsys.readouterr().err


def test_several_fixers_are_taken() -> None:
    pairs = "claude-opus-5-5:medium,claude-haiku-5-5:low"
    assert fr.parse(["--tasks", "t", "--out", "o", "--claude", "c", "--fixers", pairs]).fixers == pairs


def test_a_network_docker_could_not_make_is_reported_with_dockers_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd, **kw):
        if cmd[1] == "version":
            return subprocess.CompletedProcess(cmd, 0, stdout="1.48\n", stderr="")
        if kw.get("check"):
            raise subprocess.CalledProcessError(1, cmd, stderr="all predefined address pools have been fully subnetted\n")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(fr.subprocess, "run", fake_run)
    with pytest.raises(SystemExit, match="fully subnetted"):
        fr.network()


def _venv_task(tmp_path: Path, venv: str):
    import types
    cache = tmp_path / "tasks" / "venvs" / "r"
    (cache / ".venv-abc" / "bin").mkdir(parents=True)
    (cache / ".uv-python").mkdir()
    (cache / ".venv-other").mkdir()
    return argparse.Namespace(tasks=tmp_path / "tasks"), types.SimpleNamespace(repo="r", venv=venv), cache


def _record_copies(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, Path]]:
    copies: list[tuple[Path, Path]] = []
    monkeypatch.setattr(fr.shutil, "copytree", lambda src, dst, **kw: copies.append((Path(src), Path(dst))))
    return copies


def test_venv_copy_takes_an_absolute_env_relative_to_the_cache(monkeypatch: pytest.MonkeyPatch,
                                                               tmp_path: Path) -> None:
    """pack-ai-code-auditor-7c5e7f0c81: an absolute task.venv (as _record_env writes for an interpreter it can't
    relate to the cache) gave the name "/", so the copy targeted the filesystem root and missed the env."""
    args, task, cache = _venv_task(tmp_path, "")
    task.venv = str(cache / ".venv-abc" / "bin" / "python")
    copies = _record_copies(monkeypatch)
    dest = tmp_path / "out"
    fr.venv_copy(args, task, dest)
    assert sorted(d.name for _, d in copies) == [".uv-python", ".venv-abc"]
    assert all(d.parent == dest and s.parent == cache for s, d in copies)


@pytest.mark.parametrize("venv", ["/usr/bin/python3", "../../etc/x", "/"])
def test_venv_copy_refuses_an_env_outside_the_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                    venv: str) -> None:
    args, task, _ = _venv_task(tmp_path, venv)
    copies = _record_copies(monkeypatch)
    with pytest.raises(ValueError, match="outside"):
        fr.venv_copy(args, task, tmp_path / "out")
    assert copies == []


def test_docker_commands_pass_a_subprocess_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """pack-ai-code-auditor-880625671d: docker calls in up(), wait_running() and image_id() must pass a timeout."""
    seen: list[tuple[list[str], float | None]] = []

    def fake_run(cmd, **kw):
        seen.append((list(cmd), kw.get("timeout")))
        out = "true\n" if cmd[:2] == ["docker", "inspect"] else _network(cmd) or "sha256:abc\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(fr.subprocess, "run", fake_run)
    monkeypatch.setattr(fr.time, "sleep", lambda s: None)
    monkeypatch.setattr(fr, "PROXY_KEY", tmp_path / "proxy.key")
    clock = iter(range(100))
    monkeypatch.setattr(fr.time, "monotonic", lambda: float(next(clock)))
    fr.up(_args(tmp_path), "claude-opus-5-5")
    assert fr.image_id() == "sha256:abc"
    assert seen and all(t is not None and t > 0 for _, t in seen), seen


def test_remove_tree_kills_timed_out_cleanup_container(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                       capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "venvs"
    path.mkdir()
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(fr.subprocess, "run", fake_run)
    monkeypatch.setattr(fr.shutil, "rmtree", lambda *args, **kwargs: None)
    fr.remove_tree(path)

    assert calls[0][:3] == ["docker", "run", "--rm"]
    assert "--name" in calls[0]
    name = calls[0][calls[0].index("--name") + 1]
    assert calls[1] == ["docker", "rm", "-f", name]
    assert f"warning: could not remove {path}" in capsys.readouterr().err


def test_image_id_raises_when_docker_inspect_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-7c1f5cc855: a failed docker image inspect must not return an empty id."""
    def fake_run(cmd, **kw):
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="Error: No such image: fixer-eval:pinned\n")

    monkeypatch.setattr(fr.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="No such image"):
        fr.image_id()


def test_proxy_key_rejects_an_empty_key_file(tmp_path: Path) -> None:
    path = tmp_path / "proxy.key"
    path.write_text("\n")
    path.chmod(0o600)
    with pytest.raises(ValueError, match="empty proxy key"):
        fr.proxy_key(path)


def test_proxy_key_creates_key_atomically_and_reuses_it(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "proxy.key"
    first = fr.proxy_key(path)
    assert first and fr.proxy_key(path) == first
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_proxy_key_loses_a_concurrent_create_without_crashing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "proxy.key"
    real_link = fr.os.link

    def concurrent_link(source, destination):
        path.write_text("winner")
        path.chmod(0o600)  # the winner creates its key 0600, as proxy_key does
        raise FileExistsError(destination)

    monkeypatch.setattr(fr.os, "link", concurrent_link)
    assert fr.proxy_key(path) == "winner"
    monkeypatch.setattr(fr.os, "link", real_link)


def test_proxy_key_refuses_a_key_other_users_can_read(tmp_path: Path) -> None:
    path = tmp_path / "proxy.key"
    path.write_text("secret", encoding="utf-8")
    path.chmod(0o644)
    with pytest.raises(ValueError, match="only its owner can read"):
        fr.proxy_key(path)
    path.chmod(0o600)
    assert fr.proxy_key(path) == "secret"


def test_proxy_key_does_not_follow_a_symlink_to_a_key(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.key"
    target.write_text("secret", encoding="utf-8")
    target.chmod(0o600)
    path = tmp_path / "proxy.key"
    path.symlink_to(target)
    with pytest.raises(OSError):
        fr.proxy_key(path)


def test_judge_bootstrap_makes_itself_non_dumpable_under_python_O(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # PYTHONOPTIMIZE drops asserts: the bootstrap's guard must run anyway, before the verdict tag is read
    calls: list[list[str]] = []
    real_run = subprocess.run  # fr.subprocess is the subprocess module itself: keep the probe below on the real one

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(fr, "venv_copy", lambda args, task, dest: tmp_path)
    monkeypatch.setattr(fr, "remove_tree", lambda path: None)
    monkeypatch.setattr(fr.subprocess, "run", fake_run)
    task = fr.Task(pack_id="p", repo="repo", base_sha="0" * 40, path="x.py", severity="LOW", tests=[])
    args = argparse.Namespace(tasks=tmp_path / "tasks", mirrors=tmp_path / "mirrors")
    fr.judge_in_container(task, tmp_path / "cand" / "tree", args)
    code = calls[0][-1]  # the bootstrap is the python -c argument
    prelude = code[: code.index("import sys")]
    probe = prelude + "\nprint(ctypes.CDLL(None, use_errno=True).prctl(3, 0, 0, 0, 0))\n"  # PR_GET_DUMPABLE
    out = real_run([sys.executable, "-O", "-c", probe], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "0"


def test_pilot_per_run_reads_a_ledger_whose_path_has_uri_characters(tmp_path: Path,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    # ? # and % in the path are URI syntax unless the path is percent-encoded first
    ledger = tmp_path / "led?ger#1%41.db"
    con = sqlite3.connect(ledger)
    con.execute("CREATE TABLE spend (lane TEXT, note TEXT, cost_usd REAL)")
    con.execute("INSERT INTO spend VALUES ('fixer_eval', 'run-1', 0.25)")
    con.commit()
    con.close()
    monkeypatch.setattr(fr.stats, "load", lambda path: [{"run": "run-1"}])
    assert fr.pilot_per_run(ledger, tmp_path / "pilot.jsonl") == [0.25]
    assert not (tmp_path / "led").exists()  # the read-only open did not reach for a different file


def test_scale_refuses_a_pilot_with_a_zero_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fr, "model_rates", lambda model: (0.0, 0.0) if model == fr.PILOT_MODEL else (1.0, 2.0))
    with pytest.raises(SystemExit, match="don't scale alike"):
        fr.scale("claude-sonnet-5-6")
