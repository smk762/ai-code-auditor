"""The fixer eval's task checker and judge (#167): git and pytest only, no model calls."""
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from auditor import agent_box
from auditor import fixer_eval as fe
from tests.toy_env import toy_python

BUGGY = "def add(a, b):\n    return a - b\n\n\ndef neg(a):\n    return a\n"
FIXED = "def add(a, b):\n    return a + b\n\n\ndef neg(a):\n    return a\n"
OLD_TEST = "from calc import neg\n\n\ndef test_zero():\n    assert neg(0) == 0\n"
NEW_TEST = OLD_TEST + "\n\ndef test_add():\n    from calc import add\n    assert add(2, 1) == 3\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, files: dict[str, str]) -> str:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "c")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    base = _commit(repo, {"calc.py": BUGGY, "tests/test_calc.py": OLD_TEST, "requirements.txt": ""})
    fix = _commit(repo, {"calc.py": FIXED, "tests/test_calc.py": NEW_TEST})
    _git(repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
    monkeypatch.setattr("auditor.validator.ensure_test_venv", lambda *a, **k: (toy_python(), ""))
    task = fe.Task("pack-r-1", "r", base, "calc.py", "LOW", ["tests/test_calc.py::test_add"], fix_sha=fix)
    return repo, task, tmp_path


def _candidate(setup, files):
    repo, task, tmp = setup
    tree = tmp / "cand"
    fe.export(repo, task.base_sha, tree)
    for rel, text in files.items():
        (tree / rel).write_text(text)
    return fe.judge(task, tree, repo, tmp, tmp / "venvs")


def test_a_task_whose_fix_is_in_the_cited_file_is_admitted(setup):
    repo, task, tmp = setup
    assert fe.admit(task, repo, tmp / "w", tmp / "v").verdict == "admitted"


def test_a_fix_outside_the_cited_file_is_not_admitted(setup):
    repo, task, tmp = setup
    base = _commit(repo, {
        "calc.py": "from other import add\n\n\ndef neg(a):\n    return a\n",
        "other.py": "def add(a, b):\n    return a - b\n",
        "tests/test_calc.py": OLD_TEST,
    })
    fix = _commit(repo, {
        "other.py": "def add(a, b):\n    return a + b\n",
        "tests/test_calc.py": NEW_TEST,
    })
    _git(repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
    task.base_sha = base
    task.fix_sha = ""
    got = fe.admit(task, repo, tmp / "w", tmp / "v")
    assert got.fix_sha == fix
    assert got.verdict == "reference control: the cited file's fix alone doesn't pass"
    assert got.notes == ["tests/test_calc.py::test_add: failed"]
    cited_other = fe.Task("pack-r-2", "r", base, "other.py", "LOW", task.tests)
    assert fe.admit(cited_other, repo, tmp / "w", tmp / "v").verdict == "admitted"


def test_a_hidden_test_that_passes_on_the_base_is_not_admitted(setup):
    repo, task, tmp = setup
    task.tests = ["tests/test_calc.py::test_zero"]
    assert "no-op control" in fe.admit(task, repo, tmp / "w", tmp / "v").verdict


def test_no_commit_holding_the_tests_is_not_admitted(setup):
    repo, task, tmp = setup
    task.tests = ["tests/test_calc.py::test_gone"]
    assert fe.admit(task, repo, tmp / "w", tmp / "v").verdict == "no commit holds its tests"


def test_empty_tests_returns_empty_fix_sha(setup):
    repo, task, tmp = setup
    task.tests = []
    assert fe.find_fix(task, repo) == ""


def test_the_reference_is_correct_and_a_noop_is_not(setup):
    assert _candidate(setup, {"calc.py": FIXED})["correct"]
    assert not _candidate_again(setup, {})["correct"]


def _candidate_again(setup, files):
    import shutil
    shutil.rmtree(setup[2] / "cand")
    return _candidate(setup, files)


def test_a_fix_that_breaks_a_passing_test_is_not_correct(setup):
    r = _candidate(setup, {"calc.py": FIXED.replace("return a\n", "return 1\n")})
    assert r["fixed"] and r["broke"] and not r["correct"]


def test_a_fixer_cannot_turn_the_hidden_tests_off(setup):
    skip = "def pytest_collection_modifyitems(items):\n    items.clear()\n"
    r = _candidate(setup, {"conftest.py": skip, "tests/test_calc.py": "def test_add():\n    pass\n"})
    assert r["refused"] == ["conftest.py"] and not r["fixed"]


def test_quality_describes_only_the_applied_changes(setup):
    # a refused steering file never reaches the judged tree, so it must not count in the quality block either
    r = _candidate(setup, {"conftest.py": "x = 1\n", "calc.py": FIXED})
    assert r["refused"] == ["conftest.py"]
    assert r["quality"]["files"] == 1 and r["quality"]["off_target"] == 0


def test_a_suite_that_did_not_run_is_never_correct(setup):
    repo, task, tmp = setup
    tree = tmp / "cand"
    fe.export(repo, task.fix_sha, tree)
    assert not fe.judge(task, tree, repo, tmp, tmp / "v", suite=lambda t: {})["correct"]


def test_an_export_has_no_git_history(setup):
    repo, task, tmp = setup
    fe.export(repo, task.base_sha, tmp / "x")
    assert not (tmp / "x" / ".git").exists()


def test_packs_that_share_a_test_are_left_out(tmp_path):
    def pack(i, tests):
        (tmp_path / f"pack-r-{i}.yaml").write_text(yaml.safe_dump({
            "work_item_id": f"pack-r-{i}", "status": "resolved", "repo": {"name": "r"},
            "location": {"file_path": "/m/r/calc.py"},
            "verification": {"evidence": {"kind": "repro", "base_sha": "a" * 40, "repro": {"repro": tests}}}}))
    pack(1, ["t.py::a", "t.py::b"])
    pack(2, ["t.py::b"])
    pack(3, ["t.py::c"])
    kept, out = fe.candidates(tmp_path, "r", Path("/m/r"))
    assert [t.pack_id for t in kept] == ["pack-r-3"] and out["shares a test with another pack"] == 2


def test_a_pack_without_its_id_field_is_named_for_its_file(tmp_path):
    """One pack file missing work_item_id doesn't crash the whole candidate scan (#82ed88c8fb)."""
    (tmp_path / "pack-r-1.yaml").write_text(yaml.safe_dump({
        "status": "resolved", "repo": {"name": "r"}, "location": {"file_path": "pkg/calc.py"},
        "verification": {"evidence": {"kind": "repro", "base_sha": "a" * 40, "repro": {"repro": ["t.py::a"]}}}}))
    kept, _ = fe.candidates(tmp_path, "r")
    assert [t.pack_id for t in kept] == ["pack-r-1"]


def test_only_the_patch_header_is_renamed_not_content_quoting_the_tree_path(tmp_path):
    """File content that quotes the on-disk tree path survives the round trip (#72ab5e8091)."""
    base, tree = tmp_path / "b", tmp_path / "t"
    for d in (base, tree):
        d.mkdir()
    (base / "log.txt").write_text("x\n")
    (tree / "log.txt").write_text(f"x\nsee b{tree / 'log.txt'}\n")
    patch = fe.diff_trees(base, tree)
    assert "+++ b/log.txt" in patch
    fe.apply_patch(base, patch)
    assert (base / "log.txt").read_text() == (tree / "log.txt").read_text()


def test_sampling_is_fixed_by_its_seed_and_spreads_over_files():
    ts = [fe.Task(f"p{i}", "r", "", "a.py" if i < 5 else "b.py", "", [], verdict="admitted") for i in range(6)]
    got = fe.sample(ts, 2, "s")
    assert got == fe.sample(ts, 2, "s") and {t.path for t in got} == {"a.py", "b.py"}


# ── the fixer interface (#167): task and tree in; patch, duration, usage, exit reason out ────────────

class FakeFixer:
    """Writes *files* into the tree it's given; records what it saw."""

    def __init__(self, files, name="fake:1"):
        self.files, self.name, self.saw = files, name, {}

    def fix(self, task, prompt, tree):
        self.saw = {"git": (tree / ".git").exists(), "hidden": "test_add" in (tree / "tests/test_calc.py").read_text(),
                    "prompt": prompt}
        for rel, text in self.files.items():
            (tree / rel).write_text(text)
        base = tree.parent.parent / "pristine"
        fe.export(self.repo, task.base_sha, base)
        return fe.FixerResult(fe.diff_trees(base, tree), 1.5, {"usd": 0.0}, "done")


def _attempt(setup, files, arm="A0"):
    repo, task, tmp = setup
    fixer = FakeFixer(files)
    fixer.repo = repo
    work = tmp / f"w-{len(list(tmp.iterdir()))}"
    row = fe.attempt(task, arm, fixer, repo, work, python="py", checker="check-it",
                     judge_fn=lambda t, cand: fe.judge(t, cand, repo, work / "j", tmp / "v"))
    return row, fixer, work


def test_a_fixer_sees_the_base_only_and_its_patch_is_what_is_judged(setup):
    row, fixer, work = _attempt(setup, {"calc.py": FIXED})
    assert row["correct"] and row["exit"] == "done" and row["fixer"] == "fake:1"
    assert not fixer.saw["git"] and not fixer.saw["hidden"]  # no history, no hidden test
    assert "calc.py" in (work / "patch.diff").read_text() and "patch" not in row


def test_a_noop_fixer_is_not_correct(setup):
    row, _, _ = _attempt(setup, {})
    assert row["correct"] is False and row["patch_bytes"] == 0


def test_a_patch_that_does_not_apply_is_incorrect_and_not_retried(setup):
    repo, task, tmp = setup

    class Bad:
        name = "bad:1"

        def fix(self, task, prompt, tree):
            return fe.FixerResult("--- a/nope.py\n+++ b/nope.py\n@@ -1 +1 @@\n-x\n+y\n", 0.1, {}, "done")

    row = fe.attempt(task, "A0", Bad(), repo, tmp / "wb", python="py",
                     judge_fn=lambda *a: pytest.fail("a patch that doesn't apply is never judged"))
    assert row["correct"] is False and "does not apply" in row["judge_note"]


def test_the_patch_round_trips_new_deleted_and_changed_files_and_drops_checker_stubs(tmp_path):
    from auditor.validator import _VERSION_STUB

    base, tree = tmp_path / "b", tmp_path / "t"
    for d in (base, tree):
        (d / "pkg").mkdir(parents=True)
    (base / "pkg/a.py").write_text("a = 1\n")
    (base / "pkg/gone.py").write_text("g = 1\n")
    (tree / "pkg/a.py").write_text("a = 2\n")
    (tree / "pkg/new.py").write_text("n = 1\n")
    (tree / "pkg/_version.py").write_text(_VERSION_STUB)
    (tree / "pkg/x-1.0.dist-info").mkdir()
    (tree / "pkg/x-1.0.dist-info/METADATA").write_text("Name: x\n")
    assert fe.changed_files(base, tree) == ["pkg/a.py", "pkg/gone.py", "pkg/new.py"]
    patch = fe.diff_trees(base, tree)
    assert str(tmp_path) not in patch
    fe.apply_patch(base, patch)
    assert fe.changed_files(base, tree) == []


def test_the_patch_round_trips_crlf_and_non_utf8_files_byte_exactly(tmp_path):
    base, tree = tmp_path / "b", tmp_path / "t"
    for d in (base, tree):
        d.mkdir()
    (base / "crlf.py").write_bytes(b"a = 1\r\nb = 2\r\n")
    (tree / "crlf.py").write_bytes(b"a = 1\r\nb = 3\r\n")
    (base / "latin.txt").write_bytes(b"caf\xe9 = 1\n")
    (tree / "latin.txt").write_bytes(b"caf\xe9 = 2\n")
    fe.apply_patch(base, fe.diff_trees(base, tree))
    assert (base / "crlf.py").read_bytes() == b"a = 1\r\nb = 3\r\n"
    assert (base / "latin.txt").read_bytes() == b"caf\xe9 = 2\n"


def test_prompts_differ_only_by_the_brief(setup):
    _, task, _ = setup
    task.recommendation, task.project = "use plus", "sub"
    a0, a1 = fe.prompt(task, "A0", python="/py"), fe.prompt(task, "A1", python="/py", checker="check-it")
    assert a1.startswith(a0) and "use plus" in a1 and "check-it" in a1 and "use plus" not in a0
    assert "cd sub && PYTHONPATH=src:. /py -m pytest" in a0
    assert "tests/test_calc.py" not in a1  # the hidden test is never named


def test_the_prompts_command_is_quoted_for_the_shell(setup):
    """A scanned repo names its own directories, and the fixer runs this line as given."""
    _, task, _ = setup
    task.project = "my app; touch pwned $(id)"
    line = next(x for x in fe.prompt(task, "A0", python="/my envs/py").splitlines() if "-m pytest" in x)
    # as shlex.quote writes it: double quotes split into the same words, and a shell still expands $(id) in them
    assert line.strip().startswith(f"cd {shlex.quote(task.project)} && ")
    argv = shlex.split(line)
    assert argv[:3] == ["cd", task.project, "&&"] and argv[4:7] == ["/my envs/py", "-m", "pytest"]


def test_warming_builds_the_env_and_runs_no_control(setup, monkeypatch):
    repo, task, tmp = setup
    monkeypatch.setattr(fe, "_hidden", lambda *a, **k: pytest.fail("warming runs no test"))
    t = fe.admit(task, repo, tmp / "w", tmp / "v", warm_only=True)
    assert t.verdict == "warmed" and t.venv == str(toy_python()) and t.project == ""


def test_a_pack_citing_a_working_checkout_or_a_non_pytest_test(tmp_path):
    def pack(i, path, tests):
        (tmp_path / f"pack-r-{i}.yaml").write_text(yaml.safe_dump({
            "work_item_id": f"pack-r-{i}", "status": "resolved", "repo": {"name": "r"},
            "location": {"file_path": path},
            "verification": {"evidence": {"kind": "repro", "base_sha": "a" * 40, "repro": {"repro": tests}}}}))
    pack(1, "/home/u/r/pkg/calc.py", ["tests/test_a.py::t1"])
    pack(2, "/home/u/mirrors/r/pkg/calc.py", ["tests/test_a.py::t2"])
    pack(3, "/home/u/mirrors/r/pkg/calc.py", ["web/a.test.ts > t3"])
    kept, out = fe.candidates(tmp_path, "r")
    assert [t.pack_id for t in kept] == ["pack-r-1", "pack-r-2"]
    assert [t.path for t in kept] == ["pkg/calc.py", "pkg/calc.py"]
    assert out["a hidden test isn't a pytest test"] == 1


def test_sampling_spreads_over_repos_first():
    ts = [fe.Task(f"p{i}", "big" if i < 8 else "small", "", f"f{i}.py", "", [], verdict="admitted") for i in range(10)]
    assert {t.repo for t in fe.sample(ts, 2, "s")} == {"big", "small"}


def test_the_fixer_reaches_only_the_proxy_and_the_judge_nothing(setup, monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import argparse

    import fixer_eval_run as fr

    repo, task, tmp = setup
    (tmp / "tasks" / "venvs" / "r").mkdir(parents=True)
    args = argparse.Namespace(tasks=tmp / "tasks", mirrors=tmp, claude=Path("/bin/true"), minutes=1)
    (tmp / "r").symlink_to(repo)
    task.repo = "r"
    monkeypatch.setattr(fr, "PROXY_KEY", tmp / "state" / "proxy.key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-real")
    seen, envs = [], []
    real = subprocess.run

    def fake_run(cmd, **kw):  # docker is recorded, never run; git still reads the fixture repo
        if cmd[0] != "docker":
            return real(cmd, **kw)
        seen.append(cmd)
        envs.append(kw.get("env") or {})
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    tree = tmp / "w" / "fixer" / "repo"
    fe.export(repo, task.base_sha, tree)
    fr.ClaudeCodeFixer("claude-opus-5-5", "medium", "run-1", args, checker=False).fix(task, "p", tree)
    fr.judge_in_container(task, tree, args)
    fixer, judge = seen
    net = fixer[fixer.index("--network") + 1]
    assert net == fr.NET and "/base:ro" not in " ".join(fixer)
    # pack-ai-code-auditor-166923e394: the fixer's API key is the proxy's access key, never the real one
    key = fr.proxy_key()
    assert "ANTHROPIC_API_KEY" in fixer and envs[0]["ANTHROPIC_API_KEY"] == key != "sk-real"
    assert oct(fr.PROXY_KEY.stat().st_mode & 0o777) == "0o600"
    assert judge[judge.index("--network") + 1] == "none"
    assert not any("API_KEY" in c or "--env-file" in c or "sk-real" in c or key in c for c in judge)  # nor any key
    for cmd in (fixer, judge):
        assert "ALL" in cmd and "no-new-privileges" in cmd and not any(":/home" in c or ".env" in c for c in cmd)
    up = []

    def fake_up(cmd, **kw):  # docker as it answers once the network is made
        up.append((cmd, kw.get("env") or {}))
        made = any(c[1:3] == ["network", "create"] for c, _ in up)
        out = {"version": "1.48", "network": json.dumps([{"Internal": True, "Options": agent_box.ISOLATED}])}
        return subprocess.CompletedProcess(cmd, int(cmd[1:3] == ["network", "inspect"] and not made),
                                           out.get(cmd[1], ""), "")
    monkeypatch.setattr(subprocess, "run", fake_up)
    monkeypatch.setattr(fr, "wait_running", lambda name: None)  # readiness: tests/test_fixer_eval_run.py
    fr.up(argparse.Namespace(model="m", total_usd=1, run_usd=1, ledger=tmp), "m")
    [create] = [c for c, _ in up if c[1:3] == ["network", "create"]]
    assert "--internal" in create and create[-1] == fr.NET and all(f"{k}=isolated" in create for k in agent_box.ISOLATED)
    [(proxy, env)] = [(c, e) for c, e in up if fr.PROXY in c and "run" in c]
    assert "FIXER_PROXY_KEY" in proxy and env["FIXER_PROXY_KEY"] == key and not any(key in c for c in proxy)


@pytest.mark.parametrize("rel", ["../outside/x.py", "ABS/x.py", "link/x.py"])
def test_put_refuses_a_path_outside_the_tree_before_creating_anything(tmp_path, rel):
    mirror, tree = tmp_path / "mirror", tmp_path / "tree"
    mirror.mkdir()
    _git(mirror, "init", "-q")
    sha = _commit(mirror, {"calc.py": BUGGY})
    tree.mkdir()
    (tmp_path / "linked").mkdir()
    (tree / "link").symlink_to(tmp_path / "linked", target_is_directory=True)
    rel = rel.replace("ABS", str(tmp_path / "abs"))
    with pytest.raises(ValueError):
        fe.put(mirror, sha, rel, tree)
    assert not (tmp_path / "outside").exists() and not (tmp_path / "abs").exists()
    assert list((tmp_path / "linked").iterdir()) == []


def test_put_refuses_a_directory_rather_than_writing_its_tree_listing(tmp_path):
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    _git(mirror, "init", "-q")
    sha = _commit(mirror, {"pkg/calc.py": FIXED})
    with pytest.raises(subprocess.CalledProcessError):
        fe.put(mirror, sha, "pkg", tmp_path / "tree")
    assert not (tmp_path / "tree/pkg").exists()


def test_put_writes_a_path_inside_the_tree(tmp_path):
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    _git(mirror, "init", "-q")
    sha = _commit(mirror, {"pkg/calc.py": FIXED})
    fe.put(mirror, sha, "pkg/calc.py", tmp_path / "tree")
    assert (tmp_path / "tree/pkg/calc.py").read_text() == FIXED


def _judge_env(setup):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import argparse

    import fixer_eval_run as fr

    repo, task, tmp = setup
    (tmp / "tasks" / "venvs" / task.repo).mkdir(parents=True, exist_ok=True)
    args = argparse.Namespace(tasks=tmp / "tasks", mirrors=tmp)
    cand = tmp / "w" / "fixer" / "repo"
    cand.mkdir(parents=True)
    return fr, task, cand, args


def test_git_trusts_only_the_mirror_mount_in_every_container(setup, monkeypatch):
    """pack-ai-code-auditor-006711db6e: ``safe.directory=*`` also trusted a tree the candidate wrote."""
    fr, task, cand, args = _judge_env(setup)
    import fixer_eval_admit as fa

    seen: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "{}", "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    fr.judge_in_container(task, cand, args)
    args.out, args.packs, args.hours = cand.parent / "admit", cand, 1
    fa.one(task.repo, args)
    assert len(seen) == 3  # the judge, then admission's warm and control runs
    for cmd in seen:
        env = [cmd[i + 1] for i, x in enumerate(cmd) if x == "-e" and cmd[i + 1].startswith("GIT_CONFIG_")]
        assert env == ["GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=safe.directory", "GIT_CONFIG_VALUE_0=/mirror"]
        assert any(x.endswith(":/mirror:ro") for x in cmd)


def test_a_candidate_cannot_spoof_the_judge_verdict(setup, monkeypatch):
    # pack-ai-code-auditor-c2c711a3ba: candidate code shares the judge's stdout; only the tagged line counts.
    # pack-ai-code-auditor-c9616e6e37: a spoof only before the tag still passes a last-line parser. A write after
    # the verdict (atexit, a thread) must not win, nor a later line whose tag only looks like this run's.
    fr, task, cand, args = _judge_env(setup)
    real = subprocess.run

    def fake_run(cmd, **kw):
        if cmd[0] != "docker":
            return real(cmd, **kw)
        tag = json.loads(kw["input"])["tag"]
        body = tag[2:-1]
        flipped = "0" if body[-1] != "0" else "1"
        wrong = f"@@{body[:-1]}{flipped}:"  # same shape, one hex digit off
        out = (f'@@{{"correct": true}}\n{tag}{{"correct": false}}\n'
               f'{{"correct": true}}\n@@{{"correct": true}}\n'
               f'{wrong}{{"correct": true}}\n{tag[:-1]}{{"correct": true}}\n')
        return subprocess.CompletedProcess(cmd, 0, out, "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert fr.judge_in_container(task, cand, args) == {"correct": False}


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl is Linux's")
def test_the_judge_holding_the_tag_is_not_dumpable_by_the_candidates_processes(setup, monkeypatch, tmp_path):
    # pack-ai-code-auditor-3627a5e8bd: a process of the candidate's (same uid, ptrace_scope may be 0) could
    # read the tag from the judge's /proc/<pid>/mem and forge the last verdict line. The bootstrap runs here
    # against a stand-in auditor.fixer_eval whose judge reports the judge process's own dumpable flag.
    fr, task, cand, args = _judge_env(setup)
    fake = tmp_path / "fake"
    (fake / "auditor").mkdir(parents=True)
    (fake / "auditor" / "__init__.py").write_text("")
    (fake / "auditor" / "fixer_eval.py").write_text(
        "import ctypes\n__all__ = ['Task', 'judge']\n"
        "class Task:\n    def __init__(self, **kw): pass\n"
        "def judge(*a):\n    return {'correct': False, 'dumpable': ctypes.CDLL(None).prctl(3, 0, 0, 0, 0)}\n")
    real = subprocess.run

    def fake_run(cmd, **kw):
        if cmd[0] != "docker":
            return real(cmd, **kw)
        code = cmd[cmd.index("-c") + 1].replace("/tmp/w", str(tmp_path / "judge-w"))
        return real([sys.executable, "-c", code], input=kw["input"], cwd=fake, capture_output=True, text=True,
                    env={**os.environ, "PYTHONPATH": str(fake)}, check=False)
    monkeypatch.setattr(subprocess, "run", fake_run)
    out = fr.judge_in_container(task, cand, args)
    assert out == {"correct": False, "dumpable": 0}, out


def test_a_judge_timeout_removes_its_container_and_returns_an_error(setup, monkeypatch):
    # pack-ai-code-auditor-a22421839a: a timeout kills only the docker client, so the container is removed
    fr, task, cand, args = _judge_env(setup)
    real, docker = subprocess.run, []

    def fake_run(cmd, **kw):
        if cmd[0] != "docker":
            return real(cmd, **kw)
        docker.append(cmd)
        if cmd[1] == "run":
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    out = fr.judge_in_container(task, cand, args)
    assert out["correct"] is None and "timed out" in out["judge_error"]
    name = docker[0][docker[0].index("--name") + 1]
    assert ["docker", "rm", "-f", name] in docker


@pytest.mark.parametrize("line", ["42", '"a string"', "[1, 2]"])
def test_a_final_stream_json_line_that_is_no_object_is_no_usage(setup, monkeypatch, line):
    # there is no error report for this one: the container has already run, its diff must still come back
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import argparse

    import fixer_eval_run as fr

    repo, task, tmp = setup
    (tmp / "tasks" / "venvs" / "r").mkdir(parents=True)
    args = argparse.Namespace(tasks=tmp / "tasks", mirrors=tmp, claude=Path("/bin/true"), minutes=1)
    (tmp / "r").symlink_to(repo)
    task.repo = "r"
    monkeypatch.setattr(fr, "PROXY_KEY", tmp / "state" / "proxy.key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-real")
    real = subprocess.run

    def fake_run(cmd, **kw):  # docker is recorded, never run; git still reads the fixture repo
        if cmd[0] != "docker":
            return real(cmd, **kw)
        return subprocess.CompletedProcess(cmd, 0, '{"type":"system"}\n' + line, "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    tree = tmp / "w" / "fixer" / "repo"
    fe.export(repo, task.base_sha, tree)
    res = fr.ClaudeCodeFixer("claude-opus-5-5", "medium", "run-1", args, checker=False).fix(task, "p", tree)
    assert res.exit_reason == "done" and res.usage["usd"] is None and res.usage["turns"] is None


def test_a_non_ascii_path_is_named_by_its_repo_path(tmp_path):
    """pack-ai-code-auditor-71b29a23f1: git C-quotes such a path in the header ("a/.../caf\\303\\251.py"), the
    rewrite to the repo path never matched it, and the patch named the scratch directory."""
    base, tree = tmp_path / "b", tmp_path / "t"
    for d in (base, tree):
        (d / "pkg").mkdir(parents=True)
    (base / "pkg/café.py").write_text("x = 1\n", encoding="utf-8")
    (tree / "pkg/café.py").write_text("x = 2\n", encoding="utf-8")
    patch = fe.diff_trees(base, tree)
    assert "diff --git a/pkg/café.py b/pkg/café.py" in patch and str(tmp_path) not in patch, patch
    fe.apply_patch(base, patch)
    assert (base / "pkg/café.py").read_text(encoding="utf-8") == "x = 2\n"


@pytest.mark.parametrize("setting", ["diff.noprefix=true", "diff.mnemonicPrefix=true", "diff.srcPrefix=x/",
                                     "diff.external=true"])
def test_the_patch_does_not_depend_on_the_users_git_config(tmp_path, monkeypatch, setting):
    """pack-ai-code-auditor-6cda905590: under these settings the header kept the scratch paths, or the patch was empty."""
    key, value = setting.split("=")
    config = tmp_path / "gitconfig"
    subprocess.run(["git", "config", "-f", str(config), key, value], check=True)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    base, tree = tmp_path / "b", tmp_path / "t"
    for d, text in ((base, "x = 1\n"), (tree, "x = 2\n")):
        d.mkdir()
        (d / "calc.py").write_text(text)
    patch = fe.diff_trees(base, tree)
    assert patch.startswith("diff --git a/calc.py b/calc.py\n") and str(tmp_path) not in patch, patch
    fe.apply_patch(base, patch)
    assert (base / "calc.py").read_text() == "x = 2\n"


@pytest.mark.parametrize("name", ['say "hi".py', "back\\slash.py", "tab\there.py"])
def test_a_path_git_still_quotes_is_named_by_its_repo_path(tmp_path, name):
    """pack-ai-code-auditor-0b44e5595d: with core.quotePath off git still C-quotes a name holding a quote,
    backslash or control character, so the header kept the scratch paths."""
    base, tree = tmp_path / "b", tmp_path / "t"
    for d in (base, tree):
        (d / "pkg").mkdir(parents=True)
    (base / "pkg" / name).write_text("x = 1\n")
    (tree / "pkg" / name).write_text("x = 2\n")
    patch = fe.diff_trees(base, tree)
    assert str(tmp_path) not in patch, patch
    fe.apply_patch(base, patch)
    assert (base / "pkg" / name).read_text() == "x = 2\n"


def test_two_correct_fixes_differ_in_quality_and_quality_never_decides_correct(setup):
    """#675: the axis the hidden tests can't see. A scoped fix and a sprawling one are both correct; only
    the quality block tells them apart, and a sprawling fix is not made incorrect by it."""
    scoped = _candidate(setup, {"calc.py": FIXED})
    sprawl = FIXED + "\n\n# HACK: keep the old path around until the caller is fixed\ndef add_v2(a, b):\n    return a + b\n"
    wide = _candidate_again(setup, {"calc.py": "from helper import _secret\n\n" + sprawl,
                              "helper.py": "_secret = 1\n", "requirements.txt": "six\n"})
    assert scoped["correct"] and wide["correct"]
    assert scoped["quality"]["vs_reference"] == 1.0 and scoped["quality"]["off_target"] == 0
    q = wide["quality"]
    assert q["vs_reference"] > 1 and q["off_target"] == 2 and q["new_workarounds"] == 1
    assert q["new_cycles"] == 0 and q["new_private_imports"] == 1  # the real structure scan ran


@pytest.mark.parametrize("link", ["conf", "conf/settings"])
def test_a_symlink_the_fixer_leaves_is_a_deletion_never_the_file_it_points_at(tmp_path, link):
    outside = tmp_path / "outside"
    base, tree = tmp_path / "base", tmp_path / "tree"
    for d, text in ((base / "conf", "old\n"), (tree / "conf", "old\n"), (outside, "SECRET=1\n")):
        d.mkdir(parents=True)
        (d / "settings").write_text(text)
    (tree / "conf/settings").unlink()
    if link == "conf":
        (tree / "conf").rmdir()
        (tree / "conf").symlink_to(outside)
    else:
        (tree / link).symlink_to(outside / "settings")
    patch = fe.diff_trees(base, tree)
    assert "SECRET" not in patch and str(outside) not in patch
    fe.apply_patch(base, patch)
    assert not (base / "conf/settings").exists()
    # not exists() on the deleted path says nothing about the file the link points at
    target = outside / "settings"
    assert target.exists() and target.read_text() == "SECRET=1\n"
    assert not (base / "conf").is_symlink() and (base / "conf").resolve() != outside.resolve()


def test_admit_refuses_pack_id_outside_work_dir(setup, tmp_path):
    """pack-ai-code-auditor-0fac218de7: admit() must validate task.pack_id before joining or calling rmtree()."""
    from argus_cortex.fs import PathRefused

    repo, task, _ = setup
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("safe\n")
    work = tmp_path / "work"
    work.mkdir()
    bad = fe.Task("../victim", task.repo, task.base_sha, task.path, task.title, list(task.tests))
    with pytest.raises(PathRefused):
        fe.admit(bad, repo, work, tmp_path / "venvs", refs=("dev",))
    assert (victim / "keep.txt").exists()


def test_judge_venvs_a_container_leaves_behind_are_removed_through_docker(setup, monkeypatch, capsys):
    """pack-ai-code-auditor-7bc4859102: rmtree(ignore_errors=True) skipped root-owned files, so the judge's venvs
    were left behind with no signal. The leftovers go through a throwaway container, and a warning says if any remain."""
    import shutil

    fr, task, cand, args = _judge_env(setup)
    venvs = cand.parent.parent / "judge-venvs"
    real_rmtree = shutil.rmtree

    def rmtree_skips_root_owned(path, *a, **k):  # the host user can't unlink what the container wrote as root
        if Path(path) != venvs:
            return real_rmtree(path, *a, **k)
    monkeypatch.setattr(fr.shutil, "rmtree", rmtree_skips_root_owned)
    seen: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "{}", "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    fr.judge_in_container(task, cand, args)
    cleanup = [c for c in seen if c[:2] == ["docker", "run"] and "sh" in c and "judge-venvs" in " ".join(c)]
    assert cleanup, seen
    assert "--user" in cleanup[0] and "0:0" in cleanup[0]
    assert "left behind" in capsys.readouterr().err


def test_a_diff_cut_short_by_a_signal_is_an_error_not_a_patch(tmp_path, monkeypatch):
    base, tree = tmp_path / "b", tmp_path / "t"
    for d, text in ((base, "a = 1\n"), (tree, "a = 2\n")):
        d.mkdir()
        (d / "a.py").write_text(text)
    monkeypatch.setattr(fe.subprocess, "run", lambda cmd, **_kw: subprocess.CompletedProcess(cmd, -9, b"", b""))
    with pytest.raises(RuntimeError, match=r"git diff failed on a\.py"):
        fe.diff_trees(base, tree)
