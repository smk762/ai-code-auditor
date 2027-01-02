"""Every agent session this repo starts gets its own work token (#762).

A session without one falls back on whatever its environment holds. With the shared ``AI_AUDIT_API_TOKEN`` its work
counts toward no agent's merge trust, and the only sign is an ``attribution`` warning in a response. The launchers
get theirs from ``pack_loop.session_settings`` or ``agent_tokens.session_token``. This check fails when a file starts
an agent session and calls neither, unless ``ALLOWED`` says how its sessions do without.

What counts as starting one:

* Python, read from the AST: an agent CLI's name in a list that also holds a flag (an argv), a command-line flag only Claude
  Code takes, an ``mcpServers`` config, an agent SDK import, or a use of ``fix_loop.converse`` (the tool loop for
  outside models);
* a shell script or systemd unit with a line that runs an agent CLI headless (``claude -p``), which must name
  ``AI_AUDIT_AGENT_TOKEN``.

Going through ``pack_loop.run_session`` is not a launch of its own: it mints the token itself. The check is per file,
so a second launcher in a file that already mints tokens is for review, as is a CLI name built at run time.
"""
from __future__ import annotations

import ast
import functools
import re
from pathlib import Path

from tests import repo_files as tree

REPO = Path(__file__).resolve().parents[1]
CLIS = {"claude", "grok", "cursor-agent", "codex", "gemini", "opencode", "aider"}
CLAUDE_FLAGS = {"--permission-mode", "--dangerously-skip-permissions", "--mcp-config", "--strict-mcp-config",
                "--allowedTools", "--allowed-tools", "--max-budget-usd", "--append-system-prompt"}
SDKS = {"claude_agent_sdk", "claude_code_sdk"}
MINTS = {"session_settings", "session_token"}
_SHELL_LAUNCH = re.compile(rf"(?:^|[\s/\"'=]){'(?:' + '|'.join(sorted(CLIS)) + ')'}[\"']?\s+(?:.*\s)?(?:-p|--print|exec)(?:\s|$)")
_SHELL_FILES = ("*.sh", "*.service", "*.yml", "*.yaml", "Dockerfile*")

# Files that start agent sessions without minting a token: how each does without. Only remove entries.
ALLOWED: dict[str, str] = {
    "auditor/agent_box.py": "builds the session's command and config only; pack_loop.run_session hands it the "
                            "token session_settings minted",
    "auditor/model_taste.py": "a chat with no audit API at all: no claim, validation or PR, so no token to give",
    "scripts/fixer_eval_run.py": "offline eval: its container's network reaches the model proxy only, never the audit API",
}


def launches(source: str) -> list[str]:
    """What in a Python file starts an agent session, as ``line: what``. ValueError when it can't be parsed."""
    try:
        parsed = ast.parse(source)
    except SyntaxError as exc:
        raise ValueError(str(exc)) from exc
    prose = {id(n.value) for n in ast.walk(parsed) if isinstance(n, ast.Expr)}
    hits: set[tuple[int, str]] = set()
    for n in ast.walk(parsed):
        if isinstance(n, ast.List) and (
                (n.elts and isinstance(n.elts[0], ast.Constant) and isinstance(n.elts[0].value, str)
                 and Path(n.elts[0].value).name in CLIS)
                or any(isinstance(e, ast.Constant) and str(e.value).startswith("-") for e in n.elts)):
            hits |= {(e.lineno, f"runs {e.value}") for e in n.elts
                     if isinstance(e, ast.Constant) and isinstance(e.value, str) and Path(e.value).name in CLIS}
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in prose:
            if n.value in CLAUDE_FLAGS:
                hits.add((n.lineno, n.value))
            elif n.value == "mcpServers":
                hits.add((n.lineno, "an MCP client config"))
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""]
            hits |= {(n.lineno, f"imports {m}") for m in mods if m.split(".")[0] in SDKS}
            if isinstance(n, ast.ImportFrom) and (n.module or "").endswith("fix_loop") and any(a.name == "converse" for a in n.names):
                hits.add((n.lineno, "fix_loop.converse"))
        elif isinstance(n, ast.Call):
            # by name alone, whatever the module was imported as: nothing else here is called converse
            if (n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")) == "converse":
                hits.add((n.lineno, "fix_loop.converse"))
    return [f"{line}: {what}" for line, what in sorted(hits)]


def mints(source: str) -> bool:
    return any(isinstance(n, ast.Call) and (n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", ""))
               in MINTS for n in ast.walk(ast.parse(source)))


def shell_launches(text: str) -> list[str]:
    return [f"{i}: {line.strip()[:80]}" for i, line in enumerate(text.splitlines(), 1)
            if not line.lstrip().startswith("#") and _SHELL_LAUNCH.search(line)]


def _source_files(*globs: str) -> list[Path]:
    return [p for g in globs for p in tree.repo_files(g, root=REPO)
            if not {"tests", ".claude", "reports", "node_modules"}.intersection(p.relative_to(REPO).parts[:-1])]


@functools.cache  # one scan for the tests that read it
def _found() -> dict[str, tuple[list[str], bool]]:
    """``{file: (what it starts, whether it mints a token)}`` for each file that starts an agent session."""
    out = {}
    for p in _source_files("*.py"):
        src = p.read_text(encoding="utf-8")
        if hits := launches(src):
            out[p.relative_to(REPO).as_posix()] = (hits, mints(src))
    for p in _source_files(*_SHELL_FILES):
        text = p.read_text(encoding="utf-8")
        if hits := shell_launches(text):
            out[p.relative_to(REPO).as_posix()] = (hits, "AI_AUDIT_AGENT_TOKEN" in text)
    return out


def test_every_agent_launcher_gives_its_sessions_a_work_token() -> None:
    found = _found()
    assert {"auditor/pack_loop.py", "auditor/fix_loop.py"} <= set(found), "the scan no longer sees the launchers"
    bad = {f: hits for f, (hits, minted) in found.items() if not minted and f not in ALLOWED}
    assert not bad, ("these start an agent session without a work token of its own: go through pack_loop.run_session, "
                     "or get the token from pack_loop.session_settings or agent_tokens.session_token (#762):\n"
                     + "\n".join(f"{f}: {hits}" for f, hits in bad.items()))


def test_the_allowlist_only_shrinks_and_gives_reasons() -> None:
    found = _found()
    gone = [f for f in ALLOWED if f not in found or found[f][1]]
    assert not gone, f"remove from ALLOWED: {gone}"
    assert all(len(why) >= 20 for why in ALLOWED.values())


def test_catches_each_way_to_start_one() -> None:
    for src, what in (
        ('subprocess.run(["claude", "-p", prompt])', "1: runs claude"),
        ('cmd = ["/usr/local/bin/grok", "-p", prompt]', "1: runs /usr/local/bin/grok"),
        ('args = [binary, "-p", prompt, "--permission-mode", "auto"]', "1: --permission-mode"),
        ('cfg = {"mcpServers": {}}', "1: an MCP client config"),
        ("from claude_agent_sdk import query", "1: imports claude_agent_sdk"),
        ("from auditor import fix_loop\nfix_loop.converse(chat, tools, handlers)", "2: fix_loop.converse"),
        ("from auditor import fix_loop as fl\nfl.converse(chat, tools, handlers)", "2: fix_loop.converse"),
        ("import auditor.fix_loop\nauditor.fix_loop.converse(chat, tools, handlers)", "2: fix_loop.converse"),
    ):
        assert launches(src) == [what], src
        assert not mints(src)
    assert mints("token, settings = pack_loop.session_settings(agent)") and mints("t = session_token(agent)")


def test_list_cli_without_flags_is_detected() -> None:
    assert launches('subprocess.run(["claude", prompt])') == ["1: runs claude"]
    assert launches('cmd = ["/usr/bin/claude", msg]') == ["1: runs /usr/bin/claude"]


def test_does_not_flag_what_starts_nothing() -> None:
    for src in ('"""Runs ``claude -p`` with --permission-mode."""', 'PREFIXES = ("claude", "grok")', 'choices = ["git", "cat-file", "-p", sha]',
                'model.startswith("claude")', 'subprocess.run(["git", "cat-file", "-p", sha])'):
        assert launches(src) == [], src


def test_reads_shell_and_unit_files() -> None:
    assert shell_launches('claude -p "$PROMPT"') and shell_launches("ExecStart=/usr/bin/claude --model opus -p go")
    assert shell_launches("codex exec 'fix it'")
    assert not shell_launches("# claude -p x") and not shell_launches("claude mcp add ai-audit") and not shell_launches("mkdir -p .claude")
