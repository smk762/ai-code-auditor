"""Merge trust from the server's own records, never from what the agent says (packs c37fa2ac16, 29591d0eb7).

``GET /audit/autonomy/decide?repo=&pr=`` used to take the change's class, paths, title and agent from the
caller, who took them from the commit trailers it wrote itself. An agent could name a low-risk class, leave an
irreversible path out, or sign as an agent with a better record. Now the answer is derived:

- **paths, title, draft**: the PR as GitHub has it (``awaiting_evidence.GitHubHub.pull``, the API's GitHub token,
  ``auditor/github_auth.py``). The paths are every file in the PR's diff.
- **packs and class**: ``validate_patch`` appends one line to ``reports/validated_changes.jsonl`` for each run
  that resolved a pack (:func:`record`): the patch's :func:`fingerprint`, the packs it resolved and their finding
  classes. A PR counts only those packs, and only when its diff has the same fingerprint as a run that resolved
  them. A ``Pack:`` trailer no such run backs counts for nothing.
- **agent**: the agent of the per-agent token (``auditor/agent_tokens.py``) that called validate_patch, as the
  server resolved it (``action_log.agent()``), never the request's ``agent`` or an ``Agent:`` trailer. A run
  made with the shared token names no agent and is passed over when an agent's run matches too (#503); with
  only such runs, or matching runs made by different agents, the agent is ``unknown`` (never promoted) and
  ``problem`` says which (:func:`credited_agent`). Agent ids are compared canonically (``trailers.parse_agent``), so
  two spellings of one agent never cancel. The nightly scope metrics credit merged PRs by the same rule
  (``trust_metrics.attribute``), so trust is earned and spent on one record.

Trailers stay display-only. Anything that can't be derived (no GitHub token, GitHub unreachable, a repo with no
GitHub mirror, a diff that can't be read, no resolving run with this fingerprint) is a :class:`Derived` with a
``problem``, and ``autonomy.decide_pr`` fails closed on it: never ``auto_merge``.

The fingerprint keeps each file's path, its add/delete/rename/mode markers and its ``+``/``-`` lines in order,
and drops line numbers, hunk headers, context and ``index`` lines, like ``git patch-id``: the same change still
matches after ``dev`` moves under it, and any added, dropped or edited line doesn't. This file is merge policy
(``autonomy.POLICY_PATHS``).

A binary file is written two ways: GitHub's PR diff (and a plain ``git diff``) says ``Binary files a/x and b/x
differ``, ``git diff --binary`` writes ``GIT binary patch`` and the data. So a run whose patch changes a binary file
is also recorded with its :func:`binary_fingerprint`, which reads both forms as one ``binary`` marker per file, and
a PR whose diff has a binary file matches a run by either fingerprint. Text lines count exactly as in the plain
fingerprint, so two diffs with different text never share one; only the bytes of a binary file aren't compared,
which GitHub's diff can't show. A record from before ``binary_fingerprint`` matches by its plain fingerprint as it
always did.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

RECORD_NAME = "validated_changes.jsonl"
_MARKERS = ("new file mode", "deleted file mode", "old mode", "new mode", "rename from", "rename to",
            "copy from", "copy to", "Binary files", "GIT binary patch")
_BINARY = ("Binary files", "GIT binary patch")  # the two ways a diff writes a changed binary file
_HEADER_RE = re.compile(r'^diff --git "?a/(.+?)"? "?b/(.+?)"?$')


class DiffError(ValueError):
    """A diff whose files can't all be named: nothing is derived from it."""


def _sections(diff: str) -> list[tuple[str, list[str]]]:
    """``(header, lines)`` per file of a ``git diff``/GitHub diff."""
    out: list[tuple[str, list[str]]] = []
    for line in (diff or "").splitlines():
        if line.startswith("diff --git "):
            out.append((line, []))
        elif out:
            out[-1][1].append(line)
        elif line.strip():
            # A patch with no "diff --git" headers (a bare ---/+++ diff) is read as one section.
            out.append(("", [line]))
    return out


def _paths(header: str, lines: list[str]) -> list[str]:
    """Every repo path one file section changes (both sides of a rename). Raises DiffError when none."""
    found: list[str] = []
    for ln in lines:
        for prefix in ("rename from ", "rename to ", "copy from ", "copy to "):
            if ln.startswith(prefix):
                found.append(ln[len(prefix):].strip().strip('"'))
        if ln.startswith(("--- ", "+++ ")) and not ln.endswith("/dev/null"):
            p = ln[4:].strip().strip('"').split("\t", 1)[0]
            found.append(p[2:] if p[:2] in ("a/", "b/") else p)
    if not found and header:
        m = _HEADER_RE.match(header)
        if m and m.group(1) == m.group(2):
            found.append(m.group(1))
        elif m:
            found += [m.group(1), m.group(2)]
    found = [p for p in dict.fromkeys(found) if p and p != "/dev/null"]
    if not found:
        raise DiffError(f"can't name the file in {header or (lines[0] if lines else '')!r}"[:200])
    return found


def diff_paths(diff: str) -> list[str]:
    """Every path a diff changes, in order. Raises DiffError when a file in it can't be named."""
    return list(dict.fromkeys(p for h, lines in _sections(diff) for p in _paths(h, lines)))


def fingerprint(diff: str, *, binary_marker: bool = False) -> str:
    """The change a diff makes, independent of where its hunks sit (see the module docstring). "" for none.
    *binary_marker* reads either way of writing a binary file as one marker (:func:`binary_fingerprint`)."""
    files = []
    for header, lines in _sections(diff):
        keep = [ln for ln in lines if ln.startswith(_MARKERS)
                or (ln[:1] in "+-" and ln and not ln.startswith(("+++ ", "--- ")))]
        if binary_marker:
            keep = ["binary" if ln.startswith(_BINARY) else ln for ln in keep]
        files.append("\0".join(["|".join(_paths(header, lines)), *keep]))
    if not files:
        return ""
    return hashlib.sha256("\n\x1e".join(sorted(files)).encode("utf-8", "surrogateescape")).hexdigest()


def binary_fingerprint(diff: str) -> str:
    """The fingerprint with each binary file's content as one marker, whichever way the diff writes it, or "" for
    a diff with no binary file (its plain :func:`fingerprint` is the whole match)."""
    if not any(ln.startswith(_BINARY) for _, lines in _sections(diff) for ln in lines):
        return ""
    return fingerprint(diff, binary_marker=True)


def _record_path(output_dir: str | Path | None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports") / RECORD_NAME


def record(output_dir: str | Path | None, *, repo: str, patch: str, agent: str, base_sha: str,
           packs: list[dict[str, str]], request: str = "") -> bool:
    """Append one validate_patch run that resolved *packs* (``[{id, class}]``). *agent* is the token's agent
    (``action_log.agent()``) or "": never the request's own claim. Returns False when there is nothing to keep."""
    try:
        fp, bfp = fingerprint(patch), binary_fingerprint(patch)
    except DiffError as exc:
        logger.info("validated change for %s not recorded: %s", repo, exc)
        return False
    if not fp or not packs:
        return False
    line = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "repo": repo, "fingerprint": fp,
            **({"binary_fingerprint": bfp} if bfp else {}),
            "agent": agent or "", "base_sha": base_sha[:12], "packs": packs, **({"request": request} if request else {})}
    path = _record_path(output_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, sort_keys=True) + "\n")
    return True


def matching(output_dir: str | Path | None, repo: str, fp: str, bfp: str = "") -> list[dict[str, Any]]:
    """The recorded runs for *repo* whose patch had fingerprint *fp*, or, for a diff with a binary file, binary
    fingerprint *bfp* (:func:`binary_fingerprint`; "" matches nothing)."""
    out = []
    try:
        lines = _record_path(output_dir).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):  # an unreadable record matches nothing: decide fails closed
        return []
    for raw in lines:
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("repo") != repo:
            continue
        if (fp and rec.get("fingerprint") == fp) or (bfp and rec.get("binary_fingerprint") == bfp):
            out.append(rec)
    return out


# ── the PR ───────────────────────────────────────────────────────────────────

class PrUnavailable(RuntimeError):
    """The PR couldn't be read from GitHub: nothing about it is derived."""


def github_slug(repo: str) -> str:
    """``owner/name`` of *repo* from the mirror config, or "" when it has no GitHub mirror."""
    from auditor.merge_poll import list_poll_targets

    return next((slug for name, slug in list_poll_targets() if name == repo), "")


def fetch_pr(repo: str, number: int) -> dict[str, Any]:
    """The PR from GitHub (``GitHubHub.pull``). Raises PrUnavailable for anything that stops it."""
    from auditor.awaiting_evidence import GitHubHub
    from auditor.github_auth import github_token

    slug = github_slug(repo)
    if not slug:
        raise PrUnavailable(f"{repo} has no GitHub mirror in the mirror config")
    token = github_token()
    if not token:
        raise PrUnavailable("the API has no GitHub token (GITHUB_TOKEN / GH_TOKEN)")
    try:
        return GitHubHub(token).pull(slug, number)
    except Exception as exc:
        raise PrUnavailable(f"GitHub: {type(exc).__name__}: {exc}"[:300]) from exc


@dataclass
class Derived:
    """What the server could establish about a PR. ``paths`` is None when GitHub couldn't be read."""
    pr: int
    paths: list[str] | None = None
    title: str = ""
    draft: bool = False
    head: str = ""
    packs: list[str] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)
    agent: str = ""
    problem: str = ""
    claimed_packs: list[str] = field(default_factory=list)  # Pack: trailers, display only
    claimed_agents: list[str] = field(default_factory=list)  # Agent: trailers, display only

    def as_dict(self) -> dict[str, Any]:
        return {"pr": self.pr, "paths": self.paths, "title": self.title, "draft": self.draft, "head": self.head,
                "packs": self.packs, "classes": self.classes, "agent": self.agent or "unknown",
                "problem": self.problem,
                "unverified_claims": {"packs": [p for p in self.claimed_packs if p not in self.packs],
                                      "agents": [a for a in self.claimed_agents if a != self.agent]}}


def derive(repo: str, number: int, output_dir: str | Path | None = None,
           *, fetch: Callable[[str, int], dict[str, Any]] | None = None) -> Derived:
    """Everything decide needs about PR *number*, from GitHub and validate_patch's record (module docstring)."""
    from auditor import trailers

    d = Derived(pr=number)
    try:
        pr = (fetch or fetch_pr)(repo, number)
    except PrUnavailable as exc:
        d.problem = str(exc)
        return d
    diff = str(pr.get("diff") or "")
    try:
        paths, fp, bfp = diff_paths(diff), fingerprint(diff), binary_fingerprint(diff)
    except DiffError as exc:
        d.problem = f"the PR's diff can't be read: {exc}"
        return d
    if not paths:
        d.problem = "GitHub returned no diff for the PR"
        return d
    d.paths, d.title, d.draft, d.head = paths, str(pr.get("title") or ""), bool(pr.get("draft")), str(pr.get("head") or "")
    msgs = [str(m) for m in pr.get("messages") or []]
    d.claimed_packs = list(dict.fromkeys(p for m in msgs for p in trailers.pack_ids(m)))
    d.claimed_agents = list(dict.fromkeys(a for m in msgs for a in trailers.agents(m)))
    runs = matching(output_dir, repo, fp, bfp)
    if not runs:
        d.problem = ("no validate_patch run resolved a pack on this PR's diff (its fingerprint matches none; "
                     "validate the exact diff the PR carries)")
        return d
    classes: dict[str, str] = {}
    for run in runs:
        for p in run.get("packs") or []:
            if isinstance(p, dict) and p.get("id"):
                classes.setdefault(str(p["id"]), str(p.get("class") or ""))
    d.packs = list(classes)
    d.classes = sorted(set(classes.values()))
    d.agent, problem = credited_agent(runs)
    if not d.agent:
        d.problem = problem
    return d


def credited_agent(runs: list[dict[str, Any]]) -> tuple[str, str]:
    """``(agent, problem)`` for the validate_patch runs on one diff: the one agent whose token made them, else ""
    and why. A run with no agent (the shared token) vouches for nobody, so it can't cancel a run an agent's token
    made on the same diff (#503): re-validating with an agent token must be enough. Two different agents still
    cancel. Ids are compared canonically (``trailers.parse_agent``)."""
    from auditor.trailers import parse_agent

    agents = {parse_agent(str(r.get("agent") or "")) for r in runs} - {""}
    if len(agents) == 1:
        return agents.pop(), ""
    if agents:
        return "", f"the validate_patch runs on this diff were made by {len(agents)} different agents"
    return "", SHARED_TOKEN_ONLY


SHARED_TOKEN_ONLY = ("validated only without an agent token (the shared token), so no agent is credited: "
                     "re-run validate_patch on this exact diff with your own AI_AUDIT_AGENT_TOKEN")
