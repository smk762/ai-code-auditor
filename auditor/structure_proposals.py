"""Agent-written fixes proposed for module cycles (#154): what to move, to be approved or edited by a person.

A proposal is text from a model, so it decides nothing: it only fills the note box on
``/ui/architecture``, and only when ``offered`` says so (a high-confidence ``fix`` for the imports as
they are now). Its claimed change must leave no circle when simulated on those imports, which trusts
the imports it says it adds; ``validate_patch`` is what proves a fix. ``edges_key`` covers who imports
which names from whom, not line numbers, so a proposal goes stale when the imports change.

A person asks for one with ``GET /audit/cycles/{id}/handoff?agent=`` (:func:`handoff`): the page copies a line that
fetches it. Nothing is started or recorded; the proposal arrives when the agent posts it.

Kept in ``rules/structure_proposals.json`` (``AI_AUDIT_STRUCTURE_PROPOSALS_PATH``), outside git:
it quotes private repos.
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any
from urllib.parse import quote

from auditor import agent_tokens, model_scope, untrusted
from auditor.structure import breaks_every_circle

NOTE_MAX = 2000
CONFIDENCES = ("high", "medium", "low")
VERDICTS = ("fix", "leave")


def proposals_path() -> str:
    return os.getenv("AI_AUDIT_STRUCTURE_PROPOSALS_PATH", "").strip() or "rules/structure_proposals.json"


def edges_key(edges: list[dict[str, Any]]) -> str:
    flat = sorted([e["from"], e["to"], sorted(e["names"])] for e in edges)
    return hashlib.sha256(json.dumps(flat).encode()).hexdigest()[:16]


def _pairs(value: Any, what: str) -> list[tuple[str, str]]:
    try:
        return [(str(e["from"]), str(e["to"])) for e in value or []]
    except (TypeError, KeyError) as exc:
        raise ValueError(f"{what} must be a list of {{from, to}}") from exc


def check(p: dict[str, Any], edges: list[dict[str, Any]], note_min: int) -> dict[str, Any]:
    """*p* as it will be stored; ValueError when it can't stand as a proposal for these imports."""
    if p.get("verdict") not in VERDICTS or p.get("confidence") not in CONFIDENCES:
        raise ValueError(f"verdict must be one of {VERDICTS} and confidence one of {CONFIDENCES}")
    note, why, author = (str(p.get(k) or "").strip() for k in ("note", "why", "author"))
    if not author or not note_min <= len(note) <= NOTE_MAX:
        raise ValueError(f"author is required, and a note of {note_min} to {NOTE_MAX} characters")
    key = edges_key(edges)
    if p.get("edges_key") != key:
        raise ValueError("written for other imports than the latest scan reports (edges_key): read the cycle again")
    remove, add = _pairs(p.get("remove"), "remove"), _pairs(p.get("add"), "add")
    if p["verdict"] == "fix":
        have = {(e["from"], e["to"]) for e in edges}
        if missing := set(remove) - have:
            raise ValueError(f"remove names imports the cycle doesn't have: {sorted(missing)}")
        if not breaks_every_circle((have - set(remove)) | set(add)):
            raise ValueError("the cycle is still there after removing and adding those imports")
    return {"verdict": p["verdict"], "confidence": p["confidence"], "note": note, "why": why[:NOTE_MAX],
            "author": author[:120], "edges_key": key,
            "remove": [{"from": a, "to": b} for a, b in remove], "add": [{"from": a, "to": b} for a, b in add]}


def view(p: dict[str, Any] | None, edges: list[dict[str, Any]]) -> dict[str, Any] | None:
    """*p* for the page, with ``stale`` and ``offered`` (may fill the note box)."""
    if not p:
        return None
    stale = p.get("edges_key") != edges_key(edges)
    return {**p, "stale": stale,
            "offered": not stale and p.get("verdict") == "fix" and p.get("confidence") == "high"}


def agents(repo: str) -> list[dict[str, str]]:
    """The agents a person may ask for a proposal on *repo*: the listed models, the only ones that hold a work token,
    less the outside ones when *repo* hasn't opted in to them (``model_scope``)."""
    return [{"id": aid, "name": name} for name, aid, _ in agent_tokens.LISTED_MODELS
            if not model_scope.refusal(repo, agent_tokens.model_of(aid))]


def handoff(base_url: str, cycle: dict[str, Any], agent: str) -> dict[str, Any]:
    """The instruction for *agent* to propose a fix for *cycle* (``structure_packs.one``): the line the page copies, and
    the text it fetches. ValueError for an agent that isn't listed or may not see the repo, or a cycle the latest scan
    doesn't report."""
    from auditor.work import AUTH_HEADER

    listed = {aid: (name, var) for name, aid, var in agent_tokens.LISTED_MODELS}
    if agent not in listed:
        raise ValueError(f"agent must be one of {sorted(listed)}")
    if why := model_scope.refusal(cycle["repo"], agent_tokens.model_of(agent)):
        raise ValueError(why)
    if not cycle["reported"]:
        raise ValueError("the latest structure scan doesn't report this cycle, so there is nothing to propose a fix for")
    name, var = listed[agent]
    cid, base = cycle["id"], base_url.rstrip("/")
    url = f"{base}/audit/cycles/{cid}/handoff?agent={quote(agent, safe='')}"
    imports = [f"{e['from']} -> {e['to']} ({', '.join(e['names'])})"
               + (" [inside a function]" if e.get("lazy") else "")
               + (" [implicit: Python runs the package first]" if e.get("implicit") else "")
               + f" at {', '.join(e['sites'])}" for e in cycle["edges"]]
    cuts = [f"{c['from']} -> {c['to']}" for c in cycle["cuts"]]
    body = {"edges_key": cycle["edges_key"], "verdict": "fix", "confidence": "high|medium|low", "author": agent,
            "note": "<what to move>", "why": "<why this is the right cut>",
            "remove": [{"from": "<importing file>", "to": "<imported file>"}],
            "add": [{"from": "<importing file>", "to": "<imported file>"}]}
    prompt = "\n".join([
        f"Propose how to break module cycle {cid} in the repo {cycle['repo']}. You were picked as {name} ({agent}): if "
        "you are running as any other model, stop and tell the user.",
        "",
        "This is an investigation. Change no code, and open no branch or PR: a person reads your proposal and approves, "
        "edits or dismisses it.",
        "", untrusted.NOTE, "",
        "The imports that make the cycle (at most five places are listed for each):", untrusted.block("\n".join(imports)), "",
        "The fewest imports whose removal clears it. A hint only: it counts imports and is often the wrong place to cut.",
        untrusted.block("\n".join(cuts) or "none found"), "",
        "1. Run `git fetch origin`, then read the modules as they are on origin/dev (`git show origin/dev:<path>`). "
        "If those imports are no longer there, stop and tell the user the scan is out of date.",
        "2. Work out which import is the real dependency and which names sit in the wrong module. Prefer moving names to "
        "the module they belong in, or to a new one that imports nothing from the cycle. Moving an import inside a "
        "function is no fix: it still counts. Check who else imports what you would move, tests included.",
        "3. Simulate it: taking `remove` away from the imports above and adding `add` must leave no circle. List in "
        "`add` every new import between modules, those of a new module included. Importing any module of a package "
        "also runs the `__init__.py` of each package above it, so count an import of those too. The server checks only the "
        "imports you list: one you leave out can keep the cycle in place.",
        f"4. Write the proposal to a file outside the repo, as JSON. `note` is {cycle['note_min']} to {NOTE_MAX} "
        "characters: which names move to which module, and which import stays. It becomes the instruction to the agent "
        "that does the work. `high` confidence fills the approver's box with it, so use it only if you read every module "
        "involved and would do exactly this. If the cycle is better left alone, send verdict `leave` with empty `remove` "
        "and `add`, and say why in `note`.",
        "", "```json", json.dumps(body, indent=2), "```", "",
        f"5. Post it with your own agent token, loaded in the same command: {agent_tokens.SAME_COMMAND} Never send the "
        "shared AI_AUDIT_API_TOKEN, and never print the token.",
        "", "```sh",
        f"{agent_tokens.suite_token_command(var)} && curl -sS -X POST \"{base}/audit/cycles/{cid}/proposal\" "
        f"-H 'Content-Type: application/json' {AUTH_HEADER} -H \"{agent_tokens.AGENT_HEADER}: {agent}\" "
        "--data '@<your file>'",
        "```", "",
        "A 422 says what to correct: fix it and post again. If it says the proposal was written for other imports, the "
        f"cycle changed: fetch this again (curl -s \"{url}&format=text\") and check your answer. A 404 means the cycle "
        "is gone: stop and say so. A 423 means you are suspended: stop and tell the user. A 401 or 403: " + agent_tokens.TOKEN_ASK,
        "", "Then tell the user your verdict, your confidence and what you would move, in a few lines.",
    ])
    return {"id": cid, "repo": cycle["repo"], "agent": agent, "prompt": prompt, "url": url,
            "instruction": "Fetch your instructions from the ai-code-auditor and follow them: "
                           f"curl -s \"{url}&format=text\""}
