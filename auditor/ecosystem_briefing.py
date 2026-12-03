"""Generate a compact per-repo ecosystem briefing for injection into audit prompts.

The briefing gives the model situational awareness without fine-tuning:
  - What this repo does and who owns it in the stack
  - Its upstream callers and downstream dependencies (from the graph DB)
  - Its exposed API endpoints (from api_mapper)
  - Cross-repo patterns and security boundaries

Briefing size is kept within a configurable token budget so smaller models aren't
overwhelmed.  The full ecosystem description is only included once at pipeline
start; per-file prompts get a compact repo-scoped summary.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

from ecosystem.api_mapper import discover_api_endpoints

if TYPE_CHECKING:
    from ecosystem.graph_builder import GraphBuilder


# ---------------------------------------------------------------------------
# Ecosystem role table — parsed from ecosystem.md on first access.
# Keeps the briefing current as ecosystem.md evolves without a separate config.
# ---------------------------------------------------------------------------

_ECOSYSTEM_MD = Path(__file__).resolve().parents[1] / "ecosystem" / "ecosystem.md"


def _ecosystem_md() -> Path:
    """The suite's ``ecosystem.md``, or in an audit profile only the profile's own (``auditor/profile.py``)."""
    from auditor.profile import active, ecosystem_doc

    return _ECOSYSTEM_MD if active() is None else ecosystem_doc()

# Matches table rows like: | Taxonomy | [argus-cortex](url) | Shared foundation ... |
_TABLE_ROW = re.compile(r"^\|\s*([^|]+?)\s*\|\s*\[?(\w[\w-]*)\]?[^|]*\|\s*([^|]+?)\s*\|", re.MULTILINE)


def _load_repo_roles() -> dict[str, dict[str, str]]:
    """Return {repo_name: {label, role}} parsed from ecosystem.md repos table."""
    roles: dict[str, dict[str, str]] = {}
    doc = _ecosystem_md()
    if not doc.exists():
        return roles
    text = doc.read_text(encoding="utf-8")
    # Prefer the scanned-repos section so other markdown tables are ignored.
    # Headings are matched as whole lines, so "### Repos", "## Repository layout" or
    # a mention in prose never select the wrong section.
    section = text
    for heading in (r"^## Repos \(scanned\)[ \t]*$", r"^## Repos[ \t]*$"):
        m = re.search(heading, text, re.MULTILINE)
        if m:
            section = text[m.end():]
            end = re.search(r"^## ", section, re.MULTILINE)
            if end:
                section = section[: end.start()]
            break
    skip_repos = {"repo", "name", "---"}
    skip_labels = {"label", "area", "---"}
    for m in _TABLE_ROW.finditer(section):
        label, repo, role = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
        if not repo or not role:
            continue
        if repo.lower() in skip_repos or label.lower() in skip_labels:
            continue
        if role.lower() == "role":
            continue
        roles[repo] = {"label": label, "role": role}
    return roles


_REPO_ROLES: dict[Path, dict[str, dict[str, str]]] = {}


def _get_repo_roles() -> dict[str, dict[str, str]]:
    doc = _ecosystem_md()
    if doc not in _REPO_ROLES:
        _REPO_ROLES[doc] = _load_repo_roles()
    return _REPO_ROLES[doc]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _fit_lines(head: list[str], body: list[str], tail: list[str], max_chars: int,
               omitted_marker) -> str:
    """Join head + as many whole body lines as fit + tail, within ``max_chars``.

    Head and tail are always kept whole (never cut mid-line); body lines are added
    in order while they fit, and ``omitted_marker(n)`` names how many were left out.
    """
    kept: list[str] = []
    for i, line in enumerate(body):
        left = len(body) - i - 1
        trial = head + kept + [line] + ([omitted_marker(left)] if left else []) + tail
        if len("\n".join(trial)) > max_chars:
            break
        kept.append(line)
    omitted = len(body) - len(kept)
    marker = [omitted_marker(omitted)] if omitted else []
    return "\n".join(head + kept + marker + tail)


def build_ecosystem_overview(max_chars: int = 2000) -> str:
    """Return a compact summary of the full ecosystem (used once per pipeline run).

    The header and the pipeline/contract footer are always kept; repo lines fill the
    remaining budget as whole lines, with a "… and N more repos" marker when some
    don't fit.
    """
    roles = _get_repo_roles()
    if not roles:
        return ""
    from auditor.profile import active

    prof = active()
    if prof is not None:  # a profile's repos are not the suite: its own roles, none of the suite's wiring
        body = [f"- **{repo}** ({info['label']}): {info['role']}" for repo, info in roles.items()]
        return _fit_lines(["## Ecosystem Overview", f"The repos audited together in profile {prof.name}:", ""],
                          body, [], max_chars, lambda n: f"- … and {n} more repos")
    head = [
        "## Ecosystem Overview",
        "This codebase is the Argus suite (argus-*) plus shared deps agent-composer and voluptas, and the dragonhound.dev site (dragonhound-site).",
        "",
    ]
    body = [f"- **{repo}** ({info['label']}): {info['role']}" for repo, info in roles.items()]
    tail = [
        "",
        "Pipeline: quarry → curator/lens/studio → forge/proof; darkroom → voluptas (ComfyUI).",
        "Shared AI/RAG: argus-* → agent-composer (rag-chat, rag-ingest, Qdrant).",
        "Night auditor publishes mithrandir status from Dragon; scan branch is dev.",
        "argus-cortex owns taxonomy/wire schemas; do not reimplement in demo UIs.",
    ]
    return _fit_lines(head, body, tail, max_chars, lambda n: f"- … and {n} more repos")


# Directories never searched for endpoints: VCS, envs, caches, build output and tests.
_ENDPOINT_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "env", ".tox", "__pycache__",
    "build", "dist", "site-packages", ".mypy_cache", ".pytest_cache",
    # test suites: their routes are fixtures ("GET /a"), not the repo's API surface
    "tests", "test", "fixtures",
})


def _discover_repo_endpoints(repo_path: Path) -> list[str]:
    """Endpoints in the repo's own .py files: deduplicated, sorted, env/build dirs pruned."""
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(repo_path):
        dirnames[:] = sorted(d for d in dirnames if d not in _ENDPOINT_SKIP_DIRS)
        for name in sorted(filenames):
            if name.endswith(".py"):
                found.update(discover_api_endpoints(Path(dirpath) / name))
    return sorted(found)


def build_repo_briefing(
    repo_name: str,
    repo_path: Path,
    graph: "GraphBuilder | None" = None,
    max_chars: int = 1200,
) -> str:
    """Return a per-repo context block for injection into audit prompts.

    Includes: role in the stack, upstream callers, downstream dependencies,
    discovered API endpoints, and relevant security notes.
    """
    roles = _get_repo_roles()
    head: list[str] = ["## Repo Context"]

    # Role
    info = roles.get(repo_name)
    if info:
        head.append(f"**{repo_name}** — {info['label']}: {info['role']}")
    else:
        head.append(f"**{repo_name}** — role not recorded in ecosystem.md")

    # Security notes derived from role: the most audit-relevant part, so they are
    # budgeted first and never cut by long dependency or endpoint lists.
    _add_security_notes(repo_name, info, head)

    body: list[str] = []
    # Graph relationships
    if graph is not None:
        deps = graph.query_dependencies(repo_name)
        callers = graph.query_callers(repo_name)
        if deps:
            body.append(f"Depends on: {', '.join(deps)}")
        if callers:
            body.append(f"Called by: {', '.join(callers)}")

    # API endpoints
    endpoints = _discover_repo_endpoints(repo_path)
    if endpoints:
        sample = endpoints[:12]
        body.append(f"Exposes endpoints: {', '.join(sample)}")
        if len(endpoints) > 12:
            body.append(f"  … and {len(endpoints) - 12} more")

    return _fit_lines(head, body, [], max_chars,
                      lambda n: f"… truncated ({n} more line{'s' if n != 1 else ''})")


def build_file_briefing(
    repo_name: str,
    file_path: Path,
    repo_path: Path,
    graph: "GraphBuilder | None" = None,
) -> str:
    """One-line context prepended to per-file audit prompts.

    Keeps per-file prompts small while still giving role context.
    """
    roles = _get_repo_roles()
    info = roles.get(repo_name, {})
    role_hint = info.get("label", repo_name)
    rel = file_path.relative_to(repo_path) if file_path.is_relative_to(repo_path) else file_path.name
    return f"[{role_hint} / {repo_name}] Auditing: {rel}"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_SECURITY_NOTES: dict[str, list[str]] = {
    "argus-cortex": [
        "Shared taxonomy and wire schemas — breaking changes affect the whole suite.",
        "Validate versioned schema migrations carefully.",
    ],
    "argus-darkroom": [
        "Guarded generation path — policy/verdict checks must not be bypassable.",
        "Do not embed ComfyUI runtime here; call voluptas.",
    ],
    "argus-mint": [
        "Provenance / on-chain paths — treat keys, IPFS pins, and Merkle roots as sensitive.",
    ],
    "argus-quarry": [
        "Acquisition of third-party images — license/provenance metadata must stay attached.",
    ],
    "agent-composer": [
        "RAG chat + ingest service. User queries reach the LLM — sanitise inputs that feed into retrieval or generation.",
        "Signed ingest endpoint — HMAC validation must be applied before any Qdrant writes; replay window (nonce DB) must be checked on every request.",
        "Cloudflare Zero Trust is the auth layer; do not add routes that bypass it.",
    ],
    "voluptas": [
        "ComfyUI GPU node — LAN-facing workflow API; do not expose unauthenticated to the public internet.",
        "Workflow and path inputs must be validated to prevent traversal / arbitrary execution.",
    ],
}


def _add_security_notes(
    repo_name: str,
    info: dict[str, str] | None,
    lines: list[str],
) -> None:
    notes = _SECURITY_NOTES.get(repo_name, [])
    if notes:
        lines.append("Security context:")
        for note in notes:
            lines.append(f"  • {note}")
