"""MCP server for the agent pack loop (#239): bundle → claim → fix → validate_patch → pr-summary as tools.

Served over streamable HTTP at ``/mcp`` on the audit API itself (stateless, JSON responses), so it is one
process and one port with the routes it wraps. Each tool calls the real route in-process (httpx's ASGI
transport) and forwards the caller's ``X-API-Token``, ``X-Auth-Code`` or ``Authorization`` header, so auth,
validation, the 409 on a held claim, the 429 on full validation slots and the slow-request counts are
exactly the HTTP API's. Nothing here decides anything the API doesn't.

Errors: a route's 4xx reaches the model as text that says what to do next (the API's own details are
first-party). Anything else, a 5xx included, reaches it as a bare "internal error" and goes to the log,
because exception text can carry paths, hosts or DSNs.

Every tool is listed in ``TOOLS`` with its risk (``read`` or ``write``), which sets its MCP annotations.
``docs/mcp.md``'s tool reference is generated from it (``scripts/gen_mcp_docs.py``), and a test fails on drift.

The app is handed in by ``mount`` rather than imported, so this module never imports the API's modules.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal
from urllib.parse import quote

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS, ToolAnnotations
from pydantic import Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from auditor import agent_tokens, clear_packs, governance_surfaces, trailers, untrusted
from auditor.validate_client import request_timeout_s
from auditor.pack_feedback import AgentCategory as FeedbackCategory

logger = logging.getLogger(__name__)

PATH = "/mcp"
FORWARDED_HEADERS = ("x-api-token", "x-auth-code", "authorization",
                     agent_tokens.AGENT_HEADER.lower(),
                     "x-audit-origin", "x-audit-session", "user-agent")  # the last three: the action log's origin
CALL_TIMEOUT_S = 60.0

Risk = Literal["read", "write"]
ANNOTATIONS: dict[Risk, ToolAnnotations] = {
    "read": ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
    # writes change pack state another agent or a person can see; none deletes anything
    "write": ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False,
                             open_world_hint=False),
}

# Claude Code cuts this at 4096 characters: its own models must be listed before that (test_mcp_server).
INSTRUCTIONS = """ai-code-auditor's agent coding packs: each pack is one finding (or a guard task) in a scanned repo,
with a brief that says what to change and what proves it.

Loop: packs_bundle(repo) → pack_set_status(id, "claimed") → fix it in your checkout → validate_patch(repo,
patch, pack_id) → commit with the trailers from pr_summary → push and open the PR. A pack resolves only through validate_patch, and only
with evidence: for a bug or security pack, a test in the patch that fails on dev and passes with the fix.
If a pack is wrong or you are blocked, call pack_feedback before moving on, then release the claim
(pack_set_status(id, "open")). Search the wiki and packs with search before crawling code.
To work packs one after another, packs_next(repo, severity) gives the next one to claim, and the clear_packs prompt
is the whole loop. On clear_first, clear an open PR (unblock_list).

""" + trailers.PR_STEP + "\n\n" + trailers.TAG_RULE + "\n\n" + untrusted.NOTE + """

Tools that change state need your own agent token (AI_AUDIT_AGENT_TOKEN) as an X-API-Token header on this MCP
server's connection, never the shared AI_AUDIT_API_TOKEN, which is for people and the CLI. pack_set_status and
validate_patch answer with `attribution`, the agent the server credits: a `warning` there means this connection
carries no agent token, and nothing you validate through it will count toward merge trust. Stop and say so.
If that token is refused or credits another model, write with curl and your own (work_handoff has the commands).

""" + agent_tokens.LISTED_ONLY + " " + agent_tokens.SUITE_OTHER_NOTE[0].upper() + agent_tokens.SUITE_OTHER_NOTE[1:] + "."

# A localhost-only Host allow-list would refuse every LAN client; the API this serves has none either, and the
# write tools need the token, which a DNS-rebinding page can't supply.
_SECURITY = TransportSecuritySettings(enable_dns_rebinding_protection=False)

# Transport settings (stateless, JSON responses, the path, _SECURITY) go to the session manager ``mount`` builds.
mcp = MCPServer("ai-code-auditor", instructions=INSTRUCTIONS)

TOOLS: dict[str, Risk] = {}


class ModelFacingError(ToolError):
    """Text written for the model to read and act on: what went wrong and what to do next."""


class _State:
    app: Any = None  # the ASGI app the tools call, set by ``mount``
    manager: StreamableHTTPSessionManager | None = None


def _tool(risk: Risk) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """Register a tool with its risk; anything but a ``ModelFacingError`` reaches the model as a bare error."""
    def deco(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @functools.wraps(fn)
        async def guarded(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except ModelFacingError:
                raise
            except Exception:  # a tool boundary: logged whole here, never shown to the model
                logger.exception("MCP tool %s failed", fn.__name__)
                raise ModelFacingError(f"ai-code-auditor hit an internal error running {fn.__name__}; the "
                                       "audit-api log has the details. Retry once, then tell the user.") from None

        TOOLS[fn.__name__] = risk
        mcp.tool(name=fn.__name__, annotations=ANNOTATIONS[risk])(guarded)
        return fn
    return deco


def _detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:500]
    detail = body.get("detail", body) if isinstance(body, dict) else body
    if isinstance(detail, list):  # FastAPI validation errors
        return "; ".join(f"{'.'.join(str(p) for p in e.get('loc', [])[1:]) or 'request'}: {e.get('msg', '')}"
                         for e in detail if isinstance(e, dict))
    if isinstance(detail, dict):
        return str(detail.get("error") or json.dumps(detail))
    return str(detail)


def _explain(resp: httpx.Response) -> str:
    code, detail = resp.status_code, _detail(resp)
    if code == 401:
        return ("This tool changes state and needs your own agent token: configure this MCP server with the "
                "header 'X-API-Token: <value of AI_AUDIT_AGENT_TOKEN>'. Use the token of the model you are running "
                f"as, never another model's. {agent_tokens.LISTED_ONLY} Each listed model's token is one line of "
                f"the Argus suite file (~/.config/argus/suite.env, then {agent_tokens.SUITE_FILE}); "
                f"{agent_tokens.SUITE_OTHER_NOTE}. If you are a listed model with no line, or this 401 came with "
                f"your own line's token, stop and say so: never work under another model's token or the shared one. "
                f"{agent_tokens.ISSUE_OWN} The API said: {detail}")
    if code == 429:
        wait = resp.headers.get("retry-after", "a few")
        return f"Validation slots are full: wait {wait} seconds and call again with the same arguments."
    if code == 409:  # a held pack's 409 already says where to look next
        # Only a 409 whose own text names packs_bundle gets that advice: any other conflict (a wiki refresh already
        # running, a refusal with no next step in it) must not send the agent to a tool the answer never offered.
        return detail if "packs_bundle" in detail or "unblock_list" in detail else f"{detail}. Retry once; if it conflicts again, tell the user."
    return f"{code}: {detail}"


def _seg(value: str) -> str:
    """*value* as one path segment: a client's ``/``, ``..``, ``?`` or ``#`` would move the call to another route."""
    seg = quote(str(value), safe="")
    return seg.replace(".", "%2E") if seg in (".", "..") else seg  # quote leaves a dot segment as it is


async def _call(ctx: Context, method: str, path: str, *, params: dict[str, Any] | None = None,
                body: dict[str, Any] | None = None, timeout_s: float = CALL_TIMEOUT_S) -> httpx.Response:
    """Call the route in-process."""
    if _State.app is None:
        raise RuntimeError("mcp_server.mount() was never called")
    headers: dict[str, str] = {}
    request = ctx.request_context.request
    if request is not None:
        headers = {h: v for h in FORWARDED_HEADERS if (v := request.headers.get(h))}
        if (named := request.headers.get(agent_tokens.AGENT_HEADER)) is not None:
            headers[agent_tokens.AGENT_HEADER.lower()] = named  # a blank one too: the route refuses it, as over HTTP
    # The action log's origin: the MCP client's own label when it sent one, else that it came through MCP.
    headers.setdefault("x-audit-origin", "mcp")
    params = {k: v for k, v in (params or {}).items() if v not in (None, "")}
    transport = httpx.ASGITransport(app=_State.app)
    # ASGITransport calls the app in-process and enforces none of httpx's timeouts, so the deadline is ours
    async with httpx.AsyncClient(transport=transport, base_url="http://audit-api") as client:
        try:
            resp = await asyncio.wait_for(client.request(method, path, params=params, json=body, headers=headers),
                                          timeout=timeout_s)
        except TimeoutError as exc:
            raise ModelFacingError(f"{method} {path} gave no answer within {timeout_s:.0f}s. The server may still "
                                   "be working on it: check the pack's status before calling again.") from exc
    if 400 <= resp.status_code < 500:
        raise ModelFacingError(_explain(resp))
    if resp.status_code >= 500:
        raise RuntimeError(f"{method} {path} answered {resp.status_code}: {resp.text[:2000]}")
    return resp


# ── tools ────────────────────────────────────────────────────────────────────

@_tool("read")
async def packs_bundle(ctx: Context, repo: str, token_budget: int = 2500, q: str = "",
                       limit_specialists: int = 5) -> dict[str, Any]:
    """Start here: briefs_markdown, read first, holds the repo's world model and its top-ranked open specialist packs,
    capped at about token_budget tokens. specialists lists those packs by bundle_rank, in_brief false for one that
    didn't fit; titles has each one's path and title by that number. world_model is ids: pack_brief on one gives its
    whole text, which the briefs may cut. q boosts packs matching a keyword. Pick one specialist, read its pack_brief
    if it isn't in the briefs, and claim it with pack_set_status before you start. With clear_first, the repo has too
    many open PRs agents can finish: only HIGH and CRITICAL packs are listed, and the briefs open with the PRs to clear."""
    got = (await _call(ctx, "GET", "/audit/packs/bundle", params={
        "repo": repo, "token_budget": token_budget, "q": q, "limit_specialists": limit_specialists})).json()
    # the route sends every pack whole, 70 kB and more ahead of the briefs: a client that saves a long answer to a file
    # had its agent read those from the top and never reach the briefs
    packs = got.pop("specialists")
    # paths and titles are the scanned repos' text: they go in one untrusted block, as in triage_list
    def said(text: Any) -> str:
        return " ".join(untrusted.unwrap(str(text or "")).split())

    titles = "\n".join(f"{p['bundle_rank']}. {said(p['location'].get('file_path'))} | {said(p['narrative'].get('title'))}"
                       for p in packs)
    return {
        "briefs_markdown": got.pop("briefs_markdown"),
        **got,
        "world_model": [w["work_item_id"] for w in got["world_model"]],
        "specialists": [{"work_item_id": p["work_item_id"], "kind": p["kind"],
                         "severity": p["priority"].get("severity") or "MEDIUM",
                         **{k: p[k] for k in ("status", "bundle_rank", "in_brief")}} for p in packs],
        "titles": untrusted.block(titles) if titles else "",
        "hints": ["Read briefs_markdown first; pack_brief(pack_id) gives any pack's whole brief.",
                  "The briefs may cut the world model short: before checking scope against its constraints, call "
                  "pack_brief on the world_model ids.",
                  *got["hints"][1:]],  # the first is the HTTP API's way to say ours
    }


# what a packs_list row keeps of an INDEX.json entry
PACK_ROW = ("id", "repo", "title", "severity", "kind", "status", "file_path", "line", "finding_class",
            "status_updated_at")


@_tool("read")
async def packs_list(ctx: Context, repo: str = "", status: str = "", kind: str = "", q: str = "",
                     limit: int = 20) -> dict[str, Any]:
    """List packs by repo, status (comma-separated: open, claimed, in_progress, unverified, resolved,
    wontfix, obsolete), kind or a substring of id/title/path. Each pack is a short row; pack_brief has the rest.
    packs_bundle is the better start."""
    got = (await _call(ctx, "GET", "/audit/packs", params={
        "repo": repo, "status": status, "kind": kind, "q": q, "limit": limit})).json()
    # the route's layers names every pack there is, whatever the filter: too long for an agent to read
    got.pop("layers", None)
    return {**got, "packs": [{k: p.get(k) for k in PACK_ROW} for p in got["packs"]]}


@_tool("read")
async def work_handoff(ctx: Context, ids: str, repo: str = "", named: bool = False) -> dict[str, Any]:
    """Instructions for working the given packs (comma-separated ids, any kind; the 25 most severe per repo are
    handed over): the same text the work and findings pages copy for a person to paste. With repo, ids from
    other repos are skipped; without it, each repo gets its own part. prompt is the instructions, ids the packs
    handed over, skipped the ones left out and why (not open or unverified, another repo, unknown, over the cap). In a repo with too many open PRs the
    prompt opens with those to clear first; named says a person picked these packs, which come before them. Say so only
    when one did: it stops nobody, but the claim is in the action log as named."""
    return (await _call(ctx, "GET", "/audit/work/handoff", params={"repo": repo, "ids": ids, **({"named": True} if named else {})})).json()


@_tool("read")
async def triage_list(ctx: Context, repo: str = "", kind: Literal["", "urgent", "file", "person", "decide"] = "",
                      limit: int = 10, sort: Literal["", "expires", "oldest"] = "") -> dict[str, Any]:
    """The tasks most worth an interactive session in repo (omit: every repo), best first. kind: urgent (one CRITICAL
    or HIGH pack), file (a file with many open packs, worth one PR), person (a change the nightly loop may not make),
    decide (a pack agents refused, which nothing offers again until the user decides: put the options and what each
    costs to them, as its hand-off says; they answer on the page its decide_url names).
    Any task with a why, urgent ones included, needs a person and a harness-change record: agree it with the user
    first. reported has the categories a decide task's pack was refused with. Each task has its pack ids; about describes the tasks by number, with the latest
    refusal of a decide task. seen_at is when a task's packs were last reported and expires_at when the first of them may
    be closed for age; sort by either with expires or oldest. To pick one up, call work_handoff with its ids and repo and follow the prompt. This claims nothing."""
    got = (await _call(ctx, "GET", "/audit/work/triage", params={"repo": repo, "kind": kind, "limit": limit,
                                                                     "sort": sort})).json()
    # paths and titles are the scanned repos' text, and a refusal quotes it: each comes in its own untrusted block, and
    # they leave the tasks for a single one
    def said(task: dict[str, Any], key: str) -> str:
        return " ".join(untrusted.unwrap(task.pop(key)).split())

    about = "\n".join(f"{n}. {said(t, 'path')} | {said(t, 'title')}" + (f" | {asked}" if (asked := said(t, "asked")) else "")
                      for n, t in enumerate(got["tasks"], start=1))
    for n, t in enumerate(got["tasks"], start=1):
        t["task"] = n
    return {**got, "about": untrusted.block(about) if about else ""}


@_tool("read")
async def packs_next(ctx: Context, repo: str, severity: Literal["all", "critical", "high", "medium", "low"] = "all",
                     skip: list[str] | None = None) -> dict[str, Any]:
    """The next pack to take in repo, one at a time (the clear_packs loop): the most severe open pack the nightly loop
    would pick, with its brief, how many eligible packs are left per severity (remaining), and what it held back
    (a fixed comparison sample's packs, stale claims, packs you gave feedback on and released, your skip list).
    needs_decision counts the packs agents refused, never offered here: triage_list(repo, kind="decide") has them, to go
    through with the user. none says why there is nothing to take; with clear_first, too many open PRs wait for an agent
    there, and its prompt says which to clear before you ask again. With unlanded, fixes of yours left the landing queue: do what its
    prompt says first. It claims nothing: claim it with pack_set_status, and
    on a 409 for a held pack ask again with the pack in skip."""
    return (await _call(ctx, "GET", "/audit/work/next", params={
        "repo": repo, "severity": severity, "skip": ",".join(skip or [])})).json()


@_tool("read")
async def pack_brief(ctx: Context, pack_id: str) -> str:
    """One pack's brief in markdown: what's wrong, where, what to change, what proves it ("Done means"),
    earlier validate_patch attempts and agent feedback."""
    return (await _call(ctx, "GET", f"/audit/packs/{_seg(pack_id)}/brief")).text


@_tool("write")
async def pack_set_status(ctx: Context, pack_id: str, status: Literal["claimed", "in_progress", "open", "wontfix"],
                          note: str = "", force: bool = False, take_reserved: bool = False,
                          take_past_cap: bool = False, fixes_dev: bool = False) -> dict[str, Any]:
    """Claim a pack before working on it ("claimed"), mark it "in_progress", release it ("open"), or close it
    as "wontfix" with a note saying why. A claim fails when another agent holds the pack: pick another.
    force takes a claim over; use it only for your own earlier claim. A claim also fails on a pack reserved for a
    comparison between models; take_reserved takes it, only when a person named that pack to you. And it fails while
    the repo has too many open PRs agents can finish: the answer lists those to clear first (unblock_list). HIGH and
    CRITICAL packs pass; take_past_cap is for a pack a person named, fixes_dev for the fix of a red dev. A pack a person
    closed is refused whatever you send: ask with pack_feedback (reconsider). A pack resolves only through
    validate_patch, never here."""
    return (await _call(ctx, "POST", f"/audit/packs/{_seg(pack_id)}/status",
                        body={"status": status, "note": note, "force": force,
                              **{k: True for k, on in (("take_reserved", take_reserved), ("take_past_cap", take_past_cap),
                                                       ("fixes_dev", fixes_dev)) if on}})).json()


@_tool("write")
async def validate_patch(ctx: Context, repo: str, patch: str, pack_id: str = "", pack_ids: list[str] | None = None,
                         pack_tests: dict[str, list[str]] | None = None, evidence_waiver: str = "",
                         base_ref: str = "", agent: str = "", way_in: dict[str, str] | None = None,
                         python: str = "") -> dict[str, Any]:
    """Apply a unified diff to a clean copy of the repo's dev tip and run its tests, before and after.
    With pack_id (or pack_ids, up to 25), a pass resolves each pack only with evidence; otherwise it becomes
    unverified and pack.reason says what's missing. For a bug or security pack, include a test that fails
    on dev and passes with the fix. pack_tests names each pack's tests when they live outside a file named
    for its module. way_in says, per pack, where the failing input comes from and which code lets it through
    (recorded with the evidence). evidence_waiver (20+ chars) says why no test can exercise it. base_ref is the dev commit
    a fix that already merged was built on. agent is who made the fix, as `<tool>:<model>`. python (e.g. "3.12") runs
    the tests on that version instead of the default, for behaviour that differs by version: only one the repo's CI tests.
    A patch that re-lands what a recent revert removed stays unverified, waiver or not, until a person
    reviews it against the revert's reason; that review can't be sent through this tool.
    Takes up to several minutes; don't call it again while one may still be running."""
    body: dict[str, Any] = {"repo": repo, "patch": patch}
    for key, value in (("pack_id", pack_id), ("pack_ids", pack_ids), ("pack_tests", pack_tests),
                       ("evidence_waiver", evidence_waiver), ("base_ref", base_ref), ("agent", agent),
                       ("way_in", way_in), ("python", python)):
        if value:
            body[key] = value
    return (await _call(ctx, "POST", "/audit/validate_patch", body=body,
                        timeout_s=float(request_timeout_s()))).json()


@_tool("read")
async def pr_summary(ctx: Context, packs: list[str], evidence: str = "", waiver: str = "",
                     agent: str = "") -> dict[str, Any]:
    """The commit trailer block (Pack:, Evidence:, Class:, Agent:) for a fix, the title for its commit subject and
    PR (built from server-side facts, never the finding's title), and the table for the PR's "Audit packs" section.
    evidence is the kind validate_patch reported (e.g. repro)."""
    return (await _call(ctx, "GET", "/audit/pr-summary", params={
        "packs": ",".join(packs), "evidence": evidence, "waiver": waiver, "agent": agent})).json()


@_tool("read")
async def render_pr_body(
    ctx: Context,
    summary: str,
    kind: str = "feature",
    draft: bool = False,
    draft_reasons: list[str] | None = None,
    waiting_on: list[str] | None = None,
    waiting_detail: str = "",
    sensitive: list[str] | None = None,
    evidence: str = "",
    dependencies: list[str] | None = None,
    adr: str = "n/a",
    origin: str = "",
    verification: str = "",
    packs: list[str] | None = None,
    risks: str = "",
) -> dict[str, Any]:
    """Render a v1 structured PR body with top-of-body status card, draft callout, and derived labels (#1458)."""
    from auditor import github_schema

    packs_md = ""
    if packs:
        try:
            valid_packs = trailers.validate_pack_ids(packs)
        except ValueError as exc:
            raise ModelFacingError(str(exc)) from exc
        resp = (await _call(ctx, "GET", "/audit/pr-summary", params={"packs": ",".join(valid_packs)})).json()
        packs_md = str(resp.get("markdown") or "")
    doc = github_schema.PrDocument(
        summary=summary,
        kind=kind,
        draft=draft,
        draft_reasons=tuple(draft_reasons or ()),
        waiting_on=tuple(waiting_on or ()),
        waiting_detail=waiting_detail,
        sensitive=tuple(sensitive or ()),
        evidence=evidence,
        dependencies=tuple(dependencies or ()),
        adr=adr,
        origin=origin,
        verification=verification,
        audit_packs_markdown=packs_md,
        risks=risks,
    )
    md = github_schema.render_pr_body(doc)
    derived = list(github_schema.derive_labels(doc))
    val = github_schema.validate_pr_body(md, is_draft=doc.draft, labels=derived)
    return {
        "markdown": md,
        "labels": derived,
        "validation": {"ok": val.ok, "errors": list(val.errors), "warnings": list(val.warnings)},
    }


@_tool("read")
async def render_issue_body(
    ctx: Context,
    problem: str,
    type: str = "enhancement",
    priority: str = "",
    areas: list[str] | None = None,
    status: str = "open",
    blocked_by: list[str] | None = None,
    linked: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
    references: list[str] | None = None,
) -> dict[str, Any]:
    """Render a v1 structured GitHub issue body with top-of-body metadata table and acceptance criteria (#1458)."""
    from auditor import github_schema

    _ = ctx
    doc = github_schema.IssueDocument(
        problem=problem,
        type=type,
        priority=priority,
        areas=tuple(areas or ()),
        status=status,
        blocked_by=tuple(blocked_by or ()),
        linked=tuple(linked or ()),
        acceptance_criteria=tuple(acceptance_criteria or ()),
        references=tuple(references or ()),
    )
    md = github_schema.render_issue_body(doc)
    val = github_schema.validate_issue_body(md)
    return {
        "markdown": md,
        "validation": {"ok": val.ok, "errors": list(val.errors), "warnings": list(val.warnings)},
    }


@_tool("write")
async def pr_opened(ctx: Context, repo: str, pr: int) -> dict[str, Any]:
    """Register the PR you just opened, with your own agent token. The server takes the agent from the token,
    never from this call or the PR text, checks on the forge that the PR exists and is open against dev, and
    appends a record: agent, repo, PR, head sha, time, and whether a pack backs it. A second call keeps the
    first record and logs the attempt. Information only: it does not merge the PR and does not change merge trust.
    When the answer's pr_audit has a `next`, the server is auditing the lines your PR adds: follow it (pr_audit)."""
    return (await _call(ctx, "POST", "/audit/prs/opened", body={"repo": repo, "pr": pr})).json()


@_tool("read")
async def pr_audit(ctx: Context, repo: str, pr: int) -> dict[str, Any]:
    """The pre-merge audit of a PR you opened: its state, its findings on the lines the PR adds, and in `prompt` what
    to do with them. Advice: it doesn't hold up the merge. Answer each finding with pr_audit_answer."""
    got = (await _call(ctx, "GET", "/audit/prs/audit/handoff", params={"repo": repo, "pr": pr})).json()
    # a finding's words and path are the scanned repo's text: an agent reads them only in prompt's untrusted blocks
    return {**got, "findings": [{k: f[k] for k in ("id", "severity", "answer")} for f in got["findings"]]}


@_tool("write")
async def pr_audit_answer(ctx: Context, repo: str, pr: int, answers: list[dict[str, str]]) -> dict[str, Any]:
    """Answer your PR's pre-merge audit findings: each {id, answer: "fixed" or "dismissed", reason}. A dismissal needs
    its reason. A later answer replaces an earlier one. Information only: merge trust does not read it."""
    return (await _call(ctx, "POST", "/audit/prs/audit/answers", body={"repo": repo, "pr": pr, "answers": answers})).json()


@_tool("read")
async def unblock_list(ctx: Context) -> dict[str, Any]:
    """The PRs you opened that are blocked: red CI, a conflict with dev, or waiting only on the pre-merge review.
    Like works on like: an agent sees and takes only its own PRs, fixes and reviews alike. Each item has its state,
    its lease, and its steps; prompt is the whole procedure. Claim one with unblock_claim before working on it."""
    return (await _call(ctx, "GET", "/audit/work/unblock")).json()


@_tool("write")
async def unblock_claim(ctx: Context, repo: str, pr: int, release: bool = False,
                        lease_token: str = "") -> dict[str, Any]:
    """Take the lease on one of your blocked PRs before working on it; its answer's `token` releases it when you are
    done (release=true, lease_token=that token). A 409 means another session holds it: take the next. Only the PR's author
    may claim it. Push fixes to the PR's own head branch, never a new PR."""
    path = f"/audit/work/unblock/{_seg(repo)}/{int(pr)}"
    if release:
        return (await _call(ctx, "POST", f"{path}/release", body={"token": lease_token})).json()
    return (await _call(ctx, "POST", f"{path}/claim")).json()


@_tool("read")
async def cleanup_status(ctx: Context) -> dict[str, Any]:
    """The cleanup crew's bots on the host. Every 15 minutes: conflict_resolution_bot, red_ci_bot and review_bot.
    Every 20: merge_bot (which asks the server to merge green PRs). Daily: issues_audit_bot (which open issues look fixed or
    stale). Each with whether it is on, its standing, its last pass, and why it left each PR it left."""
    return (await _call(ctx, "GET", "/audit/cleanup.json")).json()


@_tool("write")
async def cleanup_run(ctx: Context, bot: Literal["conflict_resolution_bot", "red_ci_bot", "review_bot", "merge_bot",
                                                  "issues_audit_bot"]) -> dict[str, Any]:
    """Ask for one bot's next pass (within 5 minutes; issues_audit_bot's is daily) to skip its wait: between two
    sessions on a PR, two asks for its merge, or for enough merged PRs. It starts nothing itself: the bot's switch, the day cap, the leases and each PR's number of attempts still hold."""
    return (await _call(ctx, "POST", f"/audit/cleanup/{bot}/run")).json()


@_tool("read")
async def search(ctx: Context, q: str, repo: str = "", kind: str = "", top_k: int = 5) -> dict[str, Any]:
    """Semantic search over the repos' wiki sections (kind "wiki") and agent packs (kind
    "agent_coding_pack"). Wiki text cites [path:Lx-Ly]: open the cited lines to confirm.
    For the whole page of a wiki hit fetch its markdown_url; its url is a web page that needs a browser."""
    return (await _call(ctx, "GET", "/audit/search", params={"q": q, "repo": repo, "kind": kind,
                                                            "top_k": top_k})).json()


@_tool("write")
async def pack_feedback(ctx: Context, pack_id: str,
                        category: FeedbackCategory,
                        message: str, agent: str = "", copied_from: str = "",
                        blocked_on: str = "", owner_repo: str = "", evidence: str = "",
                        evidence_at: str = "") -> dict[str, Any]:
    """Say why you couldn't fix a pack, before you move on: the finding is wrong (false_positive), no test
    could reproduce it, the tests can't run (blocked_by_env), the fix waits on something elsewhere (blocked_on_repo:
    with blocked_on the URL of the PR or issue it waits for, or owner_repo when there is none; hand-offs leave the pack
    out until that closes, or for two weeks; when the fix lives in another scanned repo, call pack_move instead), it needs more than one PR (too_big), dev already has the
    fix (already_fixed), our own tools or instructions failed you (harness_problem), or the brief is unclear.
    needs_human: what to do is a person's choice and you have nobody to ask; put the question, the options and what
    each costs in message. The pack is then offered to no agent until the user decides, on the decision page
    (/ui/decisions?item= and its id): only they record that answer, so give them the link. message (10-2000 chars) says
    what you saw and tried. The next agent sees it in the brief. It never changes the pack's status, so release your claim separately.
    Also call it, fixed or not, when the flagged code copies a pattern from elsewhere in the repo: category
    root_example, copied_from the repo-relative path:line of the original, so the root gets fixed, not each copy.
    A pack a person closed is only theirs to reopen: category reconsider asks them, with message saying why and
    evidence they didn't have (a commit, a PR or issue, path:line). Once they have kept it closed, only newer evidence
    asks again: evidence_at says when it came about."""
    return (await _call(ctx, "POST", f"/audit/packs/{_seg(pack_id)}/feedback",
                        body={"category": category, "message": message, "agent": agent,
                              "copied_from": copied_from, "blocked_on": blocked_on, "owner_repo": owner_repo,
                              **({"evidence": evidence, "evidence_at": evidence_at} if evidence or evidence_at else {})})).json()


@_tool("write")
async def pack_move(ctx: Context, pack_id: str, owner_repo: str, reason: str, path: str = "") -> dict[str, Any]:
    """Hand a pack to the scanned repo whose code its fix changes, when that isn't the repo the pack is in: a copied or
    generated file, a shared library's behaviour, another service's API. The finding becomes a pack there, or joins
    the one that already says it, and this pack closes as its duplicate, so don't release or close it yourself.
    Check first that the finding is real: a wrong one is a wontfix, not a move. owner_repo is that repo's name, reason
    (20-1000 chars) why the fix lives there, path its path[:line] there when you know it. A move to a repo more people
    can read (a private repo's pack to a public one) is refused, and the refusal says what to do instead."""
    return (await _call(ctx, "POST", f"/audit/packs/{_seg(pack_id)}/move",
                        body={"owner_repo": owner_repo, "reason": reason, "path": path})).json()


@_tool("read")
async def merge_decide(ctx: Context, repo: str, pr: int) -> dict[str, Any]:
    """Whether the agent behind PR pr may merge it: its rank (report, pr, merge), may_merge, sensitive and the
    reason, derived on the server from the PR on GitHub and the validate_patch run that resolved packs on its exact
    diff (derived says what was found). Nothing you send but the repo and the PR number counts. route says whether
    the server's merge route would merge it now, a person's merge grant included: route.would_merge true (and you
    are route.agent) means call merge_pr; the route still checks route.not_checked (PR state, CI on the head) itself.
    Otherwise the PR waits for a person: say why in one line, from route.reasons. Never merge any other way.
    This is a read: it takes no token, and its answer, the person's grant it names included, is public to anyone
    who can reach the API, like GET /audit/autonomy/grants.json and the trust pages. It grants nothing: merging
    still needs merge_pr and your own agent token, and route.would_merge only previews what that call would do."""
    return (await _call(ctx, "GET", "/audit/autonomy/decide", params={"repo": repo, "pr": pr})).json()


@_tool("write")
async def merge_pr(ctx: Context, repo: str, pr: int) -> dict[str, Any]:
    """Ask the server to merge your own PR into dev. It merges with its own GitHub identity only when decide (or a
    person's merge grant) allows it for the agent whose token validated the diff, and that is you; the PR is open,
    not a draft, based on dev, mergeable, CI is green on the head decide judged, and the repo's CI counts as a merge
    signal. The merge is pinned to that head, so a push in between fails it. Answers merged and the merge sha, outcome
    queued (the landing queue tests it on dev and merges it: you're done, don't push to it or ask again), or every reason it refused; attribution says which agent your connection's token is. A refusal is the answer:
    don't work around it."""
    return (await _call(ctx, "POST", "/audit/autonomy/merge", body={"repo": repo, "pr": pr})).json()


@_tool("read")
async def tag_decide(ctx: Context, repo: str, level: str) -> dict[str, Any]:
    """Whether the server's tag route would tag repo at level (nightly, rc or release) now, and why or why not:
    would_tag, the tag and commit it would use, the person's tag grant that covers it, and every refusal code with
    its reason, read from GitHub and the server's own records. Only confirmed harm (a revert, or a fix-forward a
    person labelled harmful) refuses; facts.harm counts the packs that came back and the fix-forwards waiting for a
    label, which don't. not_checked lists what only the act checks. Never make a nightly-* or v* tag any other way:
    tags come only from the tag route."""
    return (await _call(ctx, "GET", "/audit/autonomy/tag/decide", params={"repo": repo, "level": level})).json()


@_tool("write")
async def tag_repo(ctx: Context, repo: str, level: str) -> dict[str, Any]:
    """Ask the server to tag repo at level: nightly (dev's tip, nightly-YYYY-MM-DD), rc (an aged nightly,
    vX.Y.Z-rc.N) or release (main's merge commit of a person-merged dev to main PR, vX.Y.Z). It tags with its own
    GitHub identity only when a person's live tag grant covers the repo at that level and every condition of the
    level holds now; it never merges anything. Answers tagged, the tag and the commit, or every reason it refused.
    Your work token may call it, but who asks decides nothing: call it only when a person or your task asks for a
    tag and tag_decide answers would_tag (the nightly step asks every night on its own). Never make a nightly-* or
    v* tag any other way. A refusal is the answer: don't work around it."""
    return (await _call(ctx, "POST", "/audit/autonomy/tag", body={"repo": repo, "level": level})).json()


governance_surfaces.register_mcp_tools(_tool, _call)


# ── prompts ──────────────────────────────────────────────────────────────────

@mcp.prompt(name=clear_packs.PROMPT_NAME, title="Clear audit packs",
            description="Work a repo's audit packs one at a time until a count, nothing left, or a stop condition: "
                        "next pack, claim, fix, validate_patch, PR, CI, merge only through merge_pr. Arguments: "
                        "severity (critical, high, medium, low, all), count (a number, or all), repo (default: "
                        "your checkout's). Pass help, or a bad argument, for the usage.")
async def clear_packs_prompt(
    ctx: Context,
    severity: Annotated[str, Field(description="critical, high, medium, low or all (default)")] = "all",
    count: Annotated[str, Field(description="packs to take; all or empty: until none is left")] = "",
    repo: Annotated[str, Field(description="the repo; empty: the one your checkout is of")] = "",
) -> str:
    """The text of GET /audit/work/clear-packs, fetched in-process.

    Errors leave as ``MCPError``: mcp 2.x replaces any other exception a prompt raises with "Error rendering
    prompt", which would hide the usage text a bad argument is answered with."""
    try:
        return (await _call(ctx, "GET", "/audit/work/clear-packs", params={
            "severity": severity, "count": count, "repo": repo, "format": "text"})).text
    except ModelFacingError as exc:
        raise MCPError(INVALID_PARAMS, str(exc)) from None
    except Exception:  # a prompt boundary: logged whole here, never shown to the model
        logger.exception("MCP prompt clear_packs failed")
        raise MCPError(INTERNAL_ERROR, "ai-code-auditor hit an internal error building clear_packs; the audit-api "
                                       "log has the details.") from None


# ── mounting ─────────────────────────────────────────────────────────────────

async def _endpoint(scope: Any, receive: Any, send: Any) -> None:
    if _State.manager is None:
        await JSONResponse({"detail": "The MCP server isn't running: the API was started without its lifespan."},
                           status_code=503)(scope, receive, send)
        return
    await _State.manager.handle_request(scope, receive, send)


class _Endpoint:
    """An ASGI app (not a function), so Starlette passes it the raw scope."""

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await _endpoint(scope, receive, send)


def mount(app: Any) -> None:
    """Serve the MCP endpoint at ``/mcp`` on *app*, started and stopped with the app's lifespan.

    A session manager runs only once, so each lifespan (each server start, each ``with TestClient``) gets
    its own."""
    _State.app = app
    app.router.routes.append(Route(PATH, endpoint=_Endpoint(), methods=["GET", "POST", "DELETE"]))
    previous = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(a: Any) -> AsyncIterator[Any]:
        manager = StreamableHTTPSessionManager(app=mcp._lowlevel_server, json_response=True, stateless=True,
                                               security_settings=_SECURITY)
        async with manager.run():
            _State.manager = manager
            try:
                async with previous(a) as state:
                    yield state
            finally:
                _State.manager = None

    app.router.lifespan_context = lifespan


def tool_reference() -> str:
    """Markdown for ``docs/mcp.md``'s "Tools" section, from the registered tools themselves."""
    import inspect

    lines = []
    for tool in sorted(mcp._tool_manager.list_tools(), key=lambda t: (TOOLS[t.name] != "read", t.name)):
        params = [p for p in tool.parameters.get("properties", {}) if p != "ctx"]
        sig = ", ".join(params)
        lines += [f"### `{tool.name}({sig})`", "",
                  f"**{'Read-only' if TOOLS[tool.name] == 'read' else 'Changes state (needs the token)'}.** "
                  + " ".join(inspect.cleandoc(tool.description or "").split()), ""]
    lines += ["## Prompts", "",
              "A prompt is a ready-made instruction the client fills in and sends as your message. Claude Code lists "
              "each as a slash command, `/mcp__ai-audit__<name>`, its arguments given in order after it.", ""]
    for prompt in sorted(mcp._prompt_manager.list_prompts(), key=lambda p: p.name):
        args = " ".join(f"[{a.name}]" if not a.required else a.name for a in prompt.arguments or [])
        lines += [f"### `/mcp__ai-audit__{prompt.name} {args}`", "",
                  " ".join(inspect.cleandoc(prompt.description or "").split()), ""]
        lines += [f"- `{a.name}`: {a.description or ''}" for a in prompt.arguments or []] + [""]
    return "\n".join(lines).rstrip() + "\n"
