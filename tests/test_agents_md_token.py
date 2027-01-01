"""AGENTS.md never shows the agent token on a command line (pack-ai-code-auditor-0879df34d8, class secret_exposure).

A program's arguments are in the process list for as long as it runs, so ``curl -H "X-API-Token: $TOKEN"`` shows the
token to every user of the machine. The examples give curl the header from the shell instead
(``-H @<(printf …)``: ``printf`` is the shell's own, and curl reads a pipe).

Only AGENTS.md is held here. The served texts and the web app still show the older form.
"""
from __future__ import annotations

import re
from pathlib import Path

AGENTS = Path(__file__).resolve().parents[1] / "AGENTS.md"
# -H or --header given the header's text itself, in either quote or none
_IN_ARGV = re.compile(r"""(?:-H|--header)[ =]*["']?X-API-Token:""", re.IGNORECASE)


def _code_lines() -> list[tuple[int, str]]:
    out, fenced = [], False
    for n, line in enumerate(AGENTS.read_text(encoding="utf-8").splitlines(), 1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif fenced:
            out.append((n, line))
    return out


def test_no_example_puts_the_token_in_curls_arguments() -> None:
    hits = [f"AGENTS.md:{n}: {line.strip()}" for n, line in _code_lines() if _IN_ARGV.search(line)]
    assert not hits, "the token is passed as an argument; send it as -H @<(printf …):\n" + "\n".join(hits)


def test_the_examples_still_send_the_token() -> None:
    sent = [line for _, line in _code_lines() if "-H @<(printf 'X-API-Token: %s' \"$AI_AUDIT_AGENT_TOKEN\")" in line]
    assert len(sent) >= 6, "the write examples lost their token header"


def test_the_check_sees_the_forms_it_is_for() -> None:
    for bad in ('curl -H "X-API-Token: $AI_AUDIT_AGENT_TOKEN" u', "curl -H 'x-api-token: abc' u",
                'curl --header "X-API-Token: $T" u', "curl --header=X-API-Token:abc u"):
        assert _IN_ARGV.search(bad), bad
    for good in ("curl -H @<(printf 'X-API-Token: %s' \"$AI_AUDIT_AGENT_TOKEN\") u", 'curl -H @"$H" u',
                 "curl -H 'Content-Type: application/json' u"):
        assert not _IN_ARGV.search(good), good


def test_the_example_agent_id_is_a_listed_one() -> None:
    # pack-ai-code-auditor-a22166c819: an agent copying the example would name a model that may not work packs
    from auditor.agent_tokens import LISTED_MODELS

    shown = re.search(r"`Agent: <tool>:<model>`[^)]*e\.g\. `([^`]+)`", AGENTS.read_text(encoding="utf-8"))
    assert shown and shown.group(1) in {agent for _, agent, _ in LISTED_MODELS}
