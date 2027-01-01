"""Whether a Claude session runs in the agent box, and what the box may reach, is decided in ``auditor/agent_box.py``.

That module waits for a person's merge; ``pack_loop.py``, which starts the sessions, changes several times a day and
doesn't. So nothing outside the module may set up a box, name its hosts or build its command, and the loop may start only
the command the module gives it. This file waits for a person too (``protected_paths.MERGE_POLICY``).

CI runs it once more without ``tests/conftest.py`` and ``pyproject.toml`` (``tests.yml``, "Run the held checks alone"), so a
change to either, which waits for nobody, can't leave it out. So no test here may use a fixture of the conftest.

It reads source, so it stops a way round that someone takes without thinking, not one built to hide (a name put together at
run time). Those are for review."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest
import yaml

from auditor import agent_box, autonomy, pack_loop
from tests.repo_files import repo_files

ROOT = Path(__file__).resolve().parents[1]
INSIDE = {"ensure_infra", "egress_hosts", "isolated_network", "prepare", "command", "box_env", "push_token",
          "bot_identity", "write_session_files", "Box"}
ALLOWED = {
    # the live isolation check starts boxes of its own to try to get out of them, with no credential in them
    # (and reads the network's, image's and proxy's state)
    "auditor/agent_box_probe.py": {"command", "box_env", "Box", "_docker"},
    # `ai-audit agent-box setup` and `check`, which a person runs: the network and proxy, by the module's own allowlist,
    # and whether the agent App's token can be minted
    # and `pack-loop --box`/`--no-box`, a person's choice for one run
    "cli.py": {"ensure_infra", "egress_hosts", "push_token", "bot_identity", "ENV_VAR"},
    # the offline fixer eval's own network, to its model proxy only
    "scripts/fixer_eval_run.py": {"isolated_network"},
}


def _uses(source: str) -> set[str]:
    """How a file reaches past the module's front door, under any alias: a name of :data:`INSIDE` or a private one that it
    calls, imports or hands on; ``*``; ``patched`` for a part of the module it replaces; ``alias`` for the module under a
    name this can't follow; ``ENV_VAR`` for the switch that turns the box off, by its name or its text."""
    parsed = ast.parse(source)
    up = {c: n for n in ast.walk(parsed) for c in ast.iter_child_nodes(n)}
    # a type hint sets nothing up, and a docstring may name the switch
    idle = {id(x) for n in ast.walk(parsed) for hint in (getattr(n, "annotation", None), getattr(n, "returns", None))
            if isinstance(hint, ast.AST) for x in ast.walk(hint)}
    idle |= {id(n.value) for n in ast.walk(parsed) if isinstance(n, ast.Expr)}
    aliases, got = {"agent_box"}, set()
    for n in ast.walk(parsed):
        if isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[-1] == "agent_box":
            got |= {a.name for a in n.names}
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            aliases |= {a.asname for a in n.names if a.asname and a.name.split(".")[-1] == "agent_box"}
    for n in ast.walk(parsed):
        if id(n) in idle:
            continue
        if isinstance(n, ast.Constant) and n.value == agent_box.ENV_VAR:
            got.add("ENV_VAR")
        if not (isinstance(n, ast.Name) and n.id in aliases or isinstance(n, ast.Attribute) and n.attr == "agent_box"):
            continue
        used = up[n]
        if not isinstance(used, ast.Attribute):
            got.add("alias")  # assigned, passed on, or read by getattr
        elif not isinstance(used.ctx, ast.Load):
            got.add("patched")
        elif not (used.attr == "ENV_VAR" and isinstance(up[used], ast.FormattedValue)):  # named in a message
            got.add(used.attr)
    return {g for g in got if g in INSIDE | {"*", "alias", "patched", "ENV_VAR"} or g.startswith("_") and g != "__file__"}


def test_only_the_module_sets_up_a_box() -> None:
    found = {f: used for p in repo_files("*.py", root=ROOT)
             if not (f := p.relative_to(ROOT).as_posix()).startswith("tests/") and f != "auditor/agent_box.py"
             and (used := _uses(p.read_text(encoding="utf-8")) - ALLOWED.get(f, set()))}
    assert not found, f"go through agent_box.open_box and agent_box.session_command: {found}"


@pytest.mark.parametrize("source", [
    "agent_box.ensure_infra(cfg, ['x'])", "from auditor.agent_box import prepare",
    "from auditor import agent_box as ab\nab.command(box, cfg, [], [])", "import auditor.agent_box\nauditor.agent_box.box_env(cfg)",
    "from auditor.agent_box import *", "agent_box._ensure_infra(cfg, [])", "from auditor.agent_box import _ensure_infra",
    "start = agent_box.command", "run(agent_box.command)", "b = agent_box\nb.command()", "getattr(agent_box, 'command')()",
    "agent_box.wanted = lambda: False", "from auditor import agent_box as ab\nab.FIXED_ENV = {}",
    "setattr(agent_box, 'wanted', f)", "from auditor.agent_box import ENV_VAR", "os.environ[agent_box.ENV_VAR] = '0'",
    "os.environ['AI_AUDIT_AGENT_BOX'] = '0'", "os.environ.update({'AI_AUDIT_AGENT_BOX': '0'})"])
def test_each_way_to_reach_past_it_is_seen(source: str) -> None:
    assert _uses(source)


@pytest.mark.parametrize("source", [
    "def f(box: agent_box.Box | None = None) -> agent_box.Box: ...", "box: agent_box.Box | None = None",
    "agent_box.open_box(repo)", "if agent_box.wanted(): agent_box.stop(box)", "raise agent_box.BoxRefused(x)",
    "why = f'turn it off ({agent_box.ENV_VAR}=0)'", '"""AI_AUDIT_AGENT_BOX"""', "Path(agent_box.__file__)"])
def test_its_front_door_is_open(source: str) -> None:
    assert not _uses(source)


def _run_session() -> ast.FunctionDef:
    parsed = ast.parse(Path(pack_loop.__file__).read_text(encoding="utf-8"))
    return next(n for n in ast.walk(parsed) if isinstance(n, ast.FunctionDef) and n.name == "run_session")


def _names_run_group(n: ast.AST) -> bool:
    # a bare name, or an attribute such as pack_loop._run_group or self._run_group
    return (isinstance(n, ast.Name) and n.id == "_run_group") or (isinstance(n, ast.Attribute) and n.attr == "_run_group")


def test_the_loop_starts_only_the_command_the_module_gives_it() -> None:
    whole = ast.parse(Path(pack_loop.__file__).read_text(encoding="utf-8"))
    starts = [n for n in ast.walk(whole) if isinstance(n, ast.Call) and _names_run_group(n.func)]
    inside = [n for n in ast.walk(_run_session()) if isinstance(n, ast.Call) and _names_run_group(n.func)]
    refs = [n for n in ast.walk(whole) if _names_run_group(n)]  # an alias (run = _run_group) is a reference too
    assert len(starts) == len(inside) == len(refs) == 1, "a session is started in one place, run_session"
    assert isinstance(starts[0].args[0], ast.Name) and starts[0].args[0].id == "cmd"
    sets = [n for n in ast.walk(_run_session()) if isinstance(n, (ast.Name, ast.arg)) and "cmd" in (
        getattr(n, "id", ""), getattr(n, "arg", "")) and not isinstance(getattr(n, "ctx", None), ast.Load)]
    given = [n.value for n in ast.walk(_run_session()) if isinstance(n, ast.Assign)
             and any(isinstance(t, ast.Name) and t.id == "cmd" for x in n.targets for t in ast.walk(x))]
    assert len(sets) == len(given) == 1 and ast.unparse(given[0].func) == "agent_box.session_command"


STARTERS = {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
TOOLS = {"git", "gh"}


def _starts(source: str) -> list[str]:
    """Each place a file starts a program that is not ``git`` or ``gh``, named first in the list it runs, as
    ``function: what``; and each way to start one that this doesn't follow."""
    parsed = ast.parse(source)
    bad: list[str] = []

    def named(value: ast.AST) -> bool:
        return (isinstance(value, ast.List) and bool(value.elts) and isinstance(value.elts[0], ast.Constant)
                and value.elts[0].value in TOOLS)

    def visit(node: ast.AST, where: str, fn: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            where, fn = node.name, node
        if isinstance(node, ast.ImportFrom) and node.module in ("subprocess", "os", "asyncio", "pty"):
            bad.extend(f"{where}: from {node.module} import {a.name}" for a in node.names)
        elif isinstance(node, ast.Import):
            bad.extend(f"{where}: import {a.name}" for a in node.names
                       if a.name in ("pty", "asyncio") or a.asname and a.name in ("subprocess", "os"))
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and (
                node.value.id == "subprocess" and node.attr in STARTERS
                or node.value.id == "os" and node.attr.startswith(("exec", "spawn", "posix_spawn", "system", "popen", "fork"))):
            call = up[node]
            first = call.args[0] if isinstance(call, ast.Call) and call.func is node and call.args else None
            if isinstance(first, ast.Name):  # a list named once in the same function
                sets = [n for n in ast.walk(fn) if isinstance(n, (ast.Name, ast.arg))
                        and first.id in (getattr(n, "id", ""), getattr(n, "arg", ""))
                        and not isinstance(getattr(n, "ctx", None), ast.Load)]
                given = [n.value for n in ast.walk(fn) if isinstance(n, ast.Assign)
                         and any(t is s for t in n.targets for s in sets)]
                first = given[0] if len(sets) == len(given) == 1 else first
            keys = {k.arg for k in call.keywords} if isinstance(call, ast.Call) else set()
            if node.value.id != "subprocess" or first is None or not named(first) or keys & {"executable", "shell"}:
                bad.append(f"{where}: {ast.unparse(first) if first is not None else ast.unparse(node)}")
        for child in ast.iter_child_nodes(node):
            visit(child, where, fn)

    up = {c: n for n in ast.walk(parsed) for c in ast.iter_child_nodes(n)}
    visit(parsed, "module", parsed)
    return bad


def test_the_loop_starts_no_other_program_than_git_and_gh() -> None:
    assert _starts(Path(pack_loop.__file__).read_text(encoding="utf-8")) == [
        "_run_group: cmd",  # the session, from run_session alone (above)
        "preflight: [binary, '--version']"]


@pytest.mark.parametrize("source", [
    "subprocess.run([binary, '-p', prompt])", "subprocess.Popen(cmd)", "subprocess.run('claude -p x', shell=True)",
    "subprocess.run(['git', 'x'], executable=binary)", "subprocess.run(args=[binary])", "go = subprocess.run\ngo([binary])",
    "from subprocess import run\nrun([binary])", "import subprocess as sp\nsp.run([binary])", "os.execv(binary, args)",
    "os.system('claude')", "def f(cmd):\n    subprocess.run(cmd)", "cmd = ['git']\ncmd = [binary]\nsubprocess.run(cmd)"])
def test_each_way_to_start_another_is_seen(source: str) -> None:
    assert _starts(source)


def test_only_the_loop_uses_what_starts_a_session() -> None:
    used = {p.relative_to(ROOT).as_posix() for p in repo_files("*.py", root=ROOT)
            if p.relative_to(ROOT).parts[0] != "tests" and any(
                "_run_group" in (getattr(n, "id", ""), getattr(n, "attr", ""), getattr(n, "name", ""))
                for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))))}
    assert used == {"auditor/pack_loop.py"}


def test_the_loop_hands_the_box_nothing_but_the_cache_time(tmp_path, monkeypatch) -> None:
    """What a box's environment holds is the module's to say."""
    box = agent_box.Box(name="n", dir=tmp_path, branch="b", slug="o/r")
    box.cfg.mkdir()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-x")
    monkeypatch.setenv(agent_box.BASE_URL_VAR, "https://h.dev")
    monkeypatch.setattr(agent_box, "push_token", lambda _slug: "ghs_x")

    def env(cache_ttl: str) -> dict[str, str]:
        return agent_box.session_command(box, "sh", [], token="aat_x", billing="api", settings="s", cache_ttl=cache_ttl,
                                         host_env={"SOME_HOST_VAR": "1", pack_loop.CACHE_TTL_VAR: "2h"})[1]
    assert env("1h")[pack_loop.CACHE_TTL_VAR] == "1h" and "SOME_HOST_VAR" not in env("1h")
    for bad in ("", "1h\nX=1"):
        with pytest.raises(agent_box.BoxRefused, match="cache"):
            env(bad)


def _steps(workflow: str) -> list[dict]:
    return [s for j in yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"].values() for s in j["steps"]]


def test_ci_runs_the_held_checks_without_the_files_that_could_leave_them_out() -> None:
    run = next(s["run"] for s in _steps("tests.yml") if s.get("name") == "Run the held checks alone")
    for need in ("--noconftest", "-c /dev/null", "tests/test_agent_box_boundary.py", "tests/test_agent_launcher_guard.py"):
        assert need in run, need


def test_with_the_box_on_no_claude_session_starts_on_the_host(tmp_path, monkeypatch) -> None:
    """Whatever the caller made of it: a session handed no box is refused, not run as the owner."""
    monkeypatch.setenv(agent_box.ENV_VAR, "1")
    monkeypatch.setattr(pack_loop, "session_settings", lambda _agent: ("aat_x", tmp_path / "s.json"))
    monkeypatch.setattr(pack_loop, "_run_group", lambda *_a, **_k: pytest.fail("a session started on the host"))
    res = pack_loop.run_session("claude", "p", tmp_path, budget_usd=1)
    assert res["is_error"] and res["box_refused"] and res["box_fault"] and "host" in res["result"]


def test_this_boundary_and_the_boxs_own_checks_wait_for_a_person() -> None:
    for path in ("tests/test_agent_box_boundary.py", "tests/test_agent_launcher_guard.py", "auditor/agent_box.py",
                 "auditor/agent_box_probe.py", "auditor/agent_box_probe_inner.py"):
        assert (ROOT / path).is_file(), path
        assert autonomy.policy_reason([path]), path
