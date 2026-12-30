"""Whether a Claude session runs in the agent box, and what the box may reach, is decided in ``auditor/agent_box.py``.

That module waits for a person's merge; ``pack_loop.py``, which starts the sessions, changes several times a day and
doesn't. So nothing outside the module may set up a box, name its hosts or build its command, and the loop may start only
the command the module gives it. This file waits for a person too (``protected_paths.MERGE_POLICY``)."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from auditor import agent_box, autonomy, pack_loop
from tests.repo_files import repo_files

ROOT = Path(__file__).resolve().parents[1]
INSIDE = {"ensure_infra", "egress_hosts", "isolated_network", "prepare", "command", "box_env", "push_token",
          "bot_identity", "write_session_files", "Box"}
ALLOWED = {
    # the live isolation check starts boxes of its own to try to get out of them, with no credential in them
    "auditor/agent_box_probe.py": {"command", "box_env", "Box"},
    # `ai-audit agent-box setup` and `check`, which a person runs: the network and proxy, by the module's own allowlist,
    # and whether the agent App's token can be minted
    "cli.py": {"ensure_infra", "egress_hosts", "push_token", "bot_identity"},
    # the offline fixer eval's own network, to its model proxy only
    "scripts/fixer_eval_run.py": {"isolated_network"},
}


def _uses(source: str) -> set[str]:
    """The names of :data:`INSIDE` a file calls on, or imports from, the module, under any alias."""
    parsed = ast.parse(source)
    aliases, got = {"agent_box"}, set()
    for n in ast.walk(parsed):
        if isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[-1] == "agent_box":
            got |= {a.name for a in n.names}
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            aliases |= {a.asname for a in n.names if a.asname and a.name.split(".")[-1] == "agent_box"}
    for n in ast.walk(parsed):
        if isinstance(n, ast.Call):
            n = n.func
            if isinstance(n, ast.Attribute) and (
                    isinstance(n.value, ast.Name) and n.value.id in aliases
                    or isinstance(n.value, ast.Attribute) and n.value.attr == "agent_box"):
                got.add(n.attr)
    return got & INSIDE


def test_only_the_module_sets_up_a_box() -> None:
    found = {f: used for p in repo_files("*.py", root=ROOT)
             if not (f := p.relative_to(ROOT).as_posix()).startswith("tests/") and f != "auditor/agent_box.py"
             and (used := _uses(p.read_text(encoding="utf-8")) - ALLOWED.get(f, set()))}
    assert not found, f"go through agent_box.open_box and agent_box.session_command: {found}"


@pytest.mark.parametrize("source", [
    "agent_box.ensure_infra(cfg, ['x'])", "from auditor.agent_box import prepare",
    "from auditor import agent_box as ab\nab.command(box, cfg, [], [])", "import auditor.agent_box\nauditor.agent_box.box_env(cfg)"])
def test_each_way_to_reach_past_it_is_seen(source: str) -> None:
    assert _uses(source)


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
