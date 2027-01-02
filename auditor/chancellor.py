"""Chancellor two-stage prescreen and single top-model counsel across 6 feeds (#2267).

Chancellor prepares a concise, leverage-prioritized human decision digest from 6 live feeds:

1. ``needs_human_prs`` — open PRs carrying ``needs-human``, live-verified against the forge so closed,
   merged, or unlabelled PRs are dropped as stale, ranked by unblock leverage (:func:`waiting_pr.waits_for`).
2. ``unapplied_harness_commands`` — merged PRs touching harness/policy paths or carrying post-merge
   ``ai-audit harness-change add`` (or timer/CLI) commands that are not yet recorded in
   ``<output_dir>/harness_changes.jsonl``.
3. ``proposed_adrs`` — ``docs/adr/*.md`` files on ``dev`` with status ``proposed`` (skipping templates,
   READMEs, and fixtures), enriched with age and post-merge drift signals (commits, open packs, reverts)
   so counsel proactively suggests rethinking or superseding stale/drifted ADRs.
4. ``pending_approvals`` — pending human approvals from ``<output_dir>`` (unapproved module cycles,
   unapproved extraction candidates, unlabelled harm candidates).
5. ``eval_proposals`` — pending strict-Weismann germline routing proposals from
   ``<output_dir>/eval_proposals.json``.
6. ``pack_decisions`` — packs agents refused, which nothing offers again until a person decides, and packs a person
   closed that an agent, or a later scan or GC, asks them to look at again: with who asks and why
   (``pack_decisions.waiting``, :mod:`auditor.reconsider`). By severity and age, each linking to its place on ``/ui/decisions``. At most
   :data:`PACKS_LISTED` get a card, so the digest's price doesn't grow with the backlog; ``feed_counts`` has them all
   and ``not_listed`` says how many have no card.

A feed that couldn't be read, or was read only in part, is in the digest's ``unread_feeds`` with the reason, and
``complete`` is then false: an unread feed is never reported as one with nothing in it (its count is ``None``).

Stage 1 runs deterministic live collection plus an optional cheap-model prescreen filter. Stage 2 pins
counsel generation to a single top model (``claude-opus-5-6`` by default). All repo, PR, comment, and ADR
prose is fenced with :func:`auditor.untrusted.block` before entering any prompt. ``dry_run=True`` computes
exact token estimates and USD cost from ``config/models.yaml`` (:mod:`auditor.model_registry`) with zero
paid API calls.
"""
from __future__ import annotations

import fnmatch
import json
import logging
import posixpath
import re
import shlex
import subprocess
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import yaml
from argus_cortex.fs import PathRefused, safe_join
from argus_cortex.hashing import sha256_hex
from argus_cortex.timestamps import utc_now_iso

from auditor import (
    autonomy,
    chancellor_deferrals,
    eval_bot,
    decisions as decision_store,
    extraction,
    harm_labels,
    harness_changes,
    model_registry,
    pack_decisions,
    pr_labeller,
    pr_labels,
    repo_paths,
    spend_ledger,
    structure_packs,
    textio,
    untrusted,
    waiting_pr,
    work,
    yamlio,
)
from auditor.chancellor_forge import MAX_CONCURRENT_FETCH, FeedUnread, GhForgeClient, PullRequestRecord

logger = logging.getLogger(__name__)

DEFAULT_COUNSEL_MODEL = "claude-opus-5-6"
DEFAULT_PRESCREEN_MODEL = "claude-haiku-5-5"
FEEDS: tuple[str, ...] = (
    "needs_human_prs",
    "unapplied_harness_commands",
    "proposed_adrs",
    "pending_approvals",
    "eval_proposals",
    "pack_decisions",
)
PACKS_LISTED = 5  # cards for refused packs in one digest; the page they link to has every one
ADR_SKIP_FILES = frozenset({"0000-template.md", "readme.md"})
ADR_STALE_DAYS = 14
# The one repo whose merged PRs count as harness changes by the paths they touch, with no command in their text.
HARNESS_REPO = "ai-code-auditor"

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---(?:\s*\n|\Z)", re.DOTALL)
_TABLE_STATUS_RE = re.compile(
    r"^\|\s*\**\s*status\s*\**\s*\|\s*`?\**([^|\n`*]+?)`?\**\s*\|",
    re.IGNORECASE | re.MULTILINE,
)
_INLINE_STATUS_RE = re.compile(
    r"^(?:[-*]\s+)?\**\s*status\s*\**:\**\s*`?\**([a-zA-Z_-]+)",
    re.IGNORECASE | re.MULTILINE,
)
_HEADING_STATUS_RE = re.compile(
    r"^##\s+status\s*\n+\s*`?\**([a-zA-Z_-]+)",
    re.IGNORECASE | re.MULTILINE,
)
_TITLE_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
_CITED_PATH_RE = re.compile(
    r"`([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9_]+)`"
)
_HARNESS_CMD_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:\$\s*)?(ai-audit\s+harness-change\s+add[^\n]*)",
    re.IGNORECASE,
)
# Shell metacharacters. Post-merge matches are rejected when this hits, before they are stored.
# Newline is a command boundary, so the line-tail lookahead omits it: a trailing newline is not injection.
_SHELL_META_RE = re.compile(r"[;&|`$\n\r<>]")
_SAFE_POST_MERGE_ARG = r"[A-Za-z0-9_./:=@%+,~-]+"
_SAFE_POST_MERGE_ARG_RE = re.compile(rf"^{_SAFE_POST_MERGE_ARG}$")
_POST_MERGE_AI_AUDIT_CMDS = frozenset({
    "merge-poll", "merge-refresh", "packs", "eval", "autonomy",
})
_POST_MERGE_SYSTEMCTL_VERBS = frozenset({
    "enable", "restart", "start", "daemon-reload",
})
_POST_MERGE_INSTALL_RE = re.compile(r"scripts/install_[A-Za-z0-9_.-]+\.sh", re.IGNORECASE)
_POST_MERGE_CMD_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:\$\s*)?((?:ai-audit\s+(?:merge-poll|merge-refresh|packs|eval|autonomy)|"
    r"(?:sudo\s+)?systemctl\s+(?:enable|restart|start|daemon-reload)|"
    r"bash\s+scripts/install_[A-Za-z0-9_.-]+\.sh)"
    rf"(?:[ \t]+{_SAFE_POST_MERGE_ARG})*)"
    # Same metacharacters as _SHELL_META_RE, minus newline (already the line boundary).
    r"(?![^\n]*[;&|`$<>\r])",
    re.IGNORECASE,
)
_REVERT_RE = re.compile(r"\brevert\b", re.IGNORECASE)
_CODE_FENCE_STRIP_RE = re.compile(r"^```[A-Za-z0-9_-]*\s*$|^```\s*$", re.MULTILINE)
_SAFE_HEADER_RE = re.compile(r"[^A-Za-z0-9._:#/-]+")


# ── Domain records ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class AdrFile:
    """An ADR markdown file plus git history signals on ``dev``."""

    repo: str
    path: str
    slug: str
    content: str
    landed_at: str = ""
    landed_sha: str = ""
    drift_commits: tuple[dict[str, Any], ...] = ()
    reverts: tuple[dict[str, Any], ...] = ()
    url: str = ""


@dataclass(frozen=True)
class DecisionOption:
    """One actionable option presented on a Chancellor decision card."""

    id: str
    label: str
    tradeoffs: str
    recommended: bool = False
    action: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "tradeoffs": self.tradeoffs,
            "recommended": self.recommended,
            "action": self.action,
        }


@dataclass(frozen=True)
class RawFeedItem:
    """Stage 1 normalized item prior to Stage 2 counsel synthesis."""

    item_id: str
    feed: str
    repo: str
    title: str
    url: str
    summary: str
    blocks_count: int = 0
    blocks_prs: tuple[str, ...] = ()
    rethink_suggested: bool = False
    priority_score: float = 0.0
    fingerprint: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    deferred: bool = False
    deferral_status: dict[str, Any] | None = None
    resurfaced_from_deferral: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "feed": self.feed,
            "repo": self.repo,
            "title": self.title,
            "url": self.url,
            "summary": self.summary,
            "blocks_count": self.blocks_count,
            "blocks_prs": list(self.blocks_prs),
            "rethink_suggested": self.rethink_suggested,
            "priority_score": self.priority_score,
            "fingerprint": dict(self.fingerprint),
            "metadata": dict(self.metadata),
            "deferred": self.deferred,
            "deferral_status": self.deferral_status,
            "resurfaced_from_deferral": self.resurfaced_from_deferral,
        }


@dataclass(frozen=True)
class DecisionCard:
    """Stage 2 structured decision card ready for human review."""

    item_id: str
    feed: str
    repo: str
    title: str
    url: str
    priority_score: float
    blocks_count: int
    blocks_prs: tuple[str, ...]
    why_needed: str
    counsel: str
    options: tuple[DecisionOption, ...]
    deferral_status: dict[str, Any] | None = None
    resurfaced_from_deferral: dict[str, Any] | None = None
    rethink_suggested: bool = False
    fingerprint: dict[str, Any] = field(default_factory=dict)
    deferred: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "feed": self.feed,
            "repo": self.repo,
            "title": self.title,
            "url": self.url,
            "priority_score": self.priority_score,
            "blocks_count": self.blocks_count,
            "blocks_prs": list(self.blocks_prs),
            "why_needed": self.why_needed,
            "counsel": self.counsel,
            "options": [opt.to_dict() for opt in self.options],
            "deferral_status": self.deferral_status,
            "resurfaced_from_deferral": self.resurfaced_from_deferral,
            "rethink_suggested": self.rethink_suggested,
            "fingerprint": dict(self.fingerprint),
            "deferred": self.deferred,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class UnreadFeed:
    """A feed read in part (*partial*) or not at all, why, and which repos or files were missed."""

    feed: str
    reason: str
    missed: tuple[str, ...] = ()
    partial: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"feed": self.feed, "reason": self.reason, "missed": list(self.missed), "partial": self.partial}


@dataclass(frozen=True)
class CostEstimate:
    """Estimated token and USD cost for Stage 1 prescreen + Stage 2 counsel."""

    prescreen_model: str
    counsel_model: str
    prescreen_input_tokens: int
    prescreen_output_tokens: int
    prescreen_usd: float
    counsel_input_tokens: int
    counsel_output_tokens: int
    counsel_usd: float
    total_usd: float
    item_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "prescreen_model": self.prescreen_model,
            "counsel_model": self.counsel_model,
            "prescreen_input_tokens": self.prescreen_input_tokens,
            "prescreen_output_tokens": self.prescreen_output_tokens,
            "prescreen_usd": self.prescreen_usd,
            "counsel_input_tokens": self.counsel_input_tokens,
            "counsel_output_tokens": self.counsel_output_tokens,
            "counsel_usd": self.counsel_usd,
            "total_usd": self.total_usd,
            "item_count": self.item_count,
        }


@dataclass(frozen=True)
class ChancellorDigest:
    """Complete digest returned by :func:`build_digest`."""

    generated_at: str
    dry_run: bool
    prescreen_model: str
    counsel_model: str
    cards: tuple[DecisionCard, ...]
    deferred_count: int
    stale_dropped_count: int
    feed_counts: dict[str, int | None]  # None: unread, and nothing found in what was read
    cost_estimate: CostEstimate
    total_active_count: int = 0
    returned_count: int = 0
    counsel_prompt_preview: str = ""
    unread_feeds: tuple[UnreadFeed, ...] = ()
    not_listed: dict[str, int] = field(default_factory=dict)  # counted in feed_counts, with no card

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "generated_at": self.generated_at,
            "dry_run": self.dry_run,
            "prescreen_model": self.prescreen_model,
            "counsel_model": self.counsel_model,
            "cards": [card.to_dict() for card in self.cards],
            "total_active_count": self.total_active_count,
            "returned_count": self.returned_count or len(self.cards),
            "deferred_count": self.deferred_count,
            "stale_dropped_count": self.stale_dropped_count,
            "feed_counts": dict(self.feed_counts),
            "not_listed": dict(self.not_listed),
            "complete": not self.unread_feeds,
            "unread_feeds": [u.to_dict() for u in self.unread_feeds],
            "cost_estimate": self.cost_estimate.to_dict(),
        }
        if self.counsel_prompt_preview:
            out["counsel_prompt_preview"] = self.counsel_prompt_preview
        return out


# ── Injectable protocols & production adapters ───────────────────────────────


class ForgeClient(Protocol):
    """Live forge client used by Stage 1 to read and verify PR state. What it can't read it raises as
    :class:`FeedUnread`, with what it could."""

    def list_open_prs(self, repo: str | None = None) -> Sequence[PullRequestRecord]: ...

    def get_pr(self, slug: str, number: int) -> PullRequestRecord | None: ...

    def list_merged_prs(
        self, repo: str | None = None, *, since_days: int = 30
    ) -> Sequence[PullRequestRecord]: ...


class ChancellorSources(Protocol):
    """Injectable source facade covering all 6 Chancellor feeds."""

    def list_open_prs(self, repo: str | None = None) -> Sequence[PullRequestRecord]: ...

    def verify_pr(self, slug: str, number: int) -> PullRequestRecord | None: ...

    def list_merged_prs(
        self, repo: str | None = None, *, since_days: int = 30
    ) -> Sequence[PullRequestRecord]: ...

    def list_adr_files(self, repo: str | None = None) -> Sequence[AdrFile]: ...

    def read_harness_changes(self) -> list[dict[str, Any]]: ...

    def read_open_packs(self) -> list[dict[str, Any]]: ...

    def read_pending_approvals(self) -> list[dict[str, Any]]: ...

    def read_eval_proposals(self) -> list[dict[str, Any]]: ...

    def read_pack_decisions(self) -> list[dict[str, Any]]: ...


LlmComplete = Callable[[str, str], str]


def _parse_iso_utc(iso_ts: str) -> datetime | None:
    if not iso_ts:
        return None
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class DefaultChancellorSources:
    """Default production implementation of :class:`ChancellorSources`."""

    def __init__(
        self,
        output_dir: str | Path,
        *,
        mirrors: Mapping[str, Path] | None = None,
        forge: ForgeClient | None = None,
        owner: str = "smk762",
        structure_decisions_path: str | Path | None = None,
        extraction_decisions_path: str | Path | None = None,
        patient: bool = False,
    ) -> None:
        self.output_dir = Path(output_dir)
        self._mirrors = dict(mirrors) if mirrors is not None else None
        self.owner = owner
        self._forge = forge
        self._structure_decisions_path = structure_decisions_path
        self._extraction_decisions_path = extraction_decisions_path
        self._patient = patient

    def _get_mirrors(self) -> dict[str, Path]:
        if self._mirrors is not None:
            return self._mirrors
        return repo_paths.mirror_paths()

    def _get_forge(self) -> ForgeClient:
        if self._forge is None:
            self._forge = GhForgeClient(
                owner=self.owner, repos=sorted(self._get_mirrors()), store=self.output_dir,
                keep=lambda pr: any(_harness_signs(pr)), rules=_harness_rules(), patient=self._patient)
        return self._forge

    def list_open_prs(self, repo: str | None = None) -> Sequence[PullRequestRecord]:
        return self._get_forge().list_open_prs(repo)

    def verify_pr(self, slug: str, number: int) -> PullRequestRecord | None:
        return self._get_forge().get_pr(slug, number)

    def list_merged_prs(self, repo: str | None = None, *, since_days: int = 30) -> Sequence[PullRequestRecord]:
        return self._get_forge().list_merged_prs(repo, since_days=since_days)

    def read_harness_changes(self) -> list[dict[str, Any]]:
        return harness_changes.load(self.output_dir)

    def read_open_packs(self) -> list[dict[str, Any]]:
        idx_path = self.output_dir / "agent_packs" / "INDEX.json"
        try:
            raw = json.loads(textio.read_text_lenient(idx_path))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            logger.warning("chancellor: failed reading %s: %s", idx_path, exc)
            return []
        packs = raw.get("packs") if isinstance(raw, Mapping) else None
        if not isinstance(packs, list):
            return []
        open_states = {"open", "claimed", "in_progress", "unverified"}
        return [
            dict(p)
            for p in packs
            if isinstance(p, Mapping) and str(p.get("status") or "open").lower() in open_states
        ]

    def read_pending_approvals(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        unread: dict[str, str] = {}
        # 1. Explicit pending_approvals.json if present
        explicit = self.output_dir / "pending_approvals.json"
        if explicit.is_file():
            try:
                raw = json.loads(textio.read_text_lenient(explicit))
                rows = raw.get("approvals") if isinstance(raw, Mapping) else raw
                if isinstance(rows, list):
                    for item in rows:
                        if isinstance(item, Mapping) and item.get("id"):
                            out.append(dict(item))
            except (OSError, ValueError) as exc:
                logger.warning("chancellor: failed reading %s: %s", explicit, exc)
                unread[explicit.name] = _unreadable(explicit.name, exc)

        # 2. Unapproved module cycles (structure report vs decisions)
        struct_path = self.output_dir / "structure.json"
        if not struct_path.is_file():
            struct_path = self.output_dir / "structure_report.json"
        if struct_path.is_file():
            try:
                rep = json.loads(textio.read_text_lenient(struct_path))
                dec_fallback = self.output_dir / "structure_decisions.json"
                dec_path = (
                    Path(self._structure_decisions_path)
                    if self._structure_decisions_path is not None
                    else (dec_fallback if dec_fallback.is_file() else Path(structure_packs.decisions_path()))
                )
                decisions = decision_store.load_decisions(dec_path)
                for repo_name, rdata in sorted((rep.get("repos") or {}).items()):
                    for cyc in (rdata.get("cycles") or []) if isinstance(rdata, Mapping) else []:
                        members = [str(m) for m in (cyc.get("members") or [])]
                        cid = str(cyc.get("id") or "")
                        if not cid and members:
                            cid = structure_packs.cycle_id(str(repo_name), members)
                        if cid and cid not in decisions:
                            out.append({
                                "kind": "module_cycle",
                                "id": cid,
                                "repo": str(repo_name),
                                "title": f"Approve module cycle cut in {repo_name} ({len(members)} modules)",
                                "details": f"Members: {', '.join(members[:6])}",
                            })
            except (OSError, ValueError) as exc:
                logger.warning("chancellor: failed reading structure approvals: %s", exc)
                unread[struct_path.name] = _unreadable(struct_path.name, exc)

        # 3. Unapproved extraction candidates
        ext_path = self.output_dir / "extraction_candidates.yaml"
        if ext_path.is_file():
            try:
                ext_raw = yamlio.safe_load(textio.read_text_lenient(ext_path)) or {}
                dec_fallback = self.output_dir / "extraction_decisions.json"
                dec_path = (
                    Path(self._extraction_decisions_path)
                    if self._extraction_decisions_path is not None
                    else (dec_fallback if dec_fallback.is_file() else Path(extraction.decisions_path()))
                )
                decisions = decision_store.load_decisions(dec_path)
                for cand in (ext_raw.get("candidates") or []) if isinstance(ext_raw, Mapping) else []:
                    if not isinstance(cand, Mapping) or not cand.get("id"):
                        continue
                    cid = str(cand["id"])
                    if cid not in decisions:
                        repos = [str(r) for r in (cand.get("repos_involved") or [])]
                        out.append({
                            "kind": "extraction",
                            "id": cid,
                            "repo": repos[0] if repos else "ecosystem",
                            "title": str(cand.get("title") or f"Extraction candidate {cid}"),
                            "details": str(cand.get("rationale") or f"Repos: {', '.join(repos)}"),
                        })
            except (OSError, ValueError, yaml.YAMLError) as exc:
                logger.warning("chancellor: failed reading extraction candidates: %s", exc)
                unread[ext_path.name] = _unreadable(ext_path.name, exc)

        # 4. Unlabelled harm candidates
        if (self.output_dir / harm_labels.TRUST_REPORT_NAME).is_file():
            try:
                for cand in harm_labels.pending(self.output_dir):
                    cid = str(cand.get("id") or "")
                    if not cid:
                        continue
                    out.append({
                        "kind": "harm_candidate",
                        "id": cid,
                        "repo": str(cand.get("repo") or ""),
                        "title": f"Label harm candidate on {cand.get('repo')}#{cand.get('number')}",
                        "url": str(cand.get("pr") or ""),
                        "details": str(cand.get("subject") or "Fix-forward commit awaiting harm label"),
                    })
            except (OSError, ValueError) as exc:
                logger.warning("chancellor: failed reading harm candidates: %s", exc)
                unread[harm_labels.TRUST_REPORT_NAME] = _unreadable(harm_labels.TRUST_REPORT_NAME, exc)

        if unread:
            raise FeedUnread(unread, out)
        return out

    def read_eval_proposals(self) -> list[dict[str, Any]]:
        path = self.output_dir / "eval_proposals.json"
        try:
            raw = json.loads(textio.read_text_lenient(path))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            logger.warning("chancellor: failed reading %s: %s", path, exc)
            raise FeedUnread({path.name: _unreadable(path.name, exc)}, nothing_read=True) from exc
        rows = raw.get("proposals") if isinstance(raw, Mapping) else raw
        if not isinstance(rows, list):
            return []
        pending_states = {"", "pending", "open", "proposed"}
        return [
            item
            for item in eval_bot.with_decisions(self.output_dir, (r for r in rows if isinstance(r, Mapping)))
            if str(item.get("status") or "pending").strip().lower() in pending_states
        ]

    def read_pack_decisions(self) -> list[dict[str, Any]]:
        try:
            return pack_decisions.waiting(self.output_dir)
        except pack_decisions.Unreadable as exc:
            logger.warning("chancellor: refused packs: %s", exc)
            raise FeedUnread({"refused packs": str(exc)}, nothing_read=True) from exc

    def list_adr_files(self, repo: str | None = None) -> list[AdrFile]:
        mirrors = self._get_mirrors()
        targets = [
            (repo_name, Path(root))
            for repo_name, root in sorted(mirrors.items())
            if not repo or repo_name == repo
        ]
        # A mirror that isn't there says nothing about its repo's ADRs.
        gone = {name: "its mirror is missing" for name, root in targets if not root.exists()}
        targets = [(name, root) for name, root in targets if name not in gone]
        out: list[AdrFile] = []
        if targets:
            with ThreadPoolExecutor(max_workers=min(MAX_CONCURRENT_FETCH, len(targets))) as pool:
                for batch in pool.map(lambda item: _scan_repo_adrs(item[0], item[1], owner=self.owner), targets):
                    out.extend(batch)
        if gone:
            raise FeedUnread(gone, out, nothing_read=not targets)
        return out


def _unreadable(name: str, exc: Exception) -> str:
    return f"{name} could not be read ({type(exc).__name__})"


# ── Git / ADR helpers ────────────────────────────────────────────────────────


def _run_git(mirror: Path, args: Sequence[str]) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(mirror), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("git -C %s %s failed: %s", mirror, " ".join(args[:2]), exc)
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _should_skip_adr_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("/")
    parts = [p.lower() for p in Path(norm).parts]
    if not parts or not norm.lower().endswith(".md"):
        return True
    if parts[-1] in ADR_SKIP_FILES:
        return True
    return "fixtures" in parts


def parse_adr_status(content: str) -> str:
    """Extract normalized lowercase ADR status from YAML frontmatter, markdown table, or status line."""
    text = str(content or "").replace("\r\n", "\n")
    fm = _FRONTMATTER_RE.match(text)
    if fm:
        try:
            loaded = yamlio.safe_load(fm.group(1))
        except yaml.YAMLError:
            loaded = None
        if isinstance(loaded, Mapping) and loaded.get("status"):
            return str(loaded["status"]).strip().lower()
    if m := _TABLE_STATUS_RE.search(text):
        return m.group(1).strip().lower()
    if m := _INLINE_STATUS_RE.search(text):
        return m.group(1).strip().lower()
    if m := _HEADING_STATUS_RE.search(text):
        return m.group(1).strip().lower()
    return ""


def extract_adr_title(content: str, fallback: str) -> str:
    if m := _TITLE_RE.search(str(content or "")):
        return m.group(1).strip()
    return fallback


def extract_cited_paths(content: str) -> list[str]:
    """Extract normalized repo-relative file paths referenced in backticks inside an ADR.

    Absolute paths and paths containing ``..`` traversal segments are dropped so downstream
    ``git log -- <paths>`` calls never fail with ``outside repository``.
    """
    seen: list[str] = []
    for match in _CITED_PATH_RE.findall(str(content or "")):
        raw = match.strip().replace("\\", "/")
        if not raw or raw.startswith("/") or "\x00" in raw:
            continue
        norm = posixpath.normpath(raw)
        if norm in ("", ".", "..") or norm.startswith(("../", "/")):
            continue
        if norm.startswith("docs/adr/"):
            continue
        if norm not in seen:
            seen.append(norm)
    return seen


def _scan_repo_adrs(repo_name: str, mirror: Path, *, owner: str = "smk762") -> list[AdrFile]:
    if not mirror.exists():
        return []
    ref = "origin/dev"
    ls_out = _run_git(mirror, ["ls-tree", "-r", "--name-only", ref, "--", "docs/adr"])
    use_git = ls_out is not None
    if not use_git:
        ref = "HEAD"
        ls_out = _run_git(mirror, ["ls-tree", "-r", "--name-only", ref, "--", "docs/adr"])
        use_git = ls_out is not None

    rel_paths: list[str] = []
    if use_git and ls_out is not None:
        rel_paths = [line.strip() for line in ls_out.splitlines() if line.strip()]
    else:
        adr_dir = mirror / "docs" / "adr"
        if adr_dir.is_dir() and not adr_dir.is_symlink():
            for p in sorted(adr_dir.rglob("*.md")):
                if p.is_symlink() or not p.is_file():
                    continue
                rel_paths.append(p.relative_to(mirror).as_posix())

    adrs: list[AdrFile] = []
    for rel in sorted(rel_paths):
        if _should_skip_adr_path(rel):
            continue
        if use_git:
            content = _run_git(mirror, ["show", f"{ref}:{rel}"])
            if content is None:
                continue
        else:
            try:
                adr_file = safe_join(mirror, rel, label="ADR path")
                if adr_file.is_symlink() or not adr_file.is_file():
                    continue
                content = adr_file.read_text(encoding="utf-8", errors="replace")
            except (OSError, PathRefused):
                continue

        landed_sha = ""
        landed_at = ""
        drift_commits: list[dict[str, Any]] = []
        reverts: list[dict[str, Any]] = []
        if use_git:
            log_line = _run_git(
                mirror,
                ["log", "-n", "1", "--diff-filter=A", "--format=%H|%cI", ref, "--", rel],
            )
            if not (log_line and log_line.strip()):
                log_line = _run_git(mirror, ["log", "-n", "1", "--format=%H|%cI", ref, "--", rel])
            if log_line and "|" in log_line.strip():
                landed_sha, landed_at = log_line.strip().split("|", 1)

            cited = extract_cited_paths(content)
            if landed_sha and cited:
                drift_out = _run_git(
                    mirror,
                    ["log", f"{landed_sha}..{ref}", "--format=%H|%cI|%s", "--", *cited[:20]],
                )
                for line in (drift_out or "").splitlines():
                    parts = line.split("|", 2)
                    if len(parts) != 3:
                        continue
                    entry = {"sha": parts[0], "at": parts[1], "subject": parts[2]}
                    drift_commits.append(entry)
                    if _REVERT_RE.search(parts[2]):
                        reverts.append(entry)

        slug = Path(rel).stem
        url = f"https://github.com/{owner}/{repo_name}/blob/dev/{rel}"
        adrs.append(
            AdrFile(
                repo=repo_name,
                path=rel,
                slug=slug,
                content=content,
                landed_at=landed_at,
                landed_sha=landed_sha,
                drift_commits=tuple(drift_commits),
                reverts=tuple(reverts),
                url=url,
            )
        )
    return adrs


# ── Harness command extraction & cross-checking ──────────────────────────────


def _touches_harness_paths(paths: Sequence[str]) -> list[str]:
    globs = (*autonomy.POLICY_PATHS, *pr_labeller.HARNESS_PATHS)
    hits: list[str] = []
    for raw in paths:
        norm = str(raw or "").strip().removeprefix("./").lower()
        if any(fnmatch.fnmatch(norm, g.lower()) for g in globs):
            hits.append(str(raw))
    return hits


def _normalize_shell_cmd(raw: str) -> str:
    joined = re.sub(r"\\\s*\n\s*", " ", raw)
    return " ".join(joined.strip().split())


def extract_harness_commands(text: str) -> list[str]:
    """Extract post-merge ``ai-audit harness-change add`` and related commands from PR prose.

    Post-merge matches containing shell metacharacters, or trailing arguments outside a safe
    set, are dropped before they can be stored or run.
    """
    cleaned = _CODE_FENCE_STRIP_RE.sub("", str(text or "").replace("\r\n", "\n"))
    joined = re.sub(r"\\[ \t]*\n[ \t]*", " ", cleaned)
    found: list[str] = []
    for pattern in (_HARNESS_CMD_RE, _POST_MERGE_CMD_RE):
        for match in pattern.findall(joined):
            cmd = _normalize_shell_cmd(match)
            if pattern is _POST_MERGE_CMD_RE:
                cmd = _safe_post_merge_command(cmd)
            if cmd and cmd not in found:
                found.append(cmd)
    return found


def _parse_harness_cmd_args(cmd: str) -> tuple[str, str]:
    """Extract ``(--metric, --change)`` values from an ``ai-audit harness-change add`` command."""
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    metric = ""
    change = ""
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--metric" and i + 1 < len(tokens):
            metric = tokens[i + 1].strip()
            i += 2
            continue
        if tok.startswith("--metric="):
            metric = tok.split("=", 1)[1].strip()
        elif tok == "--change" and i + 1 < len(tokens):
            change = tokens[i + 1].strip()
            i += 2
            continue
        elif tok.startswith("--change="):
            change = tok.split("=", 1)[1].strip()
        i += 1
    return metric, change


# The only flags a PR's own command may carry into an executable action; PRs often call ``--why`` ``--rationale``.
_ACTION_FLAGS = {
    "--component": "component", "--change": "change", "--why": "why", "--rationale": "why",
    "--metric": "metric", "--expect": "expect", "--better": "better",
}
_ACTION_CHOICES = {
    "component": harness_changes.COMPONENTS, "expect": harness_changes.EXPECTS, "better": ("up", "down"),
}
_METRIC_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")


def _post_merge_argv_ok(parts: Sequence[str]) -> bool:
    """True when *parts* is an allowlisted post-merge command with safe arguments."""
    if not parts or any(_SAFE_POST_MERGE_ARG_RE.fullmatch(part) is None for part in parts):
        return False
    idx = 1 if parts[0].lower() == "sudo" else 0
    if idx >= len(parts):
        return False
    head = parts[idx].lower()
    rest = parts[idx + 1:]
    if head == "ai-audit":
        return bool(rest) and rest[0].lower() in _POST_MERGE_AI_AUDIT_CMDS
    if head == "systemctl":
        return bool(rest) and rest[0].lower() in _POST_MERGE_SYSTEMCTL_VERBS
    if head == "bash":
        return bool(rest) and _POST_MERGE_INSTALL_RE.fullmatch(rest[0]) is not None
    return False


def _safe_post_merge_command(raw_cmd: str) -> str:
    """Return a shell-safe post-merge command, or ``""`` if it must not be stored or run.

    Rejects shell metacharacters (:data:`_SHELL_META_RE`) and any argument outside the safe
    set, then re-emits an argv-quoted string so a later shell cannot reinterpret the tokens.
    """
    if not raw_cmd or _SHELL_META_RE.search(raw_cmd):
        return ""
    try:
        parts = shlex.split(raw_cmd)
    except ValueError:
        return ""
    if not _post_merge_argv_ok(parts):
        return ""
    return " ".join(shlex.quote(part) for part in parts)


def _safe_harness_action(cmd: str, *, repo: str, pr_number: Any) -> str:
    """Rebuild a PR's ``ai-audit harness-change add`` with every value checked and quoted, or ``""`` to refuse it.

    The command is text anyone who can write a PR body or comment chose, so none of it is passed on as shell: any
    other command, unknown flag, stray word, bad value or shell metacharacter (:data:`_SHELL_META_RE`), quoted or
    not, leaves nothing to execute.
    """
    if not cmd or _SHELL_META_RE.search(cmd):
        return ""
    try:
        words = shlex.split(cmd)
    except ValueError:
        return ""
    if words[:3] != ["ai-audit", "harness-change", "add"]:
        return ""
    values: dict[str, str] = {}
    rest = iter(words[3:])
    for word in rest:
        flag, eq, value = word.partition("=")
        name = _ACTION_FLAGS.get(flag)
        if name is None or name in values:
            return ""
        value = (value if eq else next(rest, "")).strip()
        if not value or value.startswith("-") or not value.isprintable():
            return ""
        if name in _ACTION_CHOICES and value not in _ACTION_CHOICES[name]:
            return ""
        values[name] = value
    if not {"component", "change", "metric"} <= values.keys() or not _METRIC_RE.fullmatch(values["metric"]):
        return ""
    values.setdefault("why", f"Record merged harness change from {repo}#{pr_number}")
    order = ("component", "metric", "change", "why", "expect", "better")
    return "ai-audit harness-change add " + " ".join(
        f"--{name} {shlex.quote(values[name])}" for name in order if name in values
    )


_REF_WORDS = frozenset({"pr", "prs", "pull", "issue", "issues"})


def _is_harness_pr_recorded(
    pr: PullRequestRecord,
    commands: Sequence[str],
    recorded_rows: Sequence[Mapping[str, Any]],
) -> bool:
    repo_lower = pr.repo.lower()
    qualified_this_re = re.compile(
        rf"(?i)(?:^|[^A-Za-z0-9_.-])(?:[A-Za-z0-9_.-]+/)?{re.escape(pr.repo)}#{pr.number}(?!\d)"
    )
    qualified_any_re = re.compile(rf"(?i)([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)#{pr.number}(?!\d)")
    bare_ref_re = re.compile(rf"(?<!\d)#{pr.number}(?!\d)")

    for row in recorded_rows:
        row_repo = str(row.get("repo") or "").strip().lower()
        if row_repo and row_repo != repo_lower:
            continue
        combined = f"{row.get('change') or ''}\n{row.get('rationale') or ''}"
        if qualified_this_re.search(combined):
            return True
        if bare_ref_re.search(combined):
            # "PR#12" names no repo: the word before "#" is what the number is
            named_repos = {m.split("/")[-1].lower() for m in qualified_any_re.findall(combined)
                           if m.lower() not in _REF_WORDS}
            if named_repos:
                if repo_lower in named_repos:
                    return True
            elif repo_lower == "ai-code-auditor" or row_repo == repo_lower:
                return True

    for cmd in commands:
        metric, change_arg = _parse_harness_cmd_args(cmd)
        if not metric or not change_arg:
            continue
        norm_arg = " ".join(change_arg.lower().split())
        if not norm_arg:
            continue
        for row in recorded_rows:
            row_repo = str(row.get("repo") or "").strip().lower()
            if row_repo and row_repo != repo_lower:
                continue
            if str(row.get("metric") or "").strip() != metric:
                continue
            norm_row = " ".join(str(row.get("change") or "").lower().split())
            if not norm_row:
                continue
            if norm_arg == norm_row:
                return True
    return False


def _harness_signs(pr: PullRequestRecord) -> tuple[list[str], list[str]]:
    """What makes merged *pr* one to record: the commands in its text, and the harness paths it touches (the paths in
    :data:`HARNESS_REPO` alone; other repos count only by an explicit command)."""
    commands = extract_harness_commands("\n\n".join([pr.body, *pr.comments]))
    return commands, _touches_harness_paths(pr.changed_files) if pr.repo == HARNESS_REPO else []


def _harness_rules() -> str:
    """Names what :func:`_harness_signs` looks for, so merged PRs kept under other rules are read again."""
    return sha256_hex("\n".join([_HARNESS_CMD_RE.pattern, _POST_MERGE_CMD_RE.pattern, HARNESS_REPO,
                                 *autonomy.POLICY_PATHS, *pr_labeller.HARNESS_PATHS]).encode())[:16]


# ── Stage 1: Deterministic live prescreen across 6 feeds ─────────────────────


def _owner_of(slug: str, default: str = "smk762") -> str:
    return slug.split("/", 1)[0] if "/" in slug else default


Unread = dict[str, UnreadFeed]


def _reading(feed: str, unread: Unread, read: Callable[[], Sequence[Any]]) -> list[Any]:
    """What *read* returns, or could read before it raised :class:`FeedUnread`, which goes in *unread* under *feed*."""
    try:
        return list(read())
    except FeedUnread as exc:
        unread[feed] = UnreadFeed(feed, str(exc), tuple(sorted(exc.reasons)), partial=not exc.nothing_read)
        return exc.records


def _collect_needs_human_prs(
    sources: ChancellorSources,
    *,
    repo: str | None,
    unread: Unread,
) -> tuple[list[RawFeedItem], int]:
    feed = "needs_human_prs"
    open_prs = _reading(feed, unread, lambda: sources.list_open_prs(repo))
    # Build reverse unblock-leverage graph across all open PRs
    blocked_map: dict[tuple[str, int], list[str]] = {}
    for pr in open_prs:
        owner = _owner_of(pr.slug)
        for target_slug, target_num in waiting_pr.waits_for(pr.body, owner=owner, repo=pr.repo):
            if (target_slug.lower(), target_num) == (pr.slug.lower(), pr.number):
                continue
            blocked_map.setdefault((target_slug.lower(), target_num), []).append(
                f"{pr.repo}#{pr.number}"
            )

    candidates = [
        pr
        for pr in open_prs
        if (not repo or pr.repo == repo) and pr_labels.NEEDS_HUMAN in {lb.lower() for lb in pr.labels}
    ]

    def _verify(pr: PullRequestRecord) -> tuple[PullRequestRecord | None, FeedUnread | None]:
        try:
            return sources.verify_pr(pr.slug, pr.number), None
        except FeedUnread as exc:
            return pr, exc  # still held as far as anyone could read: shown, not dropped as stale

    if len(candidates) <= 1:
        looked = [_verify(pr) for pr in candidates]
    else:
        with ThreadPoolExecutor(max_workers=min(MAX_CONCURRENT_FETCH, len(candidates))) as pool:
            looked = list(pool.map(_verify, candidates))
    if failed := [exc for _, exc in looked if exc is not None]:
        missed = {name for exc in failed for name in exc.reasons}
        if feed in unread:
            missed |= set(unread[feed].missed)
        unread[feed] = UnreadFeed(feed, unread[feed].reason if feed in unread else str(failed[0]),
                                  tuple(sorted(missed)), partial=True)
    verified = [live for live, _ in looked]

    items: list[RawFeedItem] = []
    stale_dropped = 0
    for live in verified:
        if live is None:
            stale_dropped += 1
            continue
        live_labels = {lb.lower() for lb in live.labels}
        if live.state.lower() != "open" or pr_labels.NEEDS_HUMAN not in live_labels:
            stale_dropped += 1
            continue

        blocks = tuple(sorted(set(blocked_map.get((live.slug.lower(), live.number), ()))))
        reasons = sorted(live_labels & set(pr_labels.HUMAN_REASONS))
        items.append(
            RawFeedItem(
                item_id=f"pr:{live.repo}#{live.number}",
                feed="needs_human_prs",
                repo=live.repo,
                title=live.title or f"PR #{live.number}",
                url=live.url,
                summary=(
                    f"Labels: {', '.join(sorted(live_labels))}; "
                    f"unblocks {len(blocks)} PR(s)"
                ),
                blocks_count=len(blocks),
                blocks_prs=blocks,
                fingerprint={
                    "blocks_count": len(blocks),
                    "head_sha": live.head_sha,
                    "labels": sorted(live_labels),
                    "state": live.state.lower(),
                },
                metadata={
                    "number": live.number,
                    "slug": live.slug,
                    "draft": live.draft,
                    "labels": sorted(live_labels),
                    "human_reasons": reasons,
                    "head_sha": live.head_sha,
                    "body_excerpt": live.body[:1500],
                },
            )
        )
    return items, stale_dropped


def _collect_unapplied_harness_commands(
    sources: ChancellorSources,
    *,
    repo: str | None,
    unread: Unread,
    since_days: int = 30,
) -> list[RawFeedItem]:
    recorded = sources.read_harness_changes()
    merged_prs = _reading("unapplied_harness_commands", unread,
                          lambda: sources.list_merged_prs(repo, since_days=since_days))
    items: list[RawFeedItem] = []

    for pr in merged_prs:
        if repo and pr.repo != repo:
            continue
        commands, touched = _harness_signs(pr)
        if not commands and not touched:
            continue
        if _is_harness_pr_recorded(pr, commands, recorded):
            continue

        primary_cmd = (
            commands[0]
            if commands
            else (
                f"ai-audit harness-change add --component other "
                f"--change {shlex.quote(f'PR #{pr.number}: {pr.title}')} "
                f"--why {shlex.quote(f'Record merged harness change from {pr.repo}#{pr.number}')} "
                f"--metric manual:review --better up"
            )
        )
        items.append(
            RawFeedItem(
                item_id=f"harness:{pr.repo}#{pr.number}",
                feed="unapplied_harness_commands",
                repo=pr.repo,
                title=f"Unapplied harness command from merged PR #{pr.number}: {pr.title}",
                url=pr.url,
                summary=f"Post-merge command to review: {primary_cmd}",
                fingerprint={
                    "pr_number": pr.number,
                    "commands_count": len(commands),
                    "head_sha": pr.head_sha,
                    "primary_command": primary_cmd,
                },
                metadata={
                    "pr_number": pr.number,
                    "slug": pr.slug,
                    "merged_at": pr.merged_at,
                    "commands": commands or [primary_cmd],
                    "command_extracted": bool(commands),
                    "primary_command": primary_cmd,
                    "touched_harness_paths": touched,
                    "body_excerpt": pr.body[:1000],
                },
            )
        )
    return items


def _age_days(iso_ts: str, now: datetime) -> int | None:
    dt = _parse_iso_utc(iso_ts)
    if dt is None:
        return None
    return max(0, int((now - dt).total_seconds() // 86400))


def _matching_open_packs(
    repo: str,
    cited_paths: Sequence[str],
    open_packs: Sequence[Mapping[str, Any]],
) -> list[dict[str, str]]:
    if not cited_paths:
        return []
    cited_norm = {n for p in cited_paths if (n := p.strip().removeprefix("./").lower())}
    hits: list[dict[str, str]] = []
    for pack in open_packs:
        if str(pack.get("repo") or "") != repo:
            continue
        pack_paths: list[str] = []
        for key in ("path", "file", "file_path"):
            if pack.get(key):
                pack_paths.append(str(pack[key]))
        for extra in pack.get("paths") or []:
            if extra:
                pack_paths.append(str(extra))
        norm_pack_paths = {n for p in pack_paths if (n := p.strip().removeprefix("./").lower())}
        if norm_pack_paths & cited_norm or any(
            pp.endswith("/" + cp) for cp in cited_norm for pp in norm_pack_paths  # a pack may hold an absolute path
        ):
            hits.append({
                "id": str(pack.get("id") or ""),
                "title": str(pack.get("title") or ""),
                "status": str(pack.get("status") or "open"),
            })
    return hits


def _collect_proposed_adrs(
    sources: ChancellorSources,
    *,
    repo: str | None,
    unread: Unread,
    now: datetime,
) -> list[RawFeedItem]:
    adrs = _reading("proposed_adrs", unread, lambda: sources.list_adr_files(repo))
    open_packs = sources.read_open_packs()
    items: list[RawFeedItem] = []

    for adr in adrs:
        if repo and adr.repo != repo:
            continue
        if _should_skip_adr_path(adr.path):
            continue
        if parse_adr_status(adr.content) != "proposed":
            continue

        title = extract_adr_title(adr.content, adr.slug)
        cited = extract_cited_paths(adr.content)
        age = _age_days(adr.landed_at, now)
        related_packs = _matching_open_packs(adr.repo, cited, open_packs)
        drift_count = len(adr.drift_commits)
        revert_count = len(adr.reverts)
        rethink = bool(
            drift_count > 0
            or revert_count > 0
            or related_packs
            or (age is not None and age >= ADR_STALE_DAYS)
        )
        drift_parts: list[str] = []
        if age is not None:
            drift_parts.append(f"{age}d on dev")
        if drift_count:
            drift_parts.append(f"{drift_count} post-merge drift commit(s)")
        if revert_count:
            drift_parts.append(f"{revert_count} revert(s)")
        if related_packs:
            drift_parts.append(f"{len(related_packs)} open pack(s) on cited paths")

        items.append(
            RawFeedItem(
                item_id=f"adr:{adr.repo}:{adr.slug}",
                feed="proposed_adrs",
                repo=adr.repo,
                title=title,
                url=adr.url,
                summary="; ".join(drift_parts) if drift_parts else "Proposed ADR awaiting decision",
                rethink_suggested=rethink,
                fingerprint={
                    "drift_commits": drift_count,
                    "reverts": revert_count,
                    "open_packs": len(related_packs),
                    "rethink_suggested": rethink,
                    "head_sha": adr.landed_sha,
                },
                metadata={
                    "path": adr.path,
                    "slug": adr.slug,
                    "status": "proposed",
                    "age_days": age,
                    "cited_paths": cited,
                    "drift_commits": list(adr.drift_commits),
                    "reverts": list(adr.reverts),
                    "related_open_packs": related_packs,
                    "content_excerpt": adr.content[:1500],
                },
            )
        )
    return items


def _collect_pending_approvals(
    sources: ChancellorSources,
    *,
    repo: str | None,
    unread: Unread,
) -> list[RawFeedItem]:
    items: list[RawFeedItem] = []
    for row in _reading("pending_approvals", unread, sources.read_pending_approvals):
        row_repo = str(row.get("repo") or "ecosystem")
        if repo and row_repo != repo:
            continue
        kind = str(row.get("kind") or "approval").strip().lower()
        aid = str(row.get("id") or "").strip()
        if not aid:
            continue
        raw_count = row.get("count")
        if raw_count is None:
            count = 1
        else:
            try:
                count = int(raw_count)
            except OverflowError:  # an infinite count: the approval is still pending, so its row stays
                logger.warning("chancellor: invalid pending approval count in row: %r", row)
                count = 1
            except (TypeError, ValueError):
                logger.warning("chancellor: invalid pending approval count in row: %r", row)
                continue
        items.append(
            RawFeedItem(
                item_id=f"approval:{kind}:{aid}",
                feed="pending_approvals",
                repo=row_repo,
                title=str(row.get("title") or f"Pending {kind} approval {aid}"),
                url=str(row.get("url") or ""),
                summary=str(row.get("details") or f"Pending human {kind} approval"),
                fingerprint={
                    "kind": kind,
                    "status": "pending",
                    "count": count,
                },
                metadata=dict(row),
            )
        )
    return items


def _collect_eval_proposals(
    sources: ChancellorSources,
    *,
    repo: str | None,
    unread: Unread,
) -> list[RawFeedItem]:
    items: list[RawFeedItem] = []
    for row in _reading("eval_proposals", unread, sources.read_eval_proposals):
        row_repo = str(row.get("repo") or "ecosystem")
        if repo and row_repo not in (repo, "ecosystem", ""):
            continue
        pid = str(row.get("id") or row.get("proposal_id") or "").strip()
        if not pid:
            continue
        items.append(
            RawFeedItem(
                item_id=f"eval:{pid}",
                feed="eval_proposals",
                repo=row_repo,
                title=str(row.get("title") or f"Eval routing proposal {pid}"),
                url=str(row.get("url") or ""),
                summary=str(row.get("summary") or row.get("rationale") or "Germline routing proposal awaiting sign-off"),
                fingerprint={
                    "status": str(row.get("status") or "pending"),
                    "score": row.get("score"),
                },
                metadata=dict(row),
            )
        )
    return items


_MAX_ASKED = 500  # characters of a refusal a card carries; the page has every report whole
_MAX_CLOSED = 200  # of it, the reason a person gave when they closed the pack


def _collect_pack_decisions(
    sources: ChancellorSources,
    *,
    repo: str | None,
    unread: Unread,
) -> list[RawFeedItem]:
    """The packs that wait for a person's decision. The title and summary are our own words: the finding's and the
    agents' are in ``about``, in an untrusted-data block."""
    from conductor.publish import public_base_url

    base = public_base_url()
    items: list[RawFeedItem] = []
    for row in _reading("pack_decisions", unread, sources.read_pack_decisions):
        if repo and row["repo"] != repo:
            continue
        severity, days = row["severity"] or "unrated", row["days"]
        again = row["kind"] == pack_decisions.RECONSIDER
        said = f"Closed because: {row['closed_note'][:_MAX_CLOSED]} | Asked: {row['asked']}" if again else row["asked"]
        about = " | ".join(" ".join(str(t).split()) for t in (row["path"], row["title"], said))[:_MAX_ASKED]
        items.append(
            RawFeedItem(
                item_id=f"pack:{row['id']}",
                feed="pack_decisions",
                repo=row["repo"],
                title=f"{'Look again at a closed' if again else 'Decide on a refused'} {severity} pack in {row['repo']}",
                url=work.decision_page(base, row["id"]),
                summary=(f"You closed it ({row['closed']}); {row['who']} asks you to reconsider; waiting {days} day(s)" if again
                         else f"Agents refused it ({', '.join(row['reported'])}); waiting {days} day(s) for an answer"),
                fingerprint={"reports": row["reports"], "last_report": row["last"]},
                metadata={"severity": severity, "age_days": days, "since": row["since"], "reported": row["reported"],
                          "version": row["version"], "kind": row["kind"],
                          "about": untrusted.block(about)},
            )
        )
    return items


def _list_few_packs(items: list[RawFeedItem]) -> tuple[list[RawFeedItem], int]:
    """*items*, ranked, with only the first :data:`PACKS_LISTED` refused packs, and how many more there were. A snoozed
    one takes no place."""
    few = {it.item_id for it in [it for it in items if it.feed == "pack_decisions" and not it.deferred][:PACKS_LISTED]}
    kept = [it for it in items if it.feed != "pack_decisions" or it.deferred or it.item_id in few]
    return kept, len(items) - len(kept)


# ── Prioritization & deferral application ────────────────────────────────────


def _score_item(item: RawFeedItem) -> float:
    """Deterministic leverage & urgency score matching Chancellor priority tiers."""
    resurfaced_bonus = 15.0 if item.resurfaced_from_deferral else 0.0
    if item.feed == "unapplied_harness_commands" and not item.metadata.get("command_extracted", True):
        # Only the paths it touched say so. Hundreds of merges a month do, and would hide every PR waiting on a person.
        return round(300.0 + resurfaced_bonus, 2)
    if item.feed == "unapplied_harness_commands":
        cmds = item.metadata.get("commands") or []
        return round(950.0 + min(len(cmds), 10) * 5.0 + resurfaced_bonus, 2)
    if item.feed == "needs_human_prs":
        if item.blocks_count > 0:
            return round(900.0 + item.blocks_count * 25.0 + resurfaced_bonus, 2)
        reasons = item.metadata.get("human_reasons") or []
        return round(700.0 + min(len(reasons), 5) * 5.0 + resurfaced_bonus, 2)
    if item.feed == "eval_proposals":
        return round(600.0 + resurfaced_bonus, 2)
    if item.feed == "proposed_adrs":
        age = int(item.metadata.get("age_days") or 0)
        if item.rethink_suggested:
            drift = len(item.metadata.get("drift_commits") or [])
            reverts = len(item.metadata.get("reverts") or [])
            packs = len(item.metadata.get("related_open_packs") or [])
            # Keep rethink ADRs below the 600-point eval_proposals tier.
            signal = min(drift * 10 + reverts * 25 + packs * 10, 50)
            return round(500.0 + signal + min(age, 60) * 0.25 + resurfaced_bonus, 2)
        return round(200.0 + min(age, 365) * 0.5 + resurfaced_bonus, 2)
    if item.feed == "pending_approvals":
        kind_bonus = 20.0 if item.metadata.get("kind") == "harm_candidate" else 0.0
        return round(400.0 + kind_bonus + resurfaced_bonus, 2)
    if item.feed == "pack_decisions":
        # CRITICAL and HIGH above every PR that blocks no other, MEDIUM among the top of those (700 to 725), LOW under
        # them; the longest wait first within each. PACKS_LISTED keeps them from crowding the PRs out.
        tier = {"CRITICAL": 840.0, "HIGH": 800.0, "MEDIUM": 715.0}.get(str(item.metadata.get("severity")), 610.0)
        return round(tier + min(int(item.metadata.get("age_days") or 0), 60) * 0.5 + resurfaced_bonus, 2)
    return round(100.0 + resurfaced_bonus, 2)


def _apply_deferrals(
    items: Sequence[RawFeedItem],
    *,
    output_dir: str | Path,
    include_deferred: bool,
    now: datetime,
) -> tuple[list[RawFeedItem], int]:
    deferrals = chancellor_deferrals.list_deferrals(output_dir)
    kept: list[RawFeedItem] = []
    deferred_count = 0

    for item in items:
        rec = deferrals.get(item.item_id)
        if rec is None:
            enriched = RawFeedItem(
                **{
                    **item.__dict__,
                    "deferral_status": {"deferred": False, "resurfaced": False},
                }
            )
            scored = RawFeedItem(**{**enriched.__dict__, "priority_score": _score_item(enriched)})
            kept.append(scored)
            continue

        still_deferred, wake_reason = chancellor_deferrals.evaluate_deferral(
            rec,
            current_fingerprint=item.fingerprint,
            now=now,
        )
        if still_deferred:
            deferred_count += 1
            if include_deferred:
                enriched = RawFeedItem(
                    **{
                        **item.__dict__,
                        "deferred": True,
                        "deferral_status": {
                            "deferred": True,
                            "duration": rec.duration,
                            "deferred_at": rec.deferred_at,
                            "until": rec.until,
                            "note": rec.note,
                        },
                    }
                )
                scored = RawFeedItem(**{**enriched.__dict__, "priority_score": _score_item(enriched)})
                kept.append(scored)
        else:
            resurfaced = {
                "deferred_at": rec.deferred_at,
                "duration": rec.duration,
                "note": rec.note,
                "wake_reason": wake_reason,
            }
            enriched = RawFeedItem(
                **{
                    **item.__dict__,
                    "deferred": False,
                    "deferral_status": {
                        "deferred": False,
                        "resurfaced": True,
                        "wake_reason": wake_reason,
                    },
                    "resurfaced_from_deferral": resurfaced,
                }
            )
            scored = RawFeedItem(**{**enriched.__dict__, "priority_score": _score_item(enriched)})
            kept.append(scored)

    kept.sort(key=lambda it: (it.deferred, -it.priority_score, it.item_id))
    return kept, deferred_count


# ── Prompt builders with untrusted fencing & dry-run pricing ─────────────────


def _safe_header_id(value: str) -> str:
    """Restrict unfenced prompt header identifiers to safe single-line characters."""
    cleaned = _SAFE_HEADER_RE.sub("_", str(value or "")).strip("_")
    return cleaned[:160] or "unknown"


def _fence_item_prose(item: RawFeedItem) -> str:
    """Wrap all repo/PR/ADR/comment untrusted fields in ``untrusted.block``."""
    payload: dict[str, Any] = {
        "item_id": item.item_id,
        "title": item.title,
        "summary": item.summary,
    }
    if item.resurfaced_from_deferral and item.resurfaced_from_deferral.get("note"):
        payload["resurfaced_note"] = str(item.resurfaced_from_deferral["note"])
    for key in ("slug", "body_excerpt", "content_excerpt", "details", "primary_command", "drift_commits", "reverts"):
        if item.metadata.get(key):
            payload[key] = item.metadata[key]
    if item.metadata.get("about") and item.feed == "pack_decisions":
        payload["about"] = untrusted.unwrap(item.metadata["about"])  # the whole payload goes in one block below
    return untrusted.block(json.dumps(payload, indent=2, sort_keys=True, default=str))


def build_prescreen_prompt(items: Sequence[RawFeedItem]) -> str:
    """Build Stage 1 cheap-model prescreen prompt with all untrusted text fenced."""
    lines = [
        "You are Chancellor Stage 1 prescreen. Filter only clearly non-actionable noise.",
        "Never drop unapplied harness commands or PRs that unblock other PRs.",
        untrusted.NOTE,
        'Respond with JSON: {"keep_ids": ["<item_id>", ...]}.',
        "",
    ]
    for item in items:
        lines.append(
            f"ITEM {_safe_header_id(item.item_id)} | feed={_safe_header_id(item.feed)} | "
            f"repo={_safe_header_id(item.repo)} | blocks={item.blocks_count} | "
            f"rethink={item.rethink_suggested}"
        )
        lines.append(_fence_item_prose(item))
        lines.append("")
    return "\n".join(lines).strip()


def build_counsel_prompt(items: Sequence[RawFeedItem]) -> str:
    """Build Stage 2 top-model counsel prompt with all untrusted text fenced."""
    lines = [
        "You are Chancellor Stage 2 executive counsel for a human engineering owner.",
        "For each item produce crisp why_needed, counsel, and 2-3 actionable options with tradeoffs.",
        "For proposed ADRs with post-merge drift or age, explicitly counsel whether to rethink, revise, or supersede.",
        untrusted.NOTE,
        'Respond with JSON: {"cards": {"<item_id>": {"why_needed": "...", "counsel": "...", "options": [...]}}}.',
        "",
    ]
    for item in items:
        lines.append(
            f"ITEM {_safe_header_id(item.item_id)} | feed={_safe_header_id(item.feed)} | "
            f"repo={_safe_header_id(item.repo)} | score={item.priority_score} | "
            f"blocks={item.blocks_count} | rethink_suggested={item.rethink_suggested}"
        )
        if item.resurfaced_from_deferral:
            wake = _safe_header_id(str(item.resurfaced_from_deferral.get("wake_reason") or ""))
            lines.append(f"RESURFACED: wake_reason={wake}")
        lines.append(_fence_item_prose(item))
        lines.append("")
    return "\n".join(lines).strip()


def estimate_tokens(text: str) -> int:
    """Approximate token count (~4 chars/token)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def estimate_digest_cost(
    items: Sequence[RawFeedItem],
    *,
    prescreen_model: str = DEFAULT_PRESCREEN_MODEL,
    counsel_model: str = DEFAULT_COUNSEL_MODEL,
    include_prescreen_llm: bool = True,
) -> CostEstimate:
    """Price Stage 1 prescreen + Stage 2 counsel from ``config/models.yaml`` (zero API calls)."""
    active = [it for it in items if not it.deferred]
    if not active:
        return CostEstimate(
            prescreen_model=prescreen_model,
            counsel_model=counsel_model,
            prescreen_input_tokens=0,
            prescreen_output_tokens=0,
            prescreen_usd=0.0,
            counsel_input_tokens=0,
            counsel_output_tokens=0,
            counsel_usd=0.0,
            total_usd=0.0,
            item_count=0,
        )

    # Confirm registry is loaded and compute USD via spend_ledger.cost_usd (backed by model_registry.REGISTRY).
    _ = model_registry.REGISTRY.prices
    if include_prescreen_llm:
        pre_in = estimate_tokens(build_prescreen_prompt(active))
        pre_out = len(active) * 80
        pre_usd = round(spend_ledger.cost_usd(prescreen_model, pre_in, pre_out), 6)
    else:
        pre_in, pre_out, pre_usd = 0, 0, 0.0

    counsel_in = estimate_tokens(build_counsel_prompt(active))
    counsel_out = len(active) * 350
    counsel_usd = round(spend_ledger.cost_usd(counsel_model, counsel_in, counsel_out), 6)

    return CostEstimate(
        prescreen_model=prescreen_model,
        counsel_model=counsel_model,
        prescreen_input_tokens=pre_in,
        prescreen_output_tokens=pre_out,
        prescreen_usd=pre_usd,
        counsel_input_tokens=counsel_in,
        counsel_output_tokens=counsel_out,
        counsel_usd=counsel_usd,
        total_usd=round(pre_usd + counsel_usd, 6),
        item_count=len(active),
    )


# ── Stage 2: Deterministic card builder + optional top-model counsel ─────────


def _decide_later_option(item_id: str) -> DecisionOption:
    return DecisionOption(
        id="decide_later",
        label="Decide later (snooze 7d or until material change)",
        tradeoffs=(
            "Hides this item for 7d (or 3d/14d/until-change); auto-wakes early on new commits, "
            "reverts, post-merge drift, or increased unblock leverage."
        ),
        recommended=False,
        action=shlex.join(["ai-audit", "chancellor", "defer", item_id, "--for", "7d"]),
    )


def _default_card(item: RawFeedItem) -> DecisionCard:
    decide_later = _decide_later_option(item.item_id)
    options: tuple[DecisionOption, ...]

    if item.feed == "needs_human_prs":
        reasons = item.metadata.get("human_reasons") or []
        reason_text = ", ".join(reasons) if reasons else "needs-human"
        slug = str(item.metadata.get("slug") or item.repo)
        num = str(item.metadata.get("number") or "")
        if item.blocks_count > 0:
            why = (
                f"PR {item.repo}#{num} is held on `{reason_text}` and currently blocks "
                f"{item.blocks_count} open PR(s): {', '.join(item.blocks_prs)}."
            )
            counsel = (
                f"High leverage: resolving this hold unblocks {item.blocks_count} downstream PR(s). "
                "Inspect the sensitive diff and lift the hold or approve if the change is safe."
            )
        else:
            why = f"PR {item.repo}#{num} carries `needs-human` ({reason_text}) and cannot merge automatically."
            counsel = "Review the hold reason and either approve/lift the hold or leave targeted guidance."
        options = (
            DecisionOption(
                id="approve_and_unblock",
                label="Review & lift hold / approve PR",
                tradeoffs="Unblocks merge immediately once CI is green; requires human sign-off on sensitive changes.",
                recommended=True,
                action=shlex.join(["gh", "pr", "review", num, "-R", slug, "--approve"]),
            ),
            DecisionOption(
                id="request_changes",
                label="Request changes with guidance",
                tradeoffs="Keeps PR open for another agent or human pass; delays downstream PRs.",
                recommended=False,
                action=shlex.join(["gh", "pr", "review", num, "-R", slug, "--request-changes", "-b", "<guidance>"]),
            ),
            DecisionOption(
                id="close_pr",
                label="Close PR as superseded or unwanted",
                tradeoffs="Clears the queue immediately; any dependent PRs must be repointed.",
                recommended=False,
                action=shlex.join(["gh", "pr", "close", num, "-R", slug]),
            ),
            decide_later,
        )
    elif item.feed == "unapplied_harness_commands":
        pr_num = item.metadata.get("pr_number")
        action = _safe_harness_action(
            str(item.metadata.get("primary_command") or ""),
            repo=item.repo,
            pr_number=pr_num,
        )
        why = (
            f"Merged PR {item.repo}#{pr_num} changed harness/policy or specified a post-merge command "
            "that has not been recorded in harness_changes.jsonl."
        )
        if action:
            counsel = (
                "Check the command's values against the PR, then run it now so the nightly observation window and "
                "baseline start cleanly before later changes confound the metric."
            )
            primary_option = DecisionOption(
                id="run_command",
                label="Record the harness change now",
                tradeoffs="Records baseline immediately while metrics are fresh; takes seconds.",
                recommended=True,
                action=action,
            )
        else:
            counsel = (
                "The PR's command is not a plain `ai-audit harness-change add`, so it is not offered to run. "
                "Read it in the PR (`primary_command`) and decide by hand."
            )
            primary_option = DecisionOption(
                id="review_command",
                label="Review the PR's command by hand",
                tradeoffs="Takes a read of the PR; its text is unverified, so there is nothing to run from here.",
                recommended=True,
            )
        options = (
            primary_option,
            DecisionOption(
                id="skip_non_behavioral",
                label="Skip if refactor-only (no behavioral harness change)",
                tradeoffs="Avoids cluttering harness_changes.jsonl, but leaves no baseline if behavior shifted.",
                recommended=False,
                action=shlex.join(
                    ["ai-audit", "chancellor", "defer", item.item_id, "--for", "until-change", "--note", "refactor only"]
                ),
            ),
            decide_later,
        )
    elif item.feed == "proposed_adrs":
        age = item.metadata.get("age_days")
        drift = len(item.metadata.get("drift_commits") or [])
        reverts = len(item.metadata.get("reverts") or [])
        packs = len(item.metadata.get("related_open_packs") or [])
        adr_path = str(item.metadata.get("path") or "")
        if item.rethink_suggested:
            why = (
                f"Proposed ADR `{adr_path}` has post-merge drift signals "
                f"(age={age if age is not None else '?'}d, drift_commits={drift}, "
                f"reverts={reverts}, open_packs={packs})."
            )
            counsel = (
                "Rethink or supersede recommended: post-merge activity on dev touched files cited by "
                "this proposed ADR (or it has aged unaccepted). Re-check its assumptions against "
                "current code before accepting, or write a superseding ADR."
            )
            options = (
                DecisionOption(
                    id="rethink_supersede",
                    label="Rethink, revise, or supersede ADR",
                    tradeoffs="Aligns architecture decision with post-merge reality before locking it in.",
                    recommended=True,
                    action=f"Revise or supersede {item.repo}:{adr_path} based on post-merge drift",
                ),
                DecisionOption(
                    id="accept_adr",
                    label="Accept ADR as written",
                    tradeoffs="Closes decision debt quickly, but may ratify stale assumptions.",
                    recommended=False,
                    action=f"Update status in {item.repo}:{adr_path} to accepted",
                ),
                DecisionOption(
                    id="reject_adr",
                    label="Reject / deprecate ADR",
                    tradeoffs="Cleanly removes obsolete proposal from dev.",
                    recommended=False,
                    action=f"Update status in {item.repo}:{adr_path} to rejected",
                ),
                decide_later,
            )
        else:
            why = (
                f"Proposed ADR `{adr_path}` is awaiting acceptance on dev "
                f"(age={age if age is not None else '?'}d, no post-merge drift detected)."
            )
            counsel = (
                "No post-merge drift detected on cited paths. Review the proposal and either accept "
                "it to lock in the convention or request targeted revisions."
            )
            options = (
                DecisionOption(
                    id="accept_adr",
                    label="Accept ADR",
                    tradeoffs="Establishes clear precedent for agents and reviewers.",
                    recommended=True,
                    action=f"Update status in {item.repo}:{adr_path} to accepted",
                ),
                DecisionOption(
                    id="revise_adr",
                    label="Request revisions before accepting",
                    tradeoffs="Improves precision; keeps ADR in proposed state.",
                    recommended=False,
                    action=f"Open follow-up edits on {item.repo}:{adr_path}",
                ),
                DecisionOption(
                    id="reject_adr",
                    label="Reject ADR",
                    tradeoffs="Closes proposal without adopting it.",
                    recommended=False,
                    action=f"Update status in {item.repo}:{adr_path} to rejected",
                ),
                decide_later,
            )
    elif item.feed == "eval_proposals":
        why = f"Strict-Weismann germline routing proposal `{item.item_id}` awaits human approval."
        why += eval_bot.returned_note(item.metadata)
        counsel = (
            "Verify benchmark deltas and spend impact before promoting germline routing changes; "
            "agents never self-approve routing changes."
        )
        options = (
            DecisionOption(
                id="approve_proposal",
                label="Approve & promote routing proposal",
                tradeoffs="Applies measured routing gain; changes production model mix.",
                recommended=True,
                action=f"Open a PR applying the proposal's snippet to {item.metadata.get('target_file') or 'its config'}",
            ),
            DecisionOption(
                id="reject_proposal",
                label="Reject routing proposal",
                tradeoffs="Keeps current routing unchanged.",
                recommended=False,
                action=shlex.join(["ai-audit", "chancellor", "reject", item.item_id, "--why", "<reason>"]),
            ),
            decide_later,
        )
    elif item.feed == "pack_decisions":
        pack_id = item.item_id.removeprefix("pack:")
        again = item.metadata.get("kind") == pack_decisions.RECONSIDER
        why = (f"{item.summary}. It stays closed unless you reopen it." if again else
               f"Agents refused this {item.metadata.get('severity')} pack ({', '.join(item.metadata.get('reported') or [])}) "
               f"and nothing offers it again until you decide. It has waited {item.metadata.get('age_days')} day(s).")
        counsel = (
            "Open it on the decisions page, which shows your answer, each request and its evidence. Nobody has checked them."
            if again else
            "Open it on the decisions page, which shows the finding and every report. Check the reports against the code: "
            "nobody else has."
        )

        def answer(name: str, label: str, tradeoffs: str, note: str) -> DecisionOption:
            return DecisionOption(
                id=name, label=label, tradeoffs=tradeoffs,
                action=shlex.join(["ai-audit", "decide", "answer", pack_id, name,
                                   "--version", str(item.metadata.get("version") or ""), "--note", note]))

        options = (
            answer("reopen", "Reopen it", "Goes back to the agents with your note in its brief; costs a session and a review.",
                   "<what to do differently now>"),
            answer("keep_closed", "Keep it closed", "Ends the request; only evidence newer than this answer raises another.",
                   "<why it stays closed>"),
            decide_later,
        ) if again else (
            answer("fix", "Fix it, and say which way",
                   "Goes back to the agents with your note in its brief; costs a session and a review.", "<which way>"),
            answer("not_a_defect", "Close it: not a defect here",
                   "Closes as wontfix and counts against the rule that found it; a wrong call hides a real defect.",
                   "<why it is not a defect>"),
            answer("leave", "Close it: real, but leave it",
                   "Closes as wontfix; the defect stays, on record as your choice.", "<why not to fix it>"),
            decide_later,
        )
    else:
        kind = str(item.metadata.get("kind") or "approval")
        why = f"Pending human `{kind}` approval in {item.repo}: {item.summary}"
        counsel = "Approve to enqueue work/update trust state, or dismiss to clear the backlog."
        options = (
            DecisionOption(
                id="approve",
                label=f"Approve {kind}",
                tradeoffs="Unblocks downstream pack generation or trust rank promotion.",
                recommended=True,
                action=f"Approve {item.item_id}",
            ),
            DecisionOption(
                id="dismiss",
                label=f"Dismiss {kind}",
                tradeoffs="Clears the queue without creating follow-up work.",
                recommended=False,
                action=f"Dismiss {item.item_id}",
            ),
            decide_later,
        )

    return DecisionCard(
        item_id=item.item_id,
        feed=item.feed,
        repo=item.repo,
        title=item.title,
        url=item.url,
        priority_score=item.priority_score,
        blocks_count=item.blocks_count,
        blocks_prs=item.blocks_prs,
        why_needed=why,
        counsel=counsel,
        options=options,
        deferral_status=item.deferral_status,
        resurfaced_from_deferral=item.resurfaced_from_deferral,
        rethink_suggested=item.rethink_suggested,
        fingerprint=dict(item.fingerprint),
        deferred=item.deferred,
        metadata=dict(item.metadata),
    )


def _apply_prescreen_filter(
    items: list[RawFeedItem],
    *,
    prescreen_model: str,
    prescreen_complete: LlmComplete,
) -> list[RawFeedItem]:
    """Optional Stage 1 cheap-model filter; never drops high-leverage blockers or harness commands."""
    active = [it for it in items if not it.deferred]
    if not active:
        return items
    prompt = build_prescreen_prompt(active)
    try:
        raw = prescreen_complete(prescreen_model, prompt)
        parsed = json.loads(raw)
    except (ValueError, TypeError) as exc:
        logger.warning("chancellor prescreen returned unparseable output: %s", exc)
        return items
    except Exception:  # a provider that fails is a filter that can't run: keep every item
        logger.exception("chancellor prescreen failed; keeping every item")
        return items
    keep_ids = parsed.get("keep_ids") if isinstance(parsed, Mapping) else None
    if not isinstance(keep_ids, list):
        return items
    keep_set = {str(x) for x in keep_ids}
    protected = {
        it.item_id
        for it in active
        if it.feed in ("unapplied_harness_commands", "pack_decisions") or it.blocks_count > 0
    }
    return [it for it in items if it.deferred or it.item_id in keep_set or it.item_id in protected]


def _merge_llm_counsel(
    cards: list[DecisionCard],
    raw_response: str,
) -> list[DecisionCard]:
    try:
        parsed = json.loads(raw_response)
    except (ValueError, TypeError) as exc:
        logger.warning("chancellor counsel returned unparseable JSON; using deterministic cards: %s", exc)
        return cards
    card_map = parsed.get("cards") if isinstance(parsed, Mapping) else None
    if not isinstance(card_map, Mapping):
        return cards

    merged: list[DecisionCard] = []
    for card in cards:
        override = card_map.get(card.item_id)
        if not isinstance(override, Mapping):
            merged.append(card)
            continue
        why = str(override.get("why_needed") or "")
        # The model isn't told of an earlier rejection, so its text can't be what says why a proposal is back.
        why = why + eval_bot.returned_note(card.metadata) if why else card.why_needed
        counsel = str(override.get("counsel") or card.counsel)
        raw_opts = override.get("options")
        unused = {o.id: o for o in card.options}
        opts: list[DecisionOption] = []
        if isinstance(raw_opts, list):
            for ro in raw_opts:
                # An id the card doesn't have, or one the model already used, is no option.
                known = unused.pop(str(ro.get("id") or ""), None) if isinstance(ro, Mapping) else None
                if known is None:
                    continue
                opts.append(
                    DecisionOption(
                        id=known.id,
                        # The model read untrusted text: what an option is called and what it runs are the card's own.
                        label=known.label,
                        tradeoffs=str(ro.get("tradeoffs") or ""),
                        recommended=ro.get("recommended") is True,  # bool("false") is True: only a real true counts
                        action=known.action,
                    )
                )
        if opts and (own := next((o for o in card.options if o.id == "reject_proposal"), None)):
            # The command that records a rejection, never the model's wording of it.
            opts = [o for o in opts if o.id != own.id] + [own]
        if not opts or card.feed == "unapplied_harness_commands":
            # The model read the PR's text, so its options could carry the raw command back in as an action.
            opts = list(card.options)
        elif not any(o.id == "decide_later" for o in opts):
            opts.append(_decide_later_option(card.item_id))

        merged.append(
            DecisionCard(
                item_id=card.item_id,
                feed=card.feed,
                repo=card.repo,
                title=card.title,
                url=card.url,
                priority_score=card.priority_score,
                blocks_count=card.blocks_count,
                blocks_prs=card.blocks_prs,
                why_needed=why,
                counsel=counsel,
                options=tuple(opts),
                deferral_status=card.deferral_status,
                resurfaced_from_deferral=card.resurfaced_from_deferral,
                rethink_suggested=card.rethink_suggested,
                fingerprint=card.fingerprint,
                deferred=card.deferred,
                metadata=card.metadata,
            )
        )
    return merged


# ── Public entrypoint ────────────────────────────────────────────────────────


def build_digest(
    output_dir: str | Path,
    *,
    sources: ChancellorSources | None = None,
    repo: str | None = None,
    feed: str | None = None,
    limit: int | None = None,
    include_deferred: bool = False,
    include_prompts: bool = False,
    dry_run: bool = False,
    counsel_model: str = DEFAULT_COUNSEL_MODEL,
    prescreen_model: str = DEFAULT_PRESCREEN_MODEL,
    prescreen_complete: LlmComplete | None = None,
    llm_complete: LlmComplete | None = None,
    since_days: int = 30,
    now: datetime | None = None,
    patient: bool = False,
) -> ChancellorDigest:
    """Run Stage 1 prescreen + Stage 2 top-model counsel across all 6 feeds.

    When ``dry_run=True``, computes exact token estimates and USD price from
    :mod:`auditor.model_registry` (``config/models.yaml``) without calling any LLM callback.
    With *limit*, slices ranked items before Stage 2 counsel prompting and pricing while
    preserving full ``feed_counts`` and ``total_active_count``. Raw prompt text is omitted
    unless ``include_prompts=True``. With *feed*, only that feed is read. *patient*: nobody waits on this call, so
    GitHub is read to the end instead of up to a page load's budget (:mod:`auditor.chancellor_forge`).
    """
    if limit is not None and limit < 1:
        raise ValueError(f"limit must be >= 1, got {limit}")
    at = now.astimezone(UTC) if (now and now.tzinfo) else (now.replace(tzinfo=UTC) if now else datetime.now(UTC))
    src = sources if sources is not None else DefaultChancellorSources(output_dir, patient=patient)

    unread: Unread = {}
    stale_dropped = 0
    all_raw: list[RawFeedItem] = []
    if feed in (None, "", "needs_human_prs"):
        pr_items, stale_dropped = _collect_needs_human_prs(src, repo=repo, unread=unread)
        all_raw += pr_items
    if feed in (None, "", "unapplied_harness_commands"):
        all_raw += _collect_unapplied_harness_commands(src, repo=repo, unread=unread, since_days=since_days)
    if feed in (None, "", "proposed_adrs"):
        all_raw += _collect_proposed_adrs(src, repo=repo, unread=unread, now=at)
    if feed in (None, "", "pending_approvals"):
        all_raw += _collect_pending_approvals(src, repo=repo, unread=unread)
    if feed in (None, "", "eval_proposals"):
        all_raw += _collect_eval_proposals(src, repo=repo, unread=unread)
    if feed in (None, "", "pack_decisions"):
        all_raw += _collect_pack_decisions(src, repo=repo, unread=unread)
    filtered, deferred_count = _apply_deferrals(
        all_raw,
        output_dir=output_dir,
        include_deferred=include_deferred,
        now=at,
    )
    not_listed = 0
    if feed != "pack_decisions" or llm_complete is not None:  # asked for alone and for free: every card, as a snooze needs
        filtered, not_listed = _list_few_packs(filtered)

    if not dry_run and prescreen_complete is not None:
        filtered = _apply_prescreen_filter(
            filtered,
            prescreen_model=prescreen_model,
            prescreen_complete=prescreen_complete,
        )

    counts = {name: 0 for name in FEEDS}
    counts["pack_decisions"] = total_active_count = not_listed
    for item in filtered:
        if not item.deferred:
            total_active_count += 1
            counts[item.feed] = counts.get(item.feed, 0) + 1
    feed_counts = {name: None if name in unread and not n else n for name, n in counts.items()}

    selected = filtered[:limit] if limit is not None else filtered
    cost_estimate = estimate_digest_cost(
        selected,
        prescreen_model=prescreen_model,
        counsel_model=counsel_model,
        include_prescreen_llm=(prescreen_complete is not None or dry_run),
    )

    active_items = [it for it in selected if not it.deferred]
    counsel_prompt = (
        build_counsel_prompt(active_items)
        if active_items and (include_prompts or (not dry_run and llm_complete is not None))
        else ""
    )

    cards = [_default_card(it) for it in selected]
    if not dry_run and llm_complete is not None and active_items:
        try:
            raw_counsel = llm_complete(counsel_model, counsel_prompt)
        except Exception:  # a provider that fails leaves the deterministic cards, as a bad answer does
            logger.exception("chancellor counsel failed; using the deterministic cards")
        else:
            cards = _merge_llm_counsel(cards, raw_counsel)

    return ChancellorDigest(
        generated_at=at.isoformat() if now is not None else utc_now_iso(),
        dry_run=dry_run,
        prescreen_model=prescreen_model,
        counsel_model=counsel_model,
        cards=tuple(cards),
        total_active_count=total_active_count,
        returned_count=len(cards),
        deferred_count=deferred_count,
        stale_dropped_count=stale_dropped,
        feed_counts=feed_counts,
        cost_estimate=cost_estimate,
        counsel_prompt_preview=counsel_prompt if include_prompts else "",
        unread_feeds=tuple(unread[name] for name in FEEDS if name in unread),
        not_listed={"pack_decisions": not_listed} if not_listed else {},
    )
