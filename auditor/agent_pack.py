"""Agent coding packs — compressed, discoverable work items from scans.

Packs live under ``reports/agent_packs/`` with an ``INDEX.json`` for lookup.
Agents discover them via ``GET /audit/packs`` (list/search) and
``GET /audit/packs/{id}`` without needing a pasted brief.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import threading
from collections import defaultdict
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TypeGuard, get_args
from urllib.parse import quote

import yaml
from argus_cortex.fs import PathRefused, safe_join

from auditor import action_log, person_close, rule_fixes, secret_screen, untrusted, workaround, yamlio
from auditor.callers import brief_lines as callers_brief_lines, compact_line as callers_compact_line, pack_callers
from auditor.contracts import Finding, RuleViolation, utc_now_iso
from auditor.fsutil import atomic_write_text
from auditor.finding_match import came_back_score, reworded_score
from auditor.repo_paths import rel_path
from auditor.validator import suggest_test_commands

logger = logging.getLogger(__name__)

PACK_VERSION = 1
_SNIPPET_RADIUS = 12
_SEVERITY_SCORE = {"CRITICAL": 1.0, "HIGH": 0.85, "MEDIUM": 0.55, "LOW": 0.3, "INFO": 0.1}

PackStatus = Literal["open", "claimed", "in_progress", "unverified", "resolved", "wontfix", "obsolete"]
PACK_STATUSES: tuple[PackStatus, ...] = get_args(PackStatus)
DEFAULT_PACK_STATUS: PackStatus = "open"
# Statuses a consuming agent should still pick up (resolved/wontfix are closed).
# unverified: validate_patch passed without the evidence the pack needs (#58); still open work.
ACTIVE_PACK_STATUSES: tuple[PackStatus, ...] = ("open", "claimed", "in_progress", "unverified")
# What a bundle offers by default: the packs a claim can take. A held (claimed, in progress) pack offered there
# is a 409 waiting to happen: one agent walked 28 of them in a row (2026-12, the action log's refusals).
BUNDLE_STATUSES: tuple[PackStatus, ...] = ("open", "unverified")


def is_pack_status(v: object) -> TypeGuard[PackStatus]:
    """The one check that turns a status from a file, a request or a CLI argument into a :data:`PackStatus`."""
    return v in PACK_STATUSES


_STATUS_HISTORY_MAX = 20
# Dedupe: a re-found issue (same repo and file, reworded title, earlier emit) reuses the existing
# pack. Resolved packs are not merge targets: an issue that comes back after a fix gets a fresh
# open pack instead of hiding under "resolved". Kinds whose titles don't describe the issue
# (architecture titles are "repo: path:line") dedupe on exact id only.
# obsolete (closed by pack GC, #67) is a target so a re-found issue reopens its own pack instead of a twin.
_MERGE_INTO_STATUSES: tuple[PackStatus, ...] = ("in_progress", "claimed", "unverified", "wontfix", "open", "obsolete")  # keeper preference order
_NO_TITLE_MATCH_KINDS = frozenset({"architecture", "extraction", "world_model", "invariants", "class_guard",
    "module_cycle", "private_import", "readiness", "rule_fix", "cortex_dedupe", "verification"})

# Bundle sizing: token_budget is approximated as chars / CHARS_PER_TOKEN.
CHARS_PER_TOKEN = 4
DEFAULT_BUNDLE_TOKEN_BUDGET = 2500
WORLD_ECOSYSTEM_ID = "pack-world-ecosystem"
WORLD_MEMORY_ID = "pack-world-architecture-memory"
_TRUNCATION_MARK = "\n…[truncated]"

# Structural packs (#154). "Prefer minimal patches" is wrong for them: the smallest patch for a cycle
# is another lazy import, which hides it.
STRUCTURE_KINDS = frozenset({"module_cycle", "private_import"})
# Packs that aren't a copy of someone's code: guard and person tasks, context, structure, CI readiness.
ROOTLESS_KINDS = _NO_TITLE_MATCH_KINDS
# Asked on every finding pack's brief: a pack is one copy, and the example it copied makes the next one.
ROOT_EXAMPLE_ASK = ("Copied code? If the flagged code copies a pattern from elsewhere in the repo, fixed or not, say so "
                    "in this pack's feedback: category `root_example`, `copied_from` the `path:line` of the original, "
                    "so the root gets fixed, not only this copy.")
# A rule of one repo's own tests that a pack fails on before anyone has said it: the private-access guard
# (tests/test_private_access_guard.py) failed 213 cheaper models' first patches by 2026-12-30.
_REPO_TEST_ASKS = {
    "ai-code-auditor": ("Tests must not add access to private names (`_name` imported, read, called or patched): go "
                        "through a route, the CLI, a public function or a config env var. Patching a seam that runs "
                        "git, the network or a model is fine."),
}
_STRUCTURE_GUIDANCE = """## How to fix structure
Fix it from first principles, not with the smallest diff:
- Which layer should each module be at, and who may use whom? For a private name: why does the other module
  need it, and what narrow public function would serve it? Fix the whole cycle or type together.
- These move or hide the problem and won't resolve the pack: an import inside a function, a re-export through
  `__init__.py`, a relay module, renaming or moving a member, `import_module`, `getattr`.
- Keep behaviour the same.
- Put a before/after diagram of the modules in the PR.

Merge only as the house rules say: through the server's merge route."""

PACK_DISCOVERY: dict[str, str] = {
    "list": "/audit/packs",
    "bundle": "/audit/packs/bundle?repo={repo}",
    "world_model": "/audit/packs?kind=world_model",
    "specialist": "/audit/packs?layer=specialist",
    "get": "/audit/packs/{id}",
    "brief": "/audit/packs/{id}/brief",
    "status": "/audit/packs/{id}/status",
    "index_file": "agent_packs/INDEX.json",
}


@dataclass
class AgentCodingPack:
    """Compressed context pack for an external coding agent."""

    work_item_id: str
    kind: str
    priority: dict[str, Any]
    repo: dict[str, Any]
    location: dict[str, Any]
    narrative: dict[str, Any]
    impact: dict[str, Any] = field(default_factory=dict)
    governance: dict[str, Any] = field(default_factory=dict)
    verification: dict[str, Any] = field(default_factory=dict)
    repair: dict[str, Any] = field(default_factory=dict)
    provenance: dict[str, Any] = field(default_factory=dict)
    pack_version: int = PACK_VERSION
    status: PackStatus = DEFAULT_PACK_STATUS
    status_note: str = ""
    status_updated_at: str = ""
    status_history: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["pack_version"] = self.pack_version
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, fallback_id: str = "") -> "AgentCodingPack":
        """Rebuild a pack from its YAML/JSON dict (tolerates legacy packs without status)."""
        raw = str(data.get("status") or DEFAULT_PACK_STATUS)
        status: PackStatus = raw if is_pack_status(raw) else DEFAULT_PACK_STATUS
        history = data.get("status_history")
        return cls(
            work_item_id=str(data.get("work_item_id") or fallback_id),
            kind=str(data.get("kind") or "finding"),
            priority=dict(data.get("priority") or {}),
            repo=dict(data.get("repo") or {}),
            location=dict(data.get("location") or {}),
            narrative=dict(data.get("narrative") or {}),
            impact=dict(data.get("impact") or {}),
            governance=dict(data.get("governance") or {}),
            verification=dict(data.get("verification") or {}),
            repair=dict(data.get("repair") or {}),
            provenance=dict(data.get("provenance") or {}),
            pack_version=int(data.get("pack_version") or PACK_VERSION),
            status=status,
            status_note=str(data.get("status_note") or ""),
            status_updated_at=str(data.get("status_updated_at") or ""),
            status_history=(
                [h for h in history if isinstance(h, dict)] if isinstance(history, list) else []
            ),
        )

    def apply_status(self, status: str, note: str = "", *, person: str = "") -> None:
        """Set lifecycle status in place and append a bounded history entry. *person* is who does it, when a person
        does: only they move a pack a person closed (:class:`PersonClosed`), and a close they make is recorded as theirs."""
        if not is_pack_status(status):
            raise ValueError(f"invalid pack status {status!r}; expected one of {PACK_STATUSES}")
        if not person and (close := self.person_closed()):
            raise PersonClosed(self.work_item_id, self.status, close, self.status_note)
        now = utc_now_iso()
        reopens = person and person != FOUND_BACK and self.status in person_close.CLOSED and status not in person_close.CLOSED
        self.governance.pop(person_close.KEY, None)
        if person and status in person_close.CLOSED:
            self.governance[person_close.KEY] = person_close.new(person, now)
        self.status = status
        self.status_note = note
        self.status_updated_at = now
        entry = {"status": status, "note": note, "at": now}
        if rid := action_log.request_id():  # the API write that made this change (#269)
            entry["request"] = rid
        if who := action_log.agent():  # the agent its token names (#270), never a self-reported one
            entry["agent"] = who
        if reopens:
            entry[person_close.REOPENED_BY] = person
        self.status_history = [*self.status_history, entry][-_STATUS_HISTORY_MAX:]

    def person_closed(self) -> dict[str, Any] | None:
        """The person's close that stands on this pack (:mod:`auditor.person_close`), or None."""
        return person_close.of(self.status, self.governance)

    def layer(self) -> str:
        """world_model = compressed topology/memory; specialist = actionable coding work."""
        return "world_model" if self.kind == "world_model" else "specialist"

    def to_index_entry(self, *, path: str, url: str = "") -> dict[str, Any]:
        return {
            "id": self.work_item_id,
            "kind": self.kind,
            "layer": self.layer(),
            "severity": (self.priority or {}).get("severity", "MEDIUM"),
            "score": (self.priority or {}).get("score", 0.0),
            "status": self.status or DEFAULT_PACK_STATUS,
            "repo": (self.repo or {}).get("name", ""),
            "impacted_repos": list((self.impact or {}).get("impacted_repos") or []),
            "title": (self.narrative or {}).get("title", ""),
            "file_path": (self.location or {}).get("file_path", ""),
            "line": int((self.location or {}).get("line") or 0),
            "duplicate_of": (self.governance or {}).get("duplicate_of") or "",
            "recurrence_of": (self.governance or {}).get("recurrence_of") or "",
            "finding_class": ((self.governance or {}).get("finding_class") or {}).get("id") or "",
            "class_parent": (self.governance or {}).get("class_parent") or "",
            "class_exception": bool((self.governance or {}).get("class_exception")),
            "run_id": (self.provenance or {}).get("run_id", ""),
            "path": path,
            "url": url,
            "detected_at": (self.provenance or {}).get("detected_at", ""),
            "status_updated_at": self.status_updated_at or "",
            # which note closed a wontfix pack, to tell a bulk close (#645) without reading every pack
            **({"note_key": _wontfix_key(self.status_note) if (self.status_note or "").strip() else ""}
               if self.status == "wontfix" else {}),
            **person_close.index_entry(self.status, self.governance),
            "draft_pr_url": (self.repair or {}).get("draft_pr_url") or "",
            # a diff audit's finding: on a line the diff added, or older code beside it (#617)
            **({"diff_origin": o} if (o := (self.provenance or {}).get("diff_origin")) else {}),
            # an extraction's directories ("repo/dir"), one per copy: the areas it consolidates (#60)
            **({"areas": sorted({f"{c.get('repo')}/{os.path.dirname(str(c.get('path') or ''))}"
                                 for c in ((self.governance or {}).get("extraction") or {}).get("copies") or []
                                 if isinstance(c, dict) and c.get("state") != "gone"})}
               if self.kind == "extraction" else {}),
        }

    def shown_path(self) -> str:
        """The cited file as a brief shows it: relative to the checkout it was found in."""
        path = str((self.location or {}).get("file_path") or "")
        root = str((self.repo or {}).get("path") or "").rstrip("/")
        if root and path.startswith(f"{root}/"):
            return path[len(root) + 1:]
        name = str((self.repo or {}).get("name") or "")
        return rel_path(name, path) if name and path.startswith("/") and f"/{name}/" in path else path

    def requires_python(self) -> str:
        """``requires-python`` of the Python project holding the cited file, read from the repo's mirror, or "".
        A finding about behaviour only a Python the project excludes has (``ast.parse`` raising ``ValueError`` on
        NUL bytes before 3.12) is no bug there, and its fix proves nothing (#700). The value is the repo's text."""
        from auditor.validator import project_root, requires_python

        rel, root = self.shown_path(), str((self.repo or {}).get("path") or "")
        if not rel.endswith(".py") or not root or rel.startswith("/") or ".." in Path(rel).parts:
            return ""
        try:
            tree = Path(root)
            return _one_line(requires_python(project_root(tree, rel)))[:80] if tree.is_dir() else ""
        except (OSError, ValueError, RuntimeError):
            return ""

    def _brief_text(self) -> tuple[str, list[str], list[str]]:
        """Recommendation, acceptance criteria and commands as a brief shows them."""
        stored = str((self.narrative or {}).get("recommendation") or "")
        prov = self.provenance or {}
        shown = rule_fixes.recommendation(stored, str(prov.get("source") or ""), str(prov.get("finding_id") or ""))
        full, rel = str((self.location or {}).get("file_path") or ""), self.shown_path()

        def local(text: str) -> str:
            return text.replace(full, rel) if full.startswith("/") else text

        criteria = [shown if c == stored else local(str(c)) for c in (self.narrative or {}).get("acceptance_criteria") or []]
        cmds = [local(str(c)) for c in (self.verification or {}).get("suggested_test_commands") or []]
        if not re.search(r"(^|/)(test_[^/]*|[^/]*_test)\.py$", rel):  # pytest on a source file collects nothing
            bare = f"pytest {shlex.quote(rel)}"
            cmds = [c for c in cmds if c != bare and not c.startswith(f"{bare} ")]
        return shown, criteria, cmds

    def recommendation(self) -> str:
        """The recommendation as its brief shows it: the scanned repo's text, or "" when there is none."""
        return self._brief_text()[0]

    def _where(self) -> str:
        loc = self.location or {}
        return (f"`{_one_line(self.shown_path())}`:{loc.get('line', 0)}"
                + (f" (`{_one_line(loc.get('symbol'))}`)" if loc.get("symbol") else ""))

    def to_brief_md(self, *, note: bool = True, link_base: str = "") -> str:
        """The full brief. Everything that comes from the scanned repo (title, path, the finding's text, evidence,
        code, commands built from paths, earlier attempts' failures) is inside an :func:`untrusted.block` (#272);
        the headings, ids and what closes the pack are ours."""
        recommendation, criteria, cmds = self._brief_text()
        sev = (self.priority or {}).get("severity", "MEDIUM")
        title = _one_line((self.narrative or {}).get("title", self.work_item_id))
        repo = (self.repo or {}).get("name", "")
        loc = self.location or {}
        objective = (self.narrative or {}).get("description") or (self.narrative or {}).get("recommendation") or title
        lines = [
            f"# Agent Work Pack `{self.work_item_id}`",
            "",
            f"- **kind:** {self.kind}",
            f"- **severity:** {sev}",
            f"- **status:** {self.status or DEFAULT_PACK_STATUS}",
            f"- **repo:** {repo}",
            *([f"- **class:** `{fc_}` (guard task: `{(self.governance or {}).get('class_parent')}`)"]
              if (fc_ := ((self.governance or {}).get("finding_class") or {}).get("id"))
              and (self.governance or {}).get("class_parent") else []),
            *([f"- **closed by a person:** only a person reopens it, so don't work on it. With evidence they didn't have, ask "
               f"them: {person_close.how_to_ask(self.work_item_id)}."] if self.person_closed() else []),
            *(["", untrusted.NOTE] if note else []),
            "",
            "## Finding",
            untrusted.block(f"Title: {title}\nLocation: {self._where()}\n\n{objective}"),
            "",
            "## Recommendation",
            untrusted.block("\n".join([recommendation or "(none)", "", "Acceptance criteria:",
                                        *([f"- {c}" for c in criteria]
                                          or ["- Fix the finding without regressing related paths."])])),
        ]
        evidence = loc.get("evidence") or (self.narrative or {}).get("description") or ""
        if evidence:
            lines.extend(["", "## Evidence", untrusted.block(str(evidence)[:2000])])
        snippet = loc.get("code_snippet") or ""
        if snippet:
            lines.extend(["", "## Code snippet", untrusted.block(str(snippet)[:3000])])
        impact = self.impact or {}
        call_path = impact.get("call_path") or []
        if call_path:
            lines.extend(["", "## Call path", untrusted.block("\n".join(f"- {_one_line(p)}" for p in call_path))])
        if callers := impact.get("callers"):
            lines.extend(["", "## Callers", untrusted.block("\n".join(callers_brief_lines(callers)))])
        verify = self.verification or {}
        if cmds:
            lines.extend(["", "## Verify", untrusted.block("\n".join(f"- {_one_line(c)}" for c in cmds))])
        if py := self.requires_python():
            lines.extend(["", "## Supported Python", untrusted.block(f"requires-python: {py}"), _PYTHON_ASK])
        lines.extend(["", "## Done means", f"- {self.done_means()}"])
        if self.kind not in ROOTLESS_KINDS:
            lines.append(f"- {ROOT_EXAMPLE_ASK}")
        if ask := _REPO_TEST_ASKS.get(repo):
            lines.append(f"- {ask}")
        if self.kind == "class_guard" and (cov := (self.governance or {}).get("class_coverage")):
            from auditor.class_coverage import coverage_brief

            # repo names and our own counts: no text from a scanned repo except an exemption's reason
            head, *rows = coverage_brief(cov)
            lines.extend(["", "## Coverage", head, *([untrusted.block("\n".join(rows))] if rows else [])])
        last = verify.get("evidence") or {}
        if self.status == "unverified" and last.get("reason"):
            lines.extend(["- Last validate_patch passed but didn't prove the fix:", untrusted.block(str(last["reason"]))])
        attempts = self.attempts()
        if attempts:
            lines.extend(["", f"## Earlier attempts ({len(attempts)}, newest first)",
                          untrusted.block("\n".join(f"- {_attempt_line(a)}" for a in attempts[-BRIEF_ATTEMPTS:][::-1]))])
        rules = (self.governance or {}).get("architecture_rules_hit") or []
        if rules:
            hits = [f"- {_one_line(r.get('rule_name', r))}: {_one_line(r.get('evidence', ''))}" if isinstance(r, dict)
                    else f"- {_one_line(r)}" for r in rules]
            lines.extend(["", "## Architecture constraints", untrusted.block("\n".join(hits))])
        # *link_base* is the API's base now: a stored pack_url keeps the base of the run that wrote it, and 805 open
        # packs still linked a plain-http LAN address after the API moved to https (#346).
        pack_url = (f"{link_base.rstrip('/')}/audit/packs/{self.work_item_id}" if link_base
                    else (self.repair or {}).get("pack_url") or "")
        if pack_url:
            lines.extend(["", f"Full pack: {pack_url}"])
        lines.append("")
        lines.append(_STRUCTURE_GUIDANCE if self.kind in STRUCTURE_KINDS
                     else "Merge only as the house rules say: through the server's merge route. Prefer minimal patches with "
                          "citations.")
        return "\n".join(lines)

    def done_means(self, *, short: bool = False) -> str:
        """The evidence validate_patch needs before it resolves this pack (#58). *short* is the
        one-liner for compact briefs, where every character comes out of the bundle budget."""
        from auditor.evidence import needs_repro

        if self.kind == "world_model":
            return "Nothing to close: this is context, not work."
        if self.kind == "class_guard":  # #771: per repo, then the class
            if short:
                return "a proven guard (or an exemption) in every repo with open findings"
            return ("A guard is per repo: record each one with `/guard` once it merges, and the nightly run proves it. "
                    "This pack resolves only when every repo with open findings in the class has a proven guard or "
                    "a recorded exemption; a validate_patch pass in one repo is progress, not done.")
        if self.kind in STRUCTURE_KINDS:
            if short:
                return "the violation is gone, none added or moved, tests pass"
            return ("The structure scan must find the violation on `dev` and not with your patch, the patch must not "
                    "add or move one, and the project's tests must run and pass; otherwise the pack becomes "
                    "`unverified`. `evidence_waiver` can stand in for the tests, never for the structure.")
        if self.kind == "cortex_dedupe":
            if short:
                return "the copy is gone, none added, moved, renamed or exempted, tests pass"
            return ("The shared-helper rule must find the copy on `dev` and not with your patch, the patch must not add, "
                    "move, rename or exempt one, and the project's tests must run and pass; otherwise the pack becomes "
                    "`unverified`. `evidence_waiver` can stand in for the tests, never for the copy.")
        if self.kind == "verification":
            if short:
                return "a non-trivial property/stateful test runs and passes (or repro if fixing a latent bug)"
            return ("Add or extend a non-trivial property-based or stateful model test (`hypothesis` / "
                    "`RuleBasedStateMachine`, `fast-check`, `proptest`, or `rapid`) covering the cited module with "
                    "real assertions, and the project's tests must run and pass (`Evidence: property`); if the test "
                    "uncovers a real bug on `dev` and you fix it in the same patch, `Evidence: repro` also resolves it.")
        repro = needs_repro({"kind": self.kind, "narrative": self.narrative})
        if short:
            return "a test failing on dev, passing with the fix" if repro else "tests pass (lint alone: unverified)"
        if repro:
            return ("Add or change a test that fails on `dev` and passes with your fix; validate_patch runs it on "
                    "both trees. Without one the pack becomes `unverified`. If no test can exercise the behaviour, "
                    "pass `evidence_waiver` with the reason; it counts only when the run shows nothing better. "
                    "Where the app has a way in (a route, a CLI, a job, a real producer's output), let the test "
                    "enter there, and say in `way_in` where the failing input comes from and which code lets it "
                    "through; it is recorded with the evidence.")
        return ("The project's tests (or npm checks) must run and pass; lint alone leaves the pack `unverified`. "
                "Docs- or config-only changes are exempt.")

    def to_compact_md(self) -> str:
        """Short brief (no snippet/evidence) used by bundles under a token budget. The scanned repo's text is in
        one :func:`untrusted.block`, as in :meth:`to_brief_md`."""
        recommendation, criteria, cmds = self._brief_text()
        title = _one_line((self.narrative or {}).get("title", self.work_item_id))
        data = [f"Title: {title}", f"Location: {self._where()}", "",
                recommendation or (self.narrative or {}).get("description") or title]
        if criteria:
            data.extend(["", "Acceptance:", *[f"- {c}" for c in criteria[:4]]])
        if callers := (self.impact or {}).get("callers"):
            data.extend(["", callers_compact_line(callers)])
        if cmds:
            data.extend(["", "Verify: " + "; ".join(_one_line(c) for c in cmds[:2])])
        if py := self.requires_python():
            data.extend(["", f"requires-python: {py}"])
        if attempts := self.attempts():
            data.extend(["", f"Tried {len(attempts)}x before; last: {_attempt_line(attempts[-1], short=True)}"])
        return "\n".join([
            f"## Pack `{self.work_item_id}`",
            f"{self.kind} · {(self.priority or {}).get('severity', 'MEDIUM')} · "
            f"status={self.status or DEFAULT_PACK_STATUS} · repo: {(self.repo or {}).get('name', '')}",
            untrusted.block("\n".join(data)),
            f"Done: {self.done_means(short=True)}",
            *([_PYTHON_ASK_SHORT] if self.requires_python() else []),
            *([ask] if (ask := _REPO_TEST_ASKS.get((self.repo or {}).get("name", ""))) else []),
        ])

    def attempts(self) -> list[dict[str, Any]]:
        """Earlier validate_patch attempts on this pack, oldest first (#225). History only: nothing
        that sets a status or judges evidence reads them."""
        return [a for a in (self.verification or {}).get("attempts") or [] if isinstance(a, dict)]

    def to_rag_text(self) -> str:
        """Slim text for audit_docs retrieval (not a full dump). Retrieval hands it to agents, so the
        repo-derived fields (title, path, recommendation) sit in one untrusted block, as in a brief (#272),
        and the recommendation is the one the brief shows."""
        entry = self.to_index_entry(path="")
        data = [
            f"title={_one_line(entry['title'])}" if entry["title"] else "",
            f"file={self.shown_path()}" if entry["file_path"] else "",
            self._brief_text()[0],
        ]
        parts = [
            f"Agent coding pack {self.work_item_id}",
            f"kind={self.kind} layer={entry['layer']} status={entry['status']} "
            f"severity={entry['severity']} repo={entry['repo']}",
            untrusted.NOTE,
            untrusted.block("\n".join(d for d in data if d)),
            f"Its whole brief: GET /audit/packs/{self.work_item_id}/brief",
        ]
        return "\n".join(p for p in parts if p)


def _one_line(text: Any) -> str:
    """A title on one line, so it can't open new markdown sections under its heading."""
    return " ".join(str(text or "").split())


def packs_dir(output_dir: str | Path) -> Path:
    return Path(output_dir) / "agent_packs"


def index_path(output_dir: str | Path) -> Path:
    return packs_dir(output_dir) / "INDEX.json"


def pack_file_path(output_dir: str | Path, pack_id: str) -> Path:
    """File for ``pack_id``. Safe ids map to themselves, so existing pack files keep their names.

    An id that sanitizing would change (disallowed characters, edge dashes, over 120 chars, empty)
    gets a hash of the original id appended after ``~``, so two distinct ids can never share one
    file: ``~`` is never in a safe id, so a hashed name can't be spelled as a literal id.
    """
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "-", pack_id).strip("-")[:120]
    if safe != pack_id or not safe:
        # an id, not a signature; sha256 would change every existing id
        digest = hashlib.sha1(pack_id.encode("utf-8", "surrogatepass"), usedforsecurity=False).hexdigest()[:16]  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
        safe = f"{safe[:103]}~{digest}" if safe else f"pack~{digest}"
    return packs_dir(output_dir) / f"{safe}.yaml"


def _repo_slug(repo: str) -> str:
    """The repo's name as an id segment: lowercase [a-z0-9] runs joined by '-'. Never empty: a name
    with no such characters ('---', '日本') falls back to 'repo', so ids never read 'pack--<digest>'."""
    return re.sub(r"[^a-z0-9]+", "-", (repo or "repo").lower()).strip("-")[:32].strip("-") or "repo"


def stable_pack_id(
    *,
    repo: str,
    file_path: str,
    title: str,
    source: str = "",
    run_id: str = "",
    finding_id: str = "",
) -> str:
    if finding_id and re.fullmatch(r"[a-zA-Z0-9._-]{4,120}", finding_id):
        return finding_id if finding_id.startswith("pack-") else f"pack-{finding_id}"
    # an id, not a signature: sha256 would change every existing pack id
    digest = hashlib.sha1(  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
        f"{repo}|{file_path}|{title}|{source}|{run_id}".encode(), usedforsecurity=False
    ).hexdigest()[:10]
    return f"pack-{_repo_slug(repo)}-{digest}"


def read_code_snippet(
    repo_path: Path,
    file_path: str,
    line: int,
    radius: int = _SNIPPET_RADIUS,
    *,
    screened: bool = False,
) -> str:
    """*screened*: the whole file goes through the secret screen before the window is cut, so a multi-line value
    (a key whose header sits above the window) is never quoted in part."""
    if not file_path:
        return ""
    # file_path comes from model output: only ever read inside the repo (no "..", no outside
    # absolute path, no symlink out), or the pack could quote the auditor host's secrets.
    try:
        root = Path(repo_path).resolve()
        path = (root / file_path).resolve()
    except (OSError, RuntimeError, ValueError):
        return ""
    if not path.is_relative_to(root):
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if screened:
        text = secret_screen.screen_text(text, cache=False).text  # same line count
    lines = text.splitlines()
    if not lines:
        return ""
    try:
        idx = max(1, int(line or 1)) - 1
    except (TypeError, ValueError):  # e.g. "12-14" or "N/A" from finding JSON
        idx = 0
    start = max(0, idx - radius)
    end = min(len(lines), idx + radius + 1)
    numbered = [f"{i + 1:>5}| {lines[i]}" for i in range(start, end)]
    return "\n".join(numbered)


def _normalize_severity(raw: str) -> str:
    sev = (raw or "MEDIUM").upper()
    if sev not in _SEVERITY_SCORE:
        return "MEDIUM"
    return sev


def _acceptance_from_finding(title: str, recommendation: str, file_path: str) -> list[str]:
    items = [
        f"Address: {title}" if title else "Address the reported finding",
        "Keep the change scoped to the cited file/symbols unless impact requires otherwise",
    ]
    if recommendation:
        items.append(recommendation[:240])
    if file_path:
        items.append(f"Re-check `{file_path}` after the fix")
    return items


def build_pack_from_finding(
    finding: Finding,
    *,
    repo_path: str | Path = "",
    kind: str = "",
    run_id: str = "",
    task_id: str = "",
    call_path: list[str] | None = None,
    directly_changed: list[str] | None = None,
    transitively_affected: list[str] | None = None,
    architecture_rules_hit: list[dict[str, Any]] | None = None,
    draft_pr_url: str | None = None,
    handoff_path: str = "",
    public_base_url: str = "",
    missing_evidence: str = "",
    code_root: str | Path = "",
    symbol: str = "",
    diff_origin: str = "",
) -> AgentCodingPack:
    """*diff_origin* is a diff audit's ``introduced`` or ``pre_existing`` (``diff_auditor.finding_origin``, #617).
    *code_root*, when given, is the tree the snippet is read from instead of *repo_path* (a merge
    refresh audits an export of the merge commit, which the mirror may not have checked out yet).
    *symbol* is the function the finding names, if any; without one the callers listed are those of the
    function around the finding's line (:mod:`auditor.callers`)."""
    # No repo_path means no checkout to read: never fall back to the auditor's own cwd.
    root = Path(repo_path) if repo_path else None
    sev = _normalize_severity(finding.severity)
    pack_id = stable_pack_id(
        repo=finding.repo,
        file_path=finding.file_path,
        title=finding.title,
        source=finding.source,
        run_id=run_id,
        finding_id=finding.id,
    )
    have_root = root is not None and root.exists()
    screened = secret_screen.from_scan(finding.source)  # the pack quotes the code around the value, never it
    tool, cmds = suggest_test_commands(root, finding.file_path) if root and have_root else ("skipped", [])
    if code_root:
        code_file = finding.file_path
        if root is not None and Path(code_file).is_absolute():
            # A path in the checkout names the same file in the exported tree. Compare resolved paths
            # too: a mirror reached through a symlink (the argus-core alias) names a file the scan
            # stored by its real path, and a lexical miss would leave it absolute, so no snippet.
            for base, path in ((root, Path(code_file)), (root.resolve(), Path(code_file).resolve())):
                if path.is_relative_to(base):
                    code_file = str(path.relative_to(base))
                    break
        if Path(code_root).exists():
            # The checkout may predate the merge (it isn't synced first): its projects and test
            # scripts are read from the exported tree too.
            tool, cmds = suggest_test_commands(Path(code_root), code_file)
            snippet = read_code_snippet(Path(code_root), code_file, finding.line, screened=screened)
            callers = pack_callers(Path(code_root), code_file, finding.line, symbol)
        else:
            snippet, callers = "", {}
    else:
        snippet = (read_code_snippet(root, finding.file_path, finding.line, screened=screened)
                   if root and have_root else "")
        callers = pack_callers(root, finding.file_path, finding.line, symbol) if root and have_root else {}
    pack_url = f"{public_base_url.rstrip('/')}/audit/packs/{pack_id}" if public_base_url else ""
    return AgentCodingPack(
        work_item_id=pack_id,
        kind=kind or finding.type or finding.source or "finding",
        priority={"severity": sev, "score": _SEVERITY_SCORE[sev]},
        repo={
            "name": finding.repo,
            "path": str(root) if repo_path else "",
            "base_branch": "dev",
        },
        location={
            "file_path": finding.file_path,
            "line": finding.line,
            "symbol": symbol,
            "code_snippet": snippet,
            "evidence": finding.evidence,
        },
        narrative={
            "title": finding.title,
            "finding_type": finding.type or "",
            "description": finding.description,
            "recommendation": finding.recommendation,
            "acceptance_criteria": _acceptance_from_finding(
                finding.title, finding.recommendation, finding.file_path
            ),
            "missing_evidence": missing_evidence,
        },
        impact={
            "directly_changed": list(directly_changed or []),
            "transitively_affected": list(transitively_affected or []),
            "call_path": list(call_path or []),
            "impacted_repos": [finding.repo] if finding.repo else [],
            **({"callers": callers} if callers else {}),
        },
        governance={"architecture_rules_hit": list(architecture_rules_hit or []), "related_findings": []},
        verification={
            "validate_endpoint": "POST /audit/validate_patch",
            "suggested_test_commands": cmds,
            "tool": tool,
            "max_iterations": 3,
        },
        repair={
            "slug": pack_id.replace("pack-", "repair/", 1) if pack_id.startswith("pack-") else f"repair/{pack_id}",
            "draft_pr_url": draft_pr_url,
            "pack_url": pack_url,
            "intent_markdown": "",
        },
        provenance={
            "source": finding.source,
            "finding_id": finding.id,
            "run_id": run_id,
            "task_id": task_id,
            "detected_at": finding.detected_at or utc_now_iso(),
            "handoff_path": handoff_path,
            **({"diff_origin": diff_origin} if diff_origin else {}),
            **({"found_by": dict(finding.found_by)} if finding.found_by else {}),
        },
    )


def _worker_call_path(raw: Any) -> list[str]:
    """Worker ``call_path`` as a list; a single string is one hop chain, not a list of characters."""
    if not raw:
        return []
    if isinstance(raw, str):
        return [p.strip() for p in raw.split("->") if p.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(p) for p in raw]
    return [str(raw)]


def build_pack_from_worker_finding(
    finding: dict[str, Any],
    *,
    repo: str,
    repo_path: str | Path,
    mission: str,
    run_id: str,
    task_id: str,
    worker_summary: str = "",
    draft_pr_url: str | None = None,
    handoff_path: str = "",
    public_base_url: str = "",
    found_by: dict[str, Any] | None = None,
) -> AgentCodingPack:
    file_path = str(finding.get("file") or finding.get("file_path") or "")
    line_m = re.match(r"\D*(\d+)", str(finding.get("line") or ""))  # "42", "42-50", "L42", "12.0"
    line = int(line_m.group(1)) if line_m else 0
    title = str(finding.get("title") or f"{mission} finding")
    sev = _normalize_severity(str(finding.get("severity") or "MEDIUM"))
    description = str(finding.get("missing_evidence") or worker_summary or title)
    recommendation = str(finding.get("recommendation") or f"Fix {title} in {file_path or repo}")
    fid = str(finding.get("id") or "")
    finding_obj = Finding(
        id=fid or "",
        type=str(finding.get("category") or mission or "finding"),
        severity=sev,
        repo=repo,
        file_path=file_path,
        line=line,
        title=title,
        description=description,
        evidence=json.dumps(finding, ensure_ascii=False)[:2000],
        recommendation=recommendation,
        source=f"conductor-{mission}",
        found_by=found_by or None,
    )
    pack = build_pack_from_finding(
        finding_obj,
        repo_path=repo_path,
        kind=mission,
        run_id=run_id,
        task_id=task_id,
        call_path=_worker_call_path(finding.get("call_path")),
        draft_pr_url=draft_pr_url,
        handoff_path=handoff_path,
        public_base_url=public_base_url,
        missing_evidence=str(finding.get("missing_evidence") or ""),
        symbol=str(finding.get("symbol") or ""),
    )
    pack.repair["intent_markdown"] = pack.to_brief_md()
    return pack


def _load_yaml(text: str) -> Any:
    return yamlio.safe_load(text)


def _read_pack_yaml(path: Path) -> dict[str, Any] | None:
    try:
        data = _load_yaml(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _carry_over_lifecycle(pack: AgentCodingPack, existing: dict[str, Any],
                          wontfix_closes: WontfixCloses | None = None) -> None:
    """Re-emitting a pack must not reset an agent-set status back to ``open``.

    With *wontfix_closes* (a scan's re-detection, :func:`wontfix_closes`) a wontfix pack is reported again:
    see :func:`_reported_again_closed`."""
    found = pack.status == DEFAULT_PACK_STATUS  # the writer reports the finding, and sets no status of its own
    prev = AgentCodingPack.from_dict(existing, fallback_id=pack.work_item_id)
    # A re-report refreshes detected_at; when the finding was first made is kept (validate_patch asks whether its fix
    # was already on dev by then: api_evidence._fixed_before_report).
    first = [str(t) for t in ((prev.provenance or {}).get("first_detected_at"), (prev.provenance or {}).get("detected_at"))
             if t]
    if first and isinstance(pack.provenance, dict):
        pack.provenance["first_detected_at"] = min(first)
    first_run = str((prev.provenance or {}).get("first_run_id") or (prev.provenance or {}).get("run_id") or "")
    if first_run and isinstance(pack.provenance, dict) and first_run != str(pack.provenance.get("run_id") or ""):
        pack.provenance["first_run_id"] = first_run
    if isinstance(pack.provenance, dict):  # the model that found it first; a later re-report is not a new find
        pack.provenance.pop("found_by", None)
        if by := (prev.provenance or {}).get("found_by"):
            pack.provenance["found_by"] = by
    if prev.governance.get("recurrence_of") and not pack.governance.get("recurrence_of"):
        pack.governance["recurrence_of"] = prev.governance["recurrence_of"]
    if prev.governance.get("finding_class") and not pack.governance.get("finding_class"):
        # The nightly classify step re-checks it against the text hash (#53)
        pack.governance["finding_class"] = prev.governance["finding_class"]
    for key in ("class_parent", "class_exception"):  # #54; the class step re-checks them nightly
        if prev.governance.get(key) and not pack.governance.get(key):
            pack.governance[key] = prev.governance[key]
    # A draft PR outlives every status path, an explicit re-emit status included (#7fb8684665)
    if not pack.repair.get("draft_pr_url") and prev.repair.get("draft_pr_url"):
        pack.repair["draft_pr_url"] = prev.repair["draft_pr_url"]
    # So do the last validate_patch decision and earlier attempts (#230, #225): a rescan rebuilds
    # `verification` from the finding, and the evidence is what revalidation and outcome causes read.
    # Carried exactly as written: a rescan never rewrites evidence.
    for key in ("evidence", "attempts"):
        if prev.verification.get(key) and not pack.verification.get(key):
            pack.verification[key] = prev.verification[key]
    if close := prev.person_closed():  # a person's close outlives every re-emit, one with a status of its own included
        pack.status, pack.status_history = DEFAULT_PACK_STATUS, []
        pack.governance[person_close.KEY] = {**close}
    if prev.status == DEFAULT_PACK_STATUS and not prev.status_history:
        return
    for key in ("duplicate_of", "gc"):
        if prev.governance.get(key):
            pack.governance[key] = prev.governance[key]
    if pack.status != DEFAULT_PACK_STATUS:
        # The caller set an explicit status (e.g. conductor in_progress): keep it, but on top of the stored trail,
        # never in place of it (the trust metrics read GC reopenings and closures from that history).
        pack.status_history = [*prev.status_history, *pack.status_history][-_STATUS_HISTORY_MAX:]
        return
    pack.status = prev.status
    pack.status_note = prev.status_note
    pack.status_updated_at = prev.status_updated_at
    pack.status_history = prev.status_history
    closed_by_person = pack.person_closed()
    if pack.status == "obsolete" and not closed_by_person:
        # Closed because no scan reported it; a scan just did, so it's open work again (#67). The note names
        # GC only when GC closed it: the trust metrics judge GC's rules by these reopenings.
        pack.governance.pop("duplicate_of", None)  # open again, it is nobody's duplicate: GC skips one that is
        closed_by_gc = re.match(r"gc \((\w+)\)", str(prev.status_note or ""))
        pack.apply_status("open", f"reported again after pack GC closed it ({closed_by_gc.group(1)})" if closed_by_gc
                          else "reported again after it was closed as obsolete (not by pack GC)")
    elif pack.status == "obsolete" and (found or wontfix_closes is not None) or (
            pack.status == "wontfix" and wontfix_closes is not None):
        _reported_again_closed(pack, wontfix_closes or {})


# A wontfix's note → when each wontfix pack with that note was closed, from the index (``note_key``).
WontfixCloses = dict[str, list[datetime]]
# A bulk-closed pack reported again reopens at these severities (#645's metric: open HIGH/MEDIUM findings hidden
# by an unchecked bulk wontfix). Below them it stays closed, as the issue's triage left LOW: no backlog of LOWs.
BULK_REOPEN_SEVERITIES = frozenset({"CRITICAL", "HIGH", "MEDIUM"})
_REPORTED_AGAIN = "reported again ("


def _parse_at(raw: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def wontfix_closes(output_dir: str | Path, entries: list[dict[str, Any]] | None = None) -> WontfixCloses:
    """When each wontfix pack was closed, by its note's key: what tells a bulk close (#645).

    Read from the index; an entry written before the index carried ``note_key`` is read from its pack (until the
    index is next rebuilt)."""
    out: WontfixCloses = defaultdict(list)
    for e in _index_entries(output_dir) if entries is None else entries:
        if e.get("status") != "wontfix":
            continue
        key, at = e.get("note_key"), e.get("status_updated_at")
        if key is None:
            data = load_pack(output_dir, str(e.get("id") or "")) or {}
            note = str(data.get("status_note") or "")
            key, at = (_wontfix_key(note) if note.strip() else ""), data.get("status_updated_at")
        if key and (t := _parse_at(at)):
            out[str(key)].append(t)
    return out


def bulk_wontfix_others(note: str, closed_at: str, closes: WontfixCloses) -> int:
    """How many other packs *note* closed within ``BULK_WONTFIX_HOURS`` of this one, the bar
    ``update_pack_status`` refuses a new bulk close at. 0 for a person's override, a decision of its own."""
    at = _parse_at(closed_at)
    # Strip once: a leading space used to hide the override prefix (emptiness stripped, the prefix
    # check did not) and the note was then counted as a bulk close. The key uses that same form.
    note = (note or "").strip()
    if not note or note.startswith(OVERRIDE_PREFIX) or at is None:
        return 0
    span = timedelta(hours=BULK_WONTFIX_HOURS).total_seconds()
    return max(0, sum(abs((t - at).total_seconds()) <= span for t in closes.get(_wontfix_key(note), ())) - 1)


def _reported_again_closed(pack: AgentCodingPack, closes: WontfixCloses) -> None:
    """A scan reported the finding of a wontfix pack, or of one a person closed as obsolete, again (#645).

    A bulk wontfix (its note closed :data:`BULK_WONTFIX_MAX` other packs at once, so nobody checked this one)
    reopens at :data:`BULK_REOPEN_SEVERITIES`: it is no judgment about this code. Any other wontfix was decided
    for this pack and keeps absorbing re-detections, or every dismissed finding would come back nightly. What
    stays wontfix gets one status-less "reported again" line, updated on each re-detection, so neither the
    decision's date and note nor the metrics that count wontfix decisions move, and the bounded history isn't
    flooded.

    One a person closed stays closed whatever the scan says, and the report is kept as evidence on their close."""
    run = str((pack.provenance or {}).get("run_id") or "") or "a scan"
    others = 0 if (pack.governance or {}).get("duplicate_of") else bulk_wontfix_others(
        pack.status_note, pack.status_updated_at, closes)
    close = pack.person_closed()
    bulk = others >= BULK_WONTFIX_MAX and not close
    severity = str((pack.priority or {}).get("severity") or "").upper()
    if bulk and severity in BULK_REOPEN_SEVERITIES:
        pack.apply_status("open", f"reported again after a bulk wontfix: its note closed {others} other packs "
                                  f"within {BULK_WONTFIX_HOURS}h, so nobody checked this one ({run}, #645)")
        return
    last = pack.status_history[-1] if pack.status_history else {}
    times = int(last.get("times") or 1) + 1 if "status" not in last and str(last.get("note") or "").startswith(
        _REPORTED_AGAIN) else 1
    why = f"a bulk close of {others + 1} packs, left closed at {severity or 'no severity'}" if bulk else (
        "as decided for this pack")
    if close:
        person_close.add_report(close, pack.location, f"{run} reported the finding again")
        why = f"as {close['by']}, a person, decided"
    entry = {"note": f"{_REPORTED_AGAIN}{run}); still {pack.status}, {why}", "at": utc_now_iso(), "times": times}
    pack.status_history = [*pack.status_history[:-1 if times > 1 else None], entry][-_STATUS_HISTORY_MAX:]


def _screen_pack(pack: AgentCodingPack) -> bool:
    """Committed credentials in *pack* before it is written (#759 task 3, ``secret_screen.screen_stored``): its
    narrative, status note and the notes in its status history (each status note is kept there too) redacted, its
    location's code reported in ``governance.secret_report`` and left as it is. True when prose changed."""
    where = pack.work_item_id
    narrative, _ = secret_screen.screen_stored(pack.narrative or {}, where=f"{where} narrative")
    note = secret_screen.redact(pack.status_note or "", where=f"{where} status_note")
    history = [secret_screen.screen_stored(h, where=f"{where} status_history")[0] if isinstance(h, dict) else h
               for h in pack.status_history or []]
    _, reported = secret_screen.screen_stored({"location": pack.location or {}}, where=where)
    changed = narrative != (pack.narrative or {}) or note != (pack.status_note or "")
    pack.narrative, pack.status_note, pack.status_history = narrative, note, history
    if reported:
        pack.governance = {**(pack.governance or {}), "secret_report": reported}
    elif (pack.governance or {}).get("secret_report"):
        pack.governance = {k: v for k, v in pack.governance.items() if k != "secret_report"}
    return changed


def write_pack(
    pack: AgentCodingPack,
    output_dir: str | Path,
    *,
    preserve_status: bool = True,
    wontfix_closes: WontfixCloses | None = None,
    person: str = "",
) -> Path:
    """Write *pack*, carrying the stored lifecycle over unless *preserve_status* is false.

    With it false, a pack that would leave a person's close is refused (:class:`PersonClosed`) unless *person* does it:
    the last check, for a writer that sets a status without ``apply_status``.

    A scan's re-detection passes *wontfix_closes* (:func:`wontfix_closes`): a wontfix pack it repeats is
    then reported again (:func:`_reported_again_closed`)."""
    root = packs_dir(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    path = pack_file_path(output_dir, pack.work_item_id)
    if preserve_status and path.exists():
        existing = _read_pack_yaml(path)
        if existing:
            _carry_over_lifecycle(pack, existing, wontfix_closes)
    elif not person and (kept := _stored_person_close(path)) and not (
            kept[0] == pack.status and person_close.same(kept[1], pack.person_closed())):
        raise PersonClosed(pack.work_item_id, *kept)
    if _screen_pack(pack):  # the stored brief was built from text the screen just changed
        pack.repair["intent_markdown"] = ""
    if not pack.repair.get("intent_markdown"):
        pack.repair["intent_markdown"] = pack.to_brief_md()
    # Atomic: a concurrent load_pack must never read half a YAML (it would 404 a real pack).
    atomic_write_text(path, yaml.safe_dump(pack.to_dict(), sort_keys=False, allow_unicode=True))
    # Sidecar brief for agents that prefer markdown
    atomic_write_text(path.with_suffix(".md"), pack.to_brief_md())
    return path


FOUND_BACK = "found back"  # no person: a check


def reopen_found_back(pack: AgentCodingPack, output_dir: str | Path, why: str) -> None:
    """Reopen and write *pack*: a check that reads dev itself found its defect there. One a person marked ``resolved`` is
    reopened too, since what they said no longer holds; one they closed any other way is not (:class:`PersonClosed`)."""
    who = FOUND_BACK if pack.status == "resolved" else ""
    pack.apply_status("open", why, person=who)
    write_pack(pack, output_dir, preserve_status=False, person=who)


def _stored_person_close(path: Path) -> tuple[str, dict[str, Any], str] | None:
    """The status a person closed a stored pack with, their close, and their note. Nearly every pack has none, so the YAML is parsed only when
    the text says so."""
    try:
        if f"{person_close.KEY}:" not in path.read_text(encoding="utf-8", errors="replace"):
            return None
    except OSError:
        return None
    data = _read_pack_yaml(path) or {}
    close = person_close.record(data)
    return (str(data.get("status")), close, str(data.get("status_note") or "")) if close else None


_INDEX_THREAD_LOCK = threading.RLock()
_index_lock_depth = threading.local()


@contextmanager
def pack_lock(output_dir: str | Path):
    """Serialise pack and INDEX.json read-modify-writes across API threads and other processes.

    Every writer that loads a pack, decides on its state and writes it back holds this for the whole
    load → check → write → index step, or a concurrent claim can be overwritten (GC, guards, emits).

    Re-entrant within a thread; the file lock is taken only at the outermost level."""
    with _INDEX_THREAD_LOCK:
        depth = getattr(_index_lock_depth, "n", 0)
        _index_lock_depth.n = depth + 1
        try:
            if depth:
                yield
                return
            root = packs_dir(output_dir)
            root.mkdir(parents=True, exist_ok=True)
            with open(root / ".INDEX.lock", "w") as fh:
                try:
                    import fcntl
                    fcntl.flock(fh, fcntl.LOCK_EX)
                except ImportError:  # pragma: no cover — non-POSIX: the thread lock alone
                    pass
                yield
        finally:
            _index_lock_depth.n = depth


def _index_entry(pack: AgentCodingPack, output_dir: str | Path, yaml_path: Path,
                 public_base_url: str = "") -> dict[str, Any]:
    rel = str(yaml_path.relative_to(Path(output_dir)))
    url = ""
    if public_base_url:
        url = f"{public_base_url.rstrip('/')}/audit/packs/{pack.work_item_id}"
    elif pack.repair.get("pack_url"):
        url = str(pack.repair["pack_url"])
    return pack.to_index_entry(path=rel, url=url)


def _write_index(output_dir: str | Path, entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Sort *entries*, add the counts, and replace INDEX.json atomically (readers never see half)."""
    # World model first (ecosystem, then repos), then specialists by score.
    def _sort_key(e: dict[str, Any]) -> tuple:
        layer = e.get("layer") or "specialist"
        layer_rank = 0 if layer == "world_model" else 1
        # ecosystem overview before per-repo world packs
        kind_rank = 0 if e.get("id") == "pack-world-ecosystem" else 1
        return (layer_rank, kind_rank, -float(e.get("score") or 0), e.get("repo", ""), e.get("id", ""))

    entries.sort(key=_sort_key)
    by_kind: dict[str, int] = {}
    for e in entries:
        k = str(e.get("kind") or "unknown")
        by_kind[k] = by_kind.get(k, 0) + 1
    world_ids = [e["id"] for e in entries if e.get("layer") == "world_model"]
    specialist_ids = [e["id"] for e in entries if e.get("layer") != "world_model"]
    by_status: dict[str, int] = {}
    for e in entries:
        if e.get("layer") == "world_model":  # context every bundle opens with, never work: not an open pack (#657)
            continue
        st = str(e.get("status") or DEFAULT_PACK_STATUS)
        by_status[st] = by_status.get(st, 0) + 1
    payload = {
        "updated_at": utc_now_iso(),
        "count": len(entries),
        "loop": "scan → compressed world model → specialist coding packs",
        "layers": {
            "world_model": world_ids,
            "specialist": specialist_ids,
        },
        "kind_counts": by_kind,
        "status_counts": by_status,
        "discovery": dict(PACK_DISCOVERY),
        "packs": entries,
    }
    atomic_write_text(index_path(output_dir), json.dumps(payload, indent=2))
    return payload


def rebuild_index(output_dir: str | Path, *, public_base_url: str = "") -> dict[str, Any]:
    """Re-read every pack YAML and rewrite INDEX.json (nightly syncs and repairs; seconds on thousands of packs)."""
    root = packs_dir(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    with pack_lock(output_dir):
        entries: list[dict[str, Any]] = []
        for yaml_path in sorted(root.glob("*.yaml")):
            try:
                data = _load_yaml(yaml_path.read_text(encoding="utf-8")) or {}
            except (OSError, ValueError, yaml.YAMLError) as exc:  # ValueError: bad UTF-8
                logger.warning("skip bad pack %s: %s", yaml_path, exc)
                continue
            if not isinstance(data, dict) or not data.get("work_item_id"):
                continue
            try:  # one malformed pack must not leave INDEX.json stale for every other pack
                entries.append(_index_entry(AgentCodingPack.from_dict(data), output_dir, yaml_path, public_base_url))
            except Exception as exc:  # skip the pack, keep the rebuild
                logger.warning("skip malformed pack %s: %s", yaml_path, exc, exc_info=True)
        return _write_index(output_dir, entries)


def upsert_index_entries(output_dir: str | Path, packs: list[AgentCodingPack], *,
                         public_base_url: str = "") -> None:
    """Replace these packs' INDEX.json entries in place (a status change, a GC pass, an emit),
    rebuilding only when the index is missing or unreadable. The caller holds ``pack_lock``.

    Cost is one read and one write of INDEX.json however many packs exist; a full rebuild re-parses
    every pack (seconds of GIL-bound work at thousands of packs, tests/test_hot_paths.py)."""
    if not packs:
        return
    try:
        doc = json.loads(index_path(output_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = None
    entries = doc.get("packs") if isinstance(doc, dict) else None
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        # Valid JSON of the wrong shape is as unreadable as a torn write: rebuild it
        rebuild_index(output_dir, public_base_url=public_base_url)
        return
    fresh = {p.work_item_id: _index_entry(p, output_dir, pack_file_path(output_dir, p.work_item_id), public_base_url)
             for p in packs}
    _write_index(output_dir, [e for e in entries if e.get("id") not in fresh] + list(fresh.values()))


def _upsert_index_entry(output_dir: str | Path, pack: AgentCodingPack, *, public_base_url: str = "") -> None:
    upsert_index_entries(output_dir, [pack], public_base_url=public_base_url)


def reindex_pack(output_dir: str | Path, pack_id: str, *, public_base_url: str = "") -> None:
    """Bring one pack's INDEX.json entry in line with its file; a pack with no file changes nothing.
    The caller holds ``pack_lock``."""
    data = load_pack(output_dir, pack_id)
    if data is not None:
        _upsert_index_entry(output_dir, AgentCodingPack.from_dict(data, fallback_id=pack_id),
                            public_base_url=public_base_url)


def load_pack(output_dir: str | Path, pack_id: str) -> dict[str, Any] | None:
    path = pack_file_path(output_dir, pack_id)
    if not path.exists():
        # An id whose file name differs (sanitised or truncated) is found through INDEX.json.
        # Never by parsing every pack: that cost ~1.5 s per unknown id on the live set.
        try:
            entries = json.loads(index_path(output_dir).read_text(encoding="utf-8")).get("packs") or []
        except (OSError, ValueError):
            return None
        rel = next((e.get("path") for e in entries if e.get("id") == pack_id), None)
        if not isinstance(rel, str) or not rel:
            return None
        try:  # INDEX.json is data: its path must lead to a file under output_dir
            path = safe_join(output_dir, rel, label="INDEX.json path")
        except PathRefused:
            return None
    try:
        data = _load_yaml(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _index_entries(output_dir: str | Path) -> list[dict[str, Any]]:
    """INDEX.json entries, rebuilding the index when it is missing or unreadable."""
    idx_file = index_path(output_dir)
    if idx_file.exists():
        try:
            data = json.loads(idx_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # ValueError covers JSONDecodeError and bad UTF-8
            data = None
        packs = data.get("packs") if isinstance(data, dict) else None
        if isinstance(packs, list):
            return list(packs)
    return list(rebuild_index(output_dir).get("packs") or [])


def list_packs(
    output_dir: str | Path,
    *,
    repo: str = "",
    severity: str = "",
    kind: str = "",
    layer: str = "",
    q: str = "",
    run_id: str = "",
    status: str = "",
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Filter INDEX entries. ``status`` may be comma-separated (e.g. ``open,claimed``).

    ``offset`` skips that many matches before ``limit``, so a caller can page until a
    short page. The listing itself never says it was cut short.
    """
    entries = _index_entries(output_dir)

    repo_l = repo.lower().strip()
    sev_l = severity.upper().strip()
    kind_l = kind.lower().strip()
    layer_l = layer.lower().strip()
    q_l = q.lower().strip()
    run_l = run_id.strip()
    status_set = {s.strip().lower() for s in status.split(",") if s.strip()}

    out: list[dict[str, Any]] = []
    skipped = 0
    start = offset if offset > 0 else 0
    for entry in entries:
        if status_set and str(entry.get("status") or DEFAULT_PACK_STATUS).lower() not in status_set:
            continue
        if repo_l and repo_l not in str(entry.get("repo", "")).lower():
            # World-model ecosystem pack applies to all repos
            if not (
                entry.get("kind") == "world_model"
                and entry.get("id") == "pack-world-ecosystem"
            ):
                continue
        if sev_l and str(entry.get("severity", "")).upper() != sev_l:
            continue
        if kind_l and kind_l not in str(entry.get("kind", "")).lower():
            continue
        if layer_l and layer_l != str(entry.get("layer", "")).lower():
            continue
        if run_l and run_l != str(entry.get("run_id", "")):
            continue
        if q_l:
            hay = " ".join(
                str(entry.get(k, ""))
                for k in ("id", "title", "repo", "file_path", "kind", "layer")
            ).lower()
            if q_l not in hay:
                continue
        if skipped < start:
            skipped += 1
            continue
        out.append(entry)
        if len(out) >= max(1, limit):
            break
    return out


class PackStatusConflict(Exception):
    """The pack's status is not one the caller expected (someone else changed it first)."""

    def __init__(self, pack_id: str, current: str, note: str, holder_at: str) -> None:
        super().__init__(f"pack {pack_id} is {current}")
        self.pack_id, self.current, self.note, self.at = pack_id, current, note, holder_at


class PersonClosed(PackStatusConflict):
    """A person closed the pack, and only a person moves it. The message is for an agent: who closed it, when and why,
    with the reason in an untrusted-data block, and how to ask."""

    def __init__(self, pack_id: str, status: str, close: dict[str, Any], note: str) -> None:
        super().__init__(pack_id, status, note, str(close.get("at") or ""))
        self.by = str(close.get("by") or "")

    def __str__(self) -> str:
        return (f"nothing was changed: a person ({self.by}) closed pack {self.pack_id} as {self.current} on {self.at[:16].replace('T', ' ')} "
                f"UTC, and only a person reopens it. Their reason:\n{untrusted.block(self.note)}\nDon't work on it. If you have "
                f"something they didn't, ask them to reconsider: {person_close.how_to_ask(self.pack_id)}")


class PartWritten(OSError):
    """A status change failed part-way and what it had written could not be taken back: the pack is not as it was."""


# A claim succeeds only from these: claiming a claimed or in-progress pack would let two agents
# fix the same thing, each believing it owns it.
CLAIMABLE_STATUSES: frozenset[PackStatus] = frozenset({"open", "unverified", "obsolete", "wontfix", "resolved"})


# A pack resolves through validate_patch, with evidence (#58). Anything else that sets "resolved" is a person's
# override: refused without a reason, and recorded with this prefix so the trust metrics count it (#268).
OVERRIDE_PREFIX = "manual override: "
MIN_OVERRIDE_CHARS = 20
DIRECT_RESOLVE_REFUSAL = (
    "a pack resolves through validate_patch, with evidence: POST /audit/validate_patch with the fix and its test. "
    "For a fix already merged to dev, validate its commit: the commit's diff as the patch and base_ref set to its "
    "parent. If there is no fix to prove, set obsolete or wontfix with a note. An agent never resolves a pack "
    "any other way: overriding the evidence bar is a person's call, made on the pack page, and every override is "
    "counted (evidence.direct_resolve)")


class DirectResolveRefused(ValueError):
    """A ``resolved`` status set outside validate_patch without an override reason."""


@dataclass(frozen=True)
class ValidatedPass:
    """What validate_patch hands the writer after a passing run: the only value that lets ``resolved`` skip the
    override reason. A record, not a flag, so nothing a request carries (a bool, string or dict from JSON) can
    stand in for it; the API builds one only in ``_resolve_pack_after_validation``. It names the pack it was built
    for: the writer refuses it for any other pack, so one pack's pass can't resolve another."""

    repo: str
    tool: str = ""
    pack_id: str = field(default="", kw_only=True)


# A wontfix is a judgment about one pack's code (#645). On 2026-12-06/07 one note closed 1,709 packs nobody had looked
# at one by one, and a later re-detection of each kept that status: real findings were hidden. A note already used on
# BULK_WONTFIX_MAX other packs in the last BULK_WONTFIX_HOURS is refused, unless a person gives an override reason
# (written into the note, as for a direct resolve). Pack GC's own closes don't come through here.
BULK_WONTFIX_MAX = 20
BULK_WONTFIX_HOURS = 24
_WONTFIX_NOTES = ".wontfix_notes.jsonl"  # under agent_packs/: {"at", "key", "pack"} per wontfix set here
BULK_WONTFIX_REFUSAL = (
    "a wontfix is a judgment about this pack's code: give a note about it (what you checked and why it isn't a "
    "defect here). The same note on many packs reads as a bulk close; a person can pass an override reason.")


class BulkWontfixRefused(ValueError):
    """A ``wontfix`` whose note was already used on many packs lately, without an override reason."""


# A wontfix whose note opens with "Duplicate of pack-<id>" records the keeper in ``governance.duplicate_of`` (#657),
# the same link dedupe_packs writes: pack GC's ``keeper_closed`` and the duplicate counts read only that field.
_DUPLICATE_NOTE_RE = re.compile(r"\s*duplicate of\s+(pack-[A-Za-z0-9][A-Za-z0-9._-]*)", re.IGNORECASE)
_DUPLICATE_CHAIN_MAX = 50
# A duplicate's keeper in one of these is closed: pack GC's ``keeper_closed`` closes the duplicate as well.
KEEPER_CLOSED_STATUSES = frozenset({"resolved", "obsolete"})


class DuplicateKeeperRefused(ValueError):
    """A wontfix note names a keeper pack that is missing, the pack itself, or a duplicate of the pack."""


def duplicate_keeper(note: str) -> str:
    """The keeper a note names when it opens with "Duplicate of pack-<id>", else ``""``."""
    m = _DUPLICATE_NOTE_RE.match(note or "")
    return m.group(1).rstrip(".-") if m else ""


def _keeper_problem(pack_id: str, keeper: str, exists: Any, link_of: Any) -> str:
    """Why *keeper* can't be *pack_id*'s keeper, or ``""``. *exists(id)* says whether a pack exists; *link_of(id)*
    gives a pack's ``duplicate_of``. A chain of links that leads back to *pack_id* is a cycle."""
    if keeper == pack_id:
        return f"the note names {pack_id} as a duplicate of itself"
    if not exists(keeper):
        return f"the note names {keeper} as the keeper, and no such pack exists"
    seen, cur = {keeper}, keeper
    for _ in range(_DUPLICATE_CHAIN_MAX):
        cur = link_of(cur)
        if not cur or cur in seen:
            break
        if cur == pack_id:
            return f"{keeper} is itself a duplicate of {pack_id}: linking them would make a cycle"
        seen.add(cur)
    else:
        nxt = link_of(cur)
        if nxt == pack_id:
            return f"{keeper} is itself a duplicate of {pack_id}: linking them would make a cycle"
        if nxt and nxt not in seen:
            return f"{keeper} has a duplicate chain longer than {_DUPLICATE_CHAIN_MAX} links and cannot be verified"
    return ""


def _stored_duplicate_of(output_dir: str | Path, pack_id: str) -> str:
    data = load_pack(output_dir, pack_id)
    return str(((data or {}).get("governance") or {}).get("duplicate_of") or "")


def link_duplicate_notes(output_dir: str | Path, *, apply: bool = False,
                         public_base_url: str = "") -> dict[str, Any]:
    """Backfill ``governance.duplicate_of`` on wontfix packs whose note says "Duplicate of pack-<id>" (#657).

    Read-only unless *apply* (a missing INDEX.json is rebuilt first, as every reader does). Idempotent: a pack that
    already carries a link is not a candidate. A note naming a
    missing keeper, the pack itself, or a pack that leads back to it is skipped and reported. ``keeper_closed`` counts
    the linked packs whose keeper is resolved or obsolete: the ones pack GC's ``keeper_closed`` rule then closes.
    """
    entries = _index_entries(output_dir)  # a missing index is rebuilt first, as every reader does
    status_of = {str(e.get("id")): str(e.get("status") or DEFAULT_PACK_STATUS) for e in entries}
    links = {str(e.get("id")): str(e.get("duplicate_of")) for e in entries if e.get("duplicate_of")}
    planned: list[dict[str, Any]] = []
    skipped: dict[str, list[dict[str, str]]] = defaultdict(list)
    for e in entries:
        pid = str(e.get("id") or "")
        if str(e.get("status") or "") != "wontfix" or e.get("duplicate_of"):
            continue
        data = load_pack(output_dir, pid)
        if data is None or str(data.get("status") or "") != "wontfix" or (data.get("governance") or {}).get(
                "duplicate_of"):
            continue
        keeper = duplicate_keeper(str(data.get("status_note") or ""))
        if not keeper:
            continue
        why = _keeper_problem(pid, keeper, lambda k: k in status_of or load_pack(output_dir, k) is not None,
                              links.get)
        if why:
            reason = "self" if keeper == pid else "cycle" if "cycle" in why else "missing_keeper"
            skipped[reason].append({"id": pid, "duplicate_of": keeper, "why": why})
            continue
        links[pid] = keeper
        keeper_status = status_of.get(keeper) or str((load_pack(output_dir, keeper) or {}).get("status") or "")
        planned.append({"id": pid, "duplicate_of": keeper, "keeper_status": keeper_status})
    by_keeper_status: dict[str, int] = defaultdict(int)
    for d in planned:
        by_keeper_status[d["keeper_status"]] += 1
    report: dict[str, Any] = {
        "dry_run": not apply,
        "planned": len(planned),
        "keeper_status": dict(sorted(by_keeper_status.items())),
        "keeper_closed": sum(1 for d in planned if d["keeper_status"] in KEEPER_CLOSED_STATUSES),
        "skipped": {k: len(v) for k, v in sorted(skipped.items())},
        "links": planned,
        "skipped_detail": dict(skipped),
        "linked": 0,
    }
    if not apply or not planned:
        return report
    written: list[AgentCodingPack] = []
    with pack_lock(output_dir):  # re-check each pack under the lock: the index above may be stale by now
        for d in planned:
            data = load_pack(output_dir, d["id"])
            if data is None:
                continue
            pack = AgentCodingPack.from_dict(data, fallback_id=d["id"])
            if pack.status != "wontfix" or pack.governance.get("duplicate_of"):
                continue
            pack.governance["duplicate_of"] = d["duplicate_of"]
            write_pack(pack, output_dir, preserve_status=False)
            written.append(pack)
        upsert_index_entries(output_dir, written, public_base_url=public_base_url)
    report["linked"] = len(written)
    return report


def _wontfix_key(note: str) -> str:
    return hashlib.sha256(" ".join(note.lower().split()).encode()).hexdigest()[:16]


def _wontfix_notes_lock_path(output_dir: str | Path) -> Path:
    return packs_dir(output_dir) / f"{_WONTFIX_NOTES}.lock"


@contextmanager
def _wontfix_notes_lock(output_dir: str | Path):
    """Exclusive lock for the wontfix-notes read-filter-rewrite.

    ``update_pack_status`` holds this from :func:`_bulk_wontfix_uses` through the rewrite, so an append
    that takes the same lock cannot land between the read and the replace. The flock is on a sidecar
    file: the rewrite replaces the log, and a lock on the log's own inode would not cover the new file.
    """
    path = _wontfix_notes_lock_path(output_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as fh:  # lock fd only; binary so the host locale never decodes it
        try:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX)
        except ImportError:  # non-POSIX: pack_lock's thread lock is what serialises this process
            pass
        yield


def _bulk_wontfix_uses(output_dir: str | Path, key: str, pack_id: str, now: datetime) -> tuple[int, list[str]]:
    """How many other packs got this note within the window, and the log's lines still in it (to rewrite).

    A line that cannot be parsed, or has no usable ``at``, is kept. The rewrite drops only rows whose
    ``at`` is outside the window, not a partial append or a newer schema this version cannot read.
    The caller holds :func:`_wontfix_notes_lock` from this read through the rewrite.
    """
    from auditor.textio import read_text_lenient

    since = now - timedelta(hours=BULK_WONTFIX_HOURS)
    keep: list[str] = []
    uses = set()
    for ln in read_text_lenient(Path(output_dir) / "agent_packs" / _WONTFIX_NOTES, default="").splitlines():
        try:
            row = json.loads(ln)
            at = datetime.fromisoformat(str(row["at"]))
        except (ValueError, KeyError, TypeError):
            keep.append(ln)  # a partial append or a newer schema must survive the rewrite
            continue
        if at.tzinfo is None:  # rows are written in UTC; a legacy or hand-written line may omit the offset
            at = at.replace(tzinfo=UTC)
        if at < since:
            continue
        keep.append(ln)
        other_pack = row.get("pack")
        if row.get("key") == key and other_pack != pack_id and isinstance(other_pack, str) and other_pack:
            # A row with no usable ``pack`` is not evidence any other pack got this note: str(None)
            # would be one more "pack" every malformed row shares, inflating the bulk-close count.
            uses.add(other_pack)
    return len(uses), keep


def update_pack_status(
    output_dir: str | Path,
    pack_id: str,
    status: str,
    note: str = "",
    *,
    public_base_url: str = "",
    repair_updates: dict[str, Any] | None = None,
    verification_updates: dict[str, Any] | None = None,
    expect: Any = None,
    via_validate_patch: ValidatedPass | None = None,
    override_reason: str = "",
    duplicate_of: str | None = None,
    person: str = "",
    person_closed: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Persist a lifecycle status on the pack YAML and refresh INDEX.json.

    With *expect* (a collection of statuses) the change is compare-and-set: if the pack's current
    status is not in it, nothing is written and ``PackStatusConflict`` is raised. Returns the
    updated pack dict, or ``None`` when the pack does not exist. Raises ``ValueError`` for an
    unknown status.

    ``resolved`` is set only by validate_patch (*via_validate_patch*, a :class:`ValidatedPass`; any other value
    raises ``TypeError``), or by a person's override with a reason
    of at least :data:`MIN_OVERRIDE_CHARS`, which is written into the note behind :data:`OVERRIDE_PREFIX`.
    Anything else raises ``DirectResolveRefused`` and writes nothing: this is the one writer every route, the
    MCP server and the CLI go through, so the evidence bar holds whichever way a caller comes in.

    *duplicate_of* sets the pack's link to its keeper (``""`` drops it), for taking back a close whose note named one.

    *person* names the person making the change; a route or the CLI passes it only for a person's own credential. A pack a
    person closed moves for nobody else (:class:`PersonClosed`), validate_patch included. *person_closed* puts an earlier
    close back as it was (its own time and evidence), when they take their reopening back: its note was taken then, so
    nothing about it is asked again.

    The pack file, INDEX.json and the bulk-close log change together: when a write fails, those before it are taken back
    and the error is raised, or :class:`PartWritten` when they can't be.
    """
    if status not in PACK_STATUSES:
        raise ValueError(f"invalid pack status {status!r}; expected one of {PACK_STATUSES}")
    if via_validate_patch is not None and not isinstance(via_validate_patch, ValidatedPass):
        raise TypeError("via_validate_patch takes the ValidatedPass validate_patch built, not "
                        f"{type(via_validate_patch).__name__}: a flag is no proof a validation ran")
    # A lone surrogate (a JSON "\ud800" escape) is not text: UTF-8 refuses it, and libyaml cannot read it back, so the
    # pack would be stored and then read as missing. Replace it here, in the one writer every route goes through.
    note = note.encode("utf-8", "surrogatepass").decode("utf-8", "replace") if note else note
    restoring = bool(person) and person_closed is not None
    if status == "resolved" and via_validate_patch is None and not restoring:
        reason = (override_reason or "").strip()
        if len(reason) < MIN_OVERRIDE_CHARS:
            raise DirectResolveRefused(f"not resolved: {DIRECT_RESOLVE_REFUSAL}")
        note = OVERRIDE_PREFIX + reason + (f" ({note.strip()})" if note and note.strip() else "")
    keeper = duplicate_keeper(note) if status == "wontfix" and not restoring else ""
    bulk_log: list[str] | None = None
    # Locked end to end so two writers on one pack can't interleave, and the index is patched in
    # place: a full rebuild per claim took ~12 s of GIL-bound parsing and queued every other agent.
    with pack_lock(output_dir):
        data = load_pack(output_dir, pack_id)
        if data is None:
            return None
        if via_validate_patch is not None and via_validate_patch.pack_id != pack_id:
            raise DirectResolveRefused(f"not {status}: the validate_patch pass was built for pack "
                                       f"{via_validate_patch.pack_id or '(none)'!r}, not {pack_id!r}")
        pack = AgentCodingPack.from_dict(data, fallback_id=pack_id)
        current = pack.status or DEFAULT_PACK_STATUS
        if expect is not None and current not in expect:
            raise PackStatusConflict(pack_id, current, pack.status_note, pack.status_updated_at)
        if keeper and (why := _keeper_problem(pack_id, keeper, lambda k: load_pack(output_dir, k) is not None,
                                              lambda k: _stored_duplicate_of(output_dir, k))):
            raise DuplicateKeeperRefused(f"not wontfix: {why}. Name the pack this one repeats, or write the note "
                                         "without \"Duplicate of\"")
        keep_status = False
        if status == "resolved" and via_validate_patch is not None and pack.kind == "class_guard":
            # One repo's patch is progress on a class pack, never its end (#771): coverage resolves it. A pack
            # already resolved (by coverage, or a person's override) keeps its status and note: a pass is no reason
            # to undo that, and the override must stay visible to the recheck.
            from auditor.class_coverage import validated_progress

            if current == "resolved":
                keep_status = True
            else:
                status, note = validated_progress(pack, note or "validate_patch passed")
        # The notes lock covers the read, the in-memory filter and the rewrite. pack_lock serialises
        # status updates; this one is the log's own, so an append that takes it cannot land in the gap.
        # No note counts as one shared note: it says nothing about this pack's code either.
        rewriting_notes = status == "wontfix" and not restoring
        with _wontfix_notes_lock(output_dir) if rewriting_notes else nullcontext():
            if rewriting_notes:
                now = datetime.now(UTC)
                note = (note or "").strip()
                key = _wontfix_key(note)
                uses, bulk_log = _bulk_wontfix_uses(output_dir, key, pack_id, now)
                if uses >= BULK_WONTFIX_MAX:
                    reason = (override_reason or "").strip()
                    if len(reason) < MIN_OVERRIDE_CHARS:
                        same = "this note" if note else "a wontfix without a note"
                        raise BulkWontfixRefused(f"not wontfix: {same} closed {uses} other packs in the last "
                                                 f"{BULK_WONTFIX_HOURS}h; {BULK_WONTFIX_REFUSAL}")
                    note = OVERRIDE_PREFIX + reason + (f" ({note})" if note else "")
                bulk_log.append(json.dumps({"at": now.isoformat(), "key": key, "pack": pack_id}))
            if not keep_status:
                pack.apply_status(status, (note or "")[:2000], person=person)
            if restoring:
                pack.governance[person_close.KEY] = dict(person_closed or {})
            if keeper:
                pack.governance["duplicate_of"] = keeper
            elif duplicate_of is not None:
                _link(pack, duplicate_of)
            if repair_updates:
                pack.repair.update(repair_updates)
            if verification_updates:
                pack.verification.update(verification_updates)
            indexed = False
            try:
                write_pack(pack, output_dir, preserve_status=False, person=person)
                _upsert_index_entry(output_dir, pack, public_base_url=public_base_url)
                indexed = True
                if bulk_log is not None:
                    atomic_write_text(packs_dir(output_dir) / _WONTFIX_NOTES, "\n".join(bulk_log) + "\n")
            except BaseException as failed:
                _take_back_part(output_dir, before=data, pack=pack, indexed=indexed, failed=failed,
                                public_base_url=public_base_url)
                raise
    return pack.to_dict()


def _take_back_part(output_dir: str | Path, *, before: dict[str, Any], pack: AgentCodingPack, indexed: bool,
                    failed: BaseException, public_base_url: str) -> None:
    """Undo what a failed :func:`update_pack_status` wrote of *pack*: the file is *before* again, and INDEX.json when it had
    the change (*indexed*). The log is written last, so it never has it. :class:`PartWritten` when that fails, or when the
    file is neither: somebody's later change, which stays."""
    pid = pack.work_item_id

    def state(p: AgentCodingPack) -> tuple[Any, ...]:
        return p.status, p.status_updated_at, p.status_history

    def stored() -> tuple[Any, ...]:
        return state(AgentCodingPack.from_dict(load_pack(output_dir, pid) or {}, fallback_id=pid))

    old = AgentCodingPack.from_dict(before, fallback_id=pid)
    try:
        why = "" if stored() in (state(old), state(pack)) else "it changed again meanwhile"
        if not why:
            try:
                write_pack(old, output_dir, preserve_status=False, person="put back")
            except OSError:
                if stored() != state(old):  # else the file is right: it never changed, or only the .md copy failed
                    raise
            if indexed:
                _upsert_index_entry(output_dir, old, public_base_url=public_base_url)
    except (OSError, ValueError) as exc:
        why = f"{type(exc).__name__}: {exc}"
    if why:
        raise PartWritten(f"{pid} was set to {pack.status}, but not all of it could be saved ({type(failed).__name__}) and "
                          f"it could not be put back: {why}") from failed


def _link(pack: AgentCodingPack, keeper: str) -> None:
    if keeper:
        pack.governance["duplicate_of"] = keeper
    else:
        pack.governance.pop("duplicate_of", None)


def put_back_status(output_dir: str | Path, pack_id: str, *, before: dict[str, Any], changed: dict[str, Any],
                    public_base_url: str = "") -> bool:
    """Take back one :func:`update_pack_status` whose caller could not finish: the pack gets the status, note, history and
    duplicate link of *before* again, as if the change had never been made. Only while the pack is still as *changed*,
    what that call returned, left it: a later change is somebody's, and stays (False)."""
    with pack_lock(output_dir):
        data = load_pack(output_dir, pack_id)
        if data is None:
            return False
        pack, old, new = (AgentCodingPack.from_dict(d, fallback_id=pack_id) for d in (data, before, changed))
        if (pack.status, pack.status_updated_at, pack.status_history) != (new.status, new.status_updated_at, new.status_history):
            return False
        pack.status, pack.status_note = old.status, old.status_note
        pack.status_updated_at, pack.status_history = old.status_updated_at, old.status_history
        _link(pack, str(old.governance.get("duplicate_of") or ""))
        pack.governance.pop(person_close.KEY, None)
        if close := old.person_closed():
            pack.governance[person_close.KEY] = close
        write_pack(pack, output_dir, preserve_status=False, person="put back")
        _upsert_index_entry(output_dir, pack, public_base_url=public_base_url)
        # a put-back of an earlier close (its time isn't this change's) wrote no line of its own
        if new.status == "wontfix" and (new.person_closed() or {}).get("at") in (None, new.status_updated_at):
            _forget_wontfix_note(output_dir, pack_id)
    return True


def _forget_wontfix_note(output_dir: str | Path, pack_id: str) -> None:
    """Drop *pack_id*'s latest line from the bulk-close log: that close did not happen, so it counts toward no limit."""
    from auditor.textio import read_text_lenient

    with _wontfix_notes_lock(output_dir):
        path = packs_dir(output_dir) / _WONTFIX_NOTES
        rows = read_text_lenient(path, default="").splitlines()
        for n in range(len(rows) - 1, -1, -1):
            try:
                row = json.loads(rows[n])
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("pack") == pack_id:
                del rows[n]
                atomic_write_text(path, "".join(f"{r}\n" for r in rows))
                return


def note_evidence(output_dir: str | Path, pack_id: str, kind: str, key: str, why: str, *, public_base_url: str = "") -> bool:
    """Keep what a nightly step found about a pack a person closed on their close (``person_close.add_evidence``): the
    pack stays closed and :mod:`auditor.reconsider` asks them. False when no person's close stands on it."""
    with pack_lock(output_dir):
        data = load_pack(output_dir, pack_id)
        pack = AgentCodingPack.from_dict(data or {}, fallback_id=pack_id)
        if not (close := pack.person_closed()):
            return False
        person_close.add_evidence(close, kind, key, why)
        write_pack(pack, output_dir, preserve_status=False)
        _upsert_index_entry(output_dir, pack, public_base_url=public_base_url)
    return True


# Earlier validate_patch attempts kept on a pack, and how many a full brief shows (#225). Both are
# fixed, so a brief costs the same however often a pack has been tried.
MAX_ATTEMPTS = 10
BRIEF_ATTEMPTS = 3
_ATTEMPT_TEXT = 300  # chars per reason / failure line


def record_validation_attempt(output_dir: str | Path, pack_id: str, attempt: dict[str, Any]) -> bool:
    """Append *attempt* to the pack's ``verification.attempts``, keeping the last ``MAX_ATTEMPTS``.

    History for the next agent, never a lifecycle change: status, status history and evidence are left
    exactly as they were. Returns False when the pack doesn't exist."""
    rec = {k: v for k, v in attempt.items() if v not in (None, "", [], {})}
    if rid := action_log.request_id():  # the validate_patch request this attempt came from (#269)
        rec.setdefault("request", rid)
    if isinstance(rec.get("reason"), str):
        rec["reason"] = _one_line(rec["reason"])[:_ATTEMPT_TEXT]
    if rec.get("failures"):
        rec["failures"] = [_one_line(str(f))[:_ATTEMPT_TEXT] for f in rec["failures"][:5]]
    with pack_lock(output_dir):
        data = load_pack(output_dir, pack_id)
        if data is None:
            return False
        pack = AgentCodingPack.from_dict(data, fallback_id=pack_id)
        pack.verification["attempts"] = [*pack.attempts(), rec][-MAX_ATTEMPTS:]
        write_pack(pack, output_dir, preserve_status=False)
    return True


def _attempt_line(a: dict[str, Any], *, short: bool = False) -> str:
    """One attempt as a brief line: when, outcome, evidence, why, and (full brief) what failed."""
    agent = a.get("agent") or ""
    head = " · ".join(str(x) for x in (str(a.get("at") or "")[:10], a.get("outcome") or "?",
                                       f"by {agent}" if agent else "", a.get("evidence"), a.get("tool"),
                                       f"base {a['base_sha']}" if a.get("base_sha") else "") if x)
    why = str(a.get("reason") or "")
    if short:
        return f"{head}: {why[:120]}" if why else head
    fails = a.get("failures") or []
    tail = f": {why}" if why else ""
    if fails:
        tail += ("; " if tail else ": ") + "failed: " + " | ".join(str(f) for f in fails[:3])
    return head + tail


def snapshot_pack_lifecycle(output_dir: str | Path) -> dict[str, dict[str, Any]]:
    """Capture non-default lifecycle state so a full re-emit can restore it."""
    snap: dict[str, dict[str, Any]] = {}
    for yaml_path in packs_dir(output_dir).glob("*.yaml"):
        data = _read_pack_yaml(yaml_path)
        if not data or not data.get("work_item_id"):
            continue
        pack = AgentCodingPack.from_dict(data)
        if pack.status == DEFAULT_PACK_STATUS and not pack.status_history and not pack.repair.get("draft_pr_url"):
            continue
        snap[pack.work_item_id] = {
            "status": pack.status,
            "status_note": pack.status_note,
            "status_updated_at": pack.status_updated_at,
            "status_history": pack.status_history,
            "draft_pr_url": pack.repair.get("draft_pr_url"),
            person_close.KEY: pack.person_closed(),
        }
    return snap


def restore_pack_lifecycle(
    output_dir: str | Path,
    snapshot: dict[str, dict[str, Any]],
    *,
    public_base_url: str = "",
) -> int:
    """Re-apply a :func:`snapshot_pack_lifecycle` onto packs that were re-emitted.

    Each pack is read and written under :func:`pack_lock`, and a pack whose status changed after the
    snapshot (a claim, a ``validate_patch`` result landing while the emit ran) keeps that newer status:
    the snapshot only puts back what the emit lost, never what an agent set since."""
    restored = 0
    for pack_id, state in snapshot.items():
        with pack_lock(output_dir):
            data = load_pack(output_dir, pack_id)
            if data is None:
                continue
            pack = AgentCodingPack.from_dict(data, fallback_id=pack_id)
            snap_at = str(state.get("status_updated_at") or "")
            if pack.status_updated_at and pack.status_updated_at > snap_at:
                continue  # changed since the snapshot: the newer status stands
            pack.status = state.get("status") or DEFAULT_PACK_STATUS
            pack.status_note = str(state.get("status_note") or "")
            pack.status_updated_at = snap_at
            pack.status_history = list(state.get("status_history") or [])
            if (close := state.get(person_close.KEY)) and not pack.governance.get(person_close.KEY):
                pack.governance[person_close.KEY] = close
            if state.get("draft_pr_url") and not pack.repair.get("draft_pr_url"):
                pack.repair["draft_pr_url"] = state["draft_pr_url"]
            write_pack(pack, output_dir, preserve_status=False)
            restored += 1
    if restored:
        rebuild_index(output_dir, public_base_url=public_base_url)
    return restored


def pack_rag_ingest_enabled(explicit: bool | None = None) -> bool:
    """Resolve whether packs should be pushed to RAG.

    Default on. ``AI_AUDIT_PACK_RAG_INGEST=0`` (or false/no/off) is a kill switch that
    wins over everything; otherwise an explicit ``True``/``False`` (``--no-rag``) is honored.
    """
    env = os.getenv("AI_AUDIT_PACK_RAG_INGEST", "").strip().lower()
    if env in {"0", "false", "no", "off"}:
        return False
    return True if explicit is None else bool(explicit)


def _truncate_text(text: str, cap: int) -> tuple[str, bool]:
    if len(text) <= cap:
        return text, False
    keep = max(0, cap - len(_TRUNCATION_MARK))
    return text[:keep].rstrip() + _TRUNCATION_MARK, True


# What a brief says beside the cited project's requires-python (#700): 11 packs were fixed and "proven" by tests that
# injected an exception only an excluded Python raises.
_PYTHON_ASK = ("A finding that holds only on a Python this excludes is not a bug here: report it as a "
               "`false_positive` through the pack feedback tool, don't fix it, and never prove it with a test that "
               "injects the exception.")
_PYTHON_ASK_SHORT = "Holds only on an excluded Python? Report a false_positive, no fix."


def _world_brief_md(data: dict[str, Any], cap: int) -> tuple[str, bool]:
    """A world-model pack within *cap* characters. It is read from the repos' own code and docs, so it is the
    scanned repo's text too (#272): escaped, then cut, then wrapped, so the cut never drops the closing fence."""
    narrative = data.get("narrative") or {}
    title = _one_line(narrative.get("title") or data.get("work_item_id", ""))
    head = f"# World model `{data.get('work_item_id', '')}`"
    body = "\n".join((title, str(narrative.get("recommendation") or ""), "", str(narrative.get("description") or "")))
    body, cut = _truncate_text(untrusted.escape(body), max(0, cap - len(head) - 1 - untrusted.OVERHEAD))
    return f"{head}\n{untrusted.wrap_escaped(body)}", cut


def _specialist_rank(entry: dict[str, Any], *, repo: str, q: str) -> float | None:
    """Higher is better; ``None`` means the pack is unrelated to *repo*."""
    primary = str(entry.get("repo") or "") == repo
    impacted = repo in (entry.get("impacted_repos") or [])
    if not (primary or impacted):
        return None
    if entry.get("kind") == "class_guard":
        # One guard closes many findings here, so it leads the bundle for every repo it covers (#54).
        primary = True
    sev = _SEVERITY_SCORE.get(str(entry.get("severity") or "MEDIUM").upper(), 0.3)
    score = 0.5 * sev + 0.5 * float(entry.get("score") or 0.0)
    score += 1.0 if primary else 0.3
    if q:
        hay = " ".join(
            str(entry.get(k, "")) for k in ("id", "title", "file_path", "kind")
        ).lower()
        if q.lower() in hay:
            score += 0.25
    # Prefer work nobody has picked up yet.
    status = str(entry.get("status") or DEFAULT_PACK_STATUS)
    if status == "claimed":
        score -= 0.15
    elif status == "in_progress":
        score -= 0.3
    elif status == "unverified":
        score -= 0.2  # a fix exists; what's missing is the proof
    if entry.get("kind") == "class_guard":
        score += 1.0
    elif entry.get("class_parent") and not entry.get("class_exception"):
        score -= 0.1  # its guard task covers it
    return score


def _consolidates(entry: dict[str, Any]) -> bool:
    """Deletion or consolidation work: an approved extraction, or a workaround to remove (#60)."""
    return (entry.get("kind") == "extraction" or entry.get("finding_class") == "workaround"
            or str(entry.get("title") or "").startswith(workaround.TITLES))


def _areas(entry: dict[str, Any]) -> set[str]:
    """The ``repo/dir`` areas a pack works in."""
    if entry.get("areas"):
        return set(entry["areas"])
    repo, fp = str(entry.get("repo") or ""), str(entry.get("file_path") or "")
    if not fp:
        return set()
    return {f"{repo}/{os.path.dirname(rel_path(repo, fp))}"}


def consolidation_first(ranked: list[tuple[float, dict[str, Any]]]) -> list[tuple[float, dict[str, Any]]]:
    """Move each consolidation pack ahead of the first higher-ranked fix in one of its areas (#60):
    delete the copy or the workaround before fixing another instance of it, so the fix isn't made
    in a place about to go, or copied from one. Everything else keeps its order."""
    out = list(ranked)
    for item in [t for t in ranked if _consolidates(t[1])]:
        areas = _areas(item[1])
        if not areas:
            continue
        i = next(k for k, t in enumerate(out) if t is item)
        j = next((k for k, (_, e) in enumerate(out[:i]) if not _consolidates(e) and _areas(e) & areas), None)
        if j is not None:
            out.insert(j, out.pop(i))
    return out


# A repo name in a bundle request: it becomes a pack id and a query value, so nothing else gets through.
_REPO_NAME = re.compile(r"[A-Za-z0-9._-]+")


def build_pack_bundle(
    output_dir: str | Path,
    *,
    repo: str,
    token_budget: int = DEFAULT_BUNDLE_TOKEN_BUDGET,
    q: str = "",
    limit_specialists: int = 5,
    status: str = ",".join(BUNDLE_STATUSES),
    public_base_url: str = "",
    refused: Callable[[str], bool] = lambda _pack_id: False,
    reserved: Callable[[list[str]], dict[str, str]] | None = None,
    capped: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """One-call mission bundle for a consuming agent working in *repo*.

    World model (ecosystem + architecture memory + ``pack-world-<repo>``) plus the
    top-ranked specialist packs, with ``briefs_markdown`` capped at roughly
    ``token_budget`` tokens (``CHARS_PER_TOKEN`` chars each). Lowest-ranked specialists
    are dropped first; the ecosystem world pack is never dropped (only truncated).
    *refused* says which packs agents already refused: they are left out, and ``refused`` counts them.

    *reserved* answers which of some pack ids are kept for one agent, and why (``clear_packs.reserved_reasons``): they
    are left out and named under ``reserved``. The caller passes it, because this module may not reach what it reads.

    *capped* says of an index entry whether the cap on open PRs holds it back (``auditor/pr_cap.py``): those are left out
    and counted under ``held_back``.

    Raises ``ValueError`` when *repo* is not a plain repo name (letters, digits, ``.``, ``_``, ``-``; no ``..``).
    """
    repo = repo.strip()
    if not _REPO_NAME.fullmatch(repo) or ".." in repo:
        raise ValueError(f"invalid repo name {repo!r}: use letters, digits, '.', '_' or '-'")
    char_budget = max(400, int(token_budget) * CHARS_PER_TOKEN)
    index_entries = list_packs(output_dir, status=status, layer="specialist", limit=10_000)
    ranked = sorted(
        (
            (rank, entry)
            for entry in index_entries
            if (rank := _specialist_rank(entry, repo=repo, q=q)) is not None
        ),
        key=lambda t: (-t[0], str(t[1].get("id", ""))),
    )
    offered = [(rank, entry) for rank, entry in ranked if not refused(str(entry.get("id") or ""))]
    left_out = len(ranked) - len(offered)
    open_to = [(r, e) for r, e in offered if not (capped and capped(e))]
    held_back = len(offered) - len(open_to)
    held = reserved([str(e.get("id") or "") for _, e in open_to]) if reserved else {}
    ranked = consolidation_first([(r, e) for r, e in open_to if str(e.get("id") or "") not in held])
    candidates = len(ranked)
    ranked = ranked[: max(0, limit_specialists)]

    # what the blocks below are, said once (#272); it counts against the budget like any section
    sections: list[str] = [untrusted.NOTE]
    used = len(untrusted.NOTE) + 2
    truncated = False
    world_model: list[dict[str, Any]] = []
    # (pack id, share of the char budget it may use)
    for pack_id, share in (
        (WORLD_ECOSYSTEM_ID, 0.30),
        (f"pack-world-{repo}", 0.25),
        (WORLD_MEMORY_ID, 0.15),
    ):
        data = load_pack(output_dir, pack_id)
        if data is None:
            continue
        world_model.append(data)
        cap = min(int(char_budget * share), char_budget - used)
        if pack_id != WORLD_ECOSYSTEM_ID and cap < 200:
            truncated = True
            continue
        md, cut = _world_brief_md(data, max(cap, 200))
        sections.append(md)
        used += len(md) + 2
        truncated = truncated or cut
    # Stable world-model order for consumers: ecosystem, architecture memory, repo.
    order = {WORLD_ECOSYSTEM_ID: 0, WORLD_MEMORY_ID: 1}
    world_model.sort(key=lambda d: order.get(str(d.get("work_item_id")), 2))

    from auditor import stigmergy

    stig_field = stigmergy.StigmergyField(output_dir)
    specialists: list[dict[str, Any]] = []
    included: list[str] = []
    dropped: list[str] = []
    budget_exhausted = False
    position = 0  # bundle_rank over the packs that made it in, so a skipped candidate leaves no gap
    for rank, entry in ranked:
        entry_id = str(entry.get("id") or "")
        data = load_pack(output_dir, entry_id)
        if data is None:
            # A candidate whose file is torn, unreadable or gone must not vanish from the accounting: it
            # is reported dropped by its index id and the bundle says truncated, so a consumer can tell
            # a candidate was lost instead of reading a shorter list as the whole set.
            truncated = True
            dropped.append(entry_id)
            continue
        position += 1
        pack = AgentCodingPack.from_dict(data, fallback_id=entry_id)
        env = stig_field.for_pack(pack.work_item_id, pack_data=data)
        in_brief = False
        if not budget_exhausted:
            remaining = char_budget - used
            full = pack.to_brief_md(note=False, link_base=public_base_url) + env.brief_section()  # note said once, at the top
            compact_base = pack.to_compact_md()
            env_compact = env.brief_section(compact=True)
            compact = f"{compact_base}\n{env_compact}" if env_compact else compact_base
            if len(full) <= remaining:
                md = full
            elif len(compact) <= remaining:
                md, truncated = compact, True
            elif len(compact_base) <= remaining:
                md, truncated = compact_base, True
            else:
                md = ""
                budget_exhausted = True  # drop this and every lower-ranked pack
            if md:
                sections.append(md)
                used += len(md) + 2
                in_brief = True
        if not in_brief:
            truncated = True
            dropped.append(pack.work_item_id)
        else:
            included.append(pack.work_item_id)
        specialists.append(
            {
                **pack.to_dict(),
                "environment": env.to_dict(),
                "bundle_rank": position,
                "rank_score": round(rank, 3),
                "in_brief": in_brief,
            }
        )

    base = public_base_url.rstrip("/")
    discovery = {k: f"{base}{v}" if base else v for k, v in PACK_DISCOVERY.items()}
    discovery["bundle"] = discovery["bundle"].replace("{repo}", quote(repo, safe=""))
    briefs_markdown = "\n\n".join(sections)
    return {
        "repo": repo,
        "world_model": world_model,
        "specialists": specialists,
        "briefs_markdown": briefs_markdown,
        "truncated": truncated,
        "token_budget": int(token_budget),
        "char_budget": char_budget,
        "approx_tokens": len(briefs_markdown) // CHARS_PER_TOKEN,
        "candidates": candidates,
        "refused": left_out,
        "included_ids": included,
        "dropped_ids": dropped,
        # left out: another session's work on one would lose it to its comparison
        "reserved": dict(sorted(held.items())),
        "held_back": held_back,
        "discovery": discovery,
        "hints": [
            "Read briefs_markdown first; GET /audit/packs/{id}/brief has any pack's whole brief.",
            untrusted.NOTE,
            "Claim work: POST /audit/packs/{id}/status {\"status\": \"claimed\"} (mutating auth).",
            "After a fix: POST /audit/validate_patch with pack_id to auto-resolve the pack.",
            "Mark non-actionable packs: POST /audit/packs/{id}/status {\"status\": \"wontfix\", \"note\": \"…\"}.",
        ],
    }


def emit_packs_from_worker_results(
    *,
    output_dir: str | Path,
    run_id: str,
    tasks: list[Any],
    results_by_id: dict[str, Any],
    draft_pr_by_repo: dict[str, str] | None = None,
    draft_pr_by_pack: dict[str, str] | None = None,
    public_base_url: str = "",
    ingest_rag: bool = False,
) -> list[AgentCodingPack]:
    """Write one pack per confirmed worker finding and refresh INDEX.json.

    ``draft_pr_by_pack`` maps pack id → draft PR URL; those packs are marked
    ``in_progress`` with ``repair.draft_pr_url`` set.
    """
    packs: list[AgentCodingPack] = []
    draft_pr_by_repo = draft_pr_by_repo or {}
    draft_pr_by_pack = draft_pr_by_pack or {}
    closes = wontfix_closes(output_dir)
    for task in tasks:
        result = results_by_id.get(task.id)
        if result is None:
            continue
        findings = [f for f in (result.findings or []) if isinstance(f, dict)]
        if not findings:
            continue
        handoff = str(Path(output_dir) / "conductor" / run_id / f"{task.id}.json")
        trace = getattr(result, "trace", None) or {}
        found_by = {k: trace[k] for k in ("model", "effort", "mix", "first", "reason", "opted_in") if k in trace}
        for finding in findings:
            pack = build_pack_from_worker_finding(
                finding,
                found_by=found_by,
                repo=task.repo,
                repo_path=task.repo_path,
                mission=task.mission,
                run_id=run_id,
                task_id=task.id,
                worker_summary=result.summary,
                draft_pr_url=draft_pr_by_repo.get(task.repo),
                handoff_path=handoff,
                public_base_url=public_base_url,
            )
            pr_url = draft_pr_by_pack.get(pack.work_item_id)
            if pr_url:
                pack.repair["draft_pr_url"] = pr_url
                pack.apply_status("in_progress", f"Draft PR opened: {pr_url}")
            write_pack(pack, output_dir, wontfix_closes=closes)
            packs.append(pack)

    rebuild_index(output_dir, public_base_url=public_base_url)
    if ingest_rag and packs:
        ingest_packs_to_rag(packs, output_dir=output_dir)
    return packs


def _rekey(pack: AgentCodingPack, new_id: str) -> None:
    """Give *pack* another id, keeping the id-derived repair slug and pack URL in step."""
    pack.work_item_id = new_id
    pack.repair["slug"] = new_id.replace("pack-", "repair/", 1) if new_id.startswith("pack-") else f"repair/{new_id}"
    if pack.repair.get("pack_url"):
        pack.repair["pack_url"] = f"{str(pack.repair['pack_url']).rsplit('/', 1)[0]}/{new_id}"


def _status_rank(status: str) -> int:
    return _MERGE_INTO_STATUSES.index(status) if status in _MERGE_INTO_STATUSES else len(_MERGE_INTO_STATUSES)


def _merge_targets(entries: list[dict[str, Any]]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Specialist packs a repeat may merge into, grouped by ``(repo, file_path)``.

    Packs closed as a duplicate are left out: the issue lives on in their keeper. One whose keeper is in another repo
    (``pack_move``) stays: no pack here would take the repeat, and a scan reports it until the owner's fix arrives. So
    does one a person closed once its keeper can take no repeat either (resolved or gone): a fresh open pack beside it
    would undo their answer."""
    out: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    repo_of = {str(e.get("id")): str(e.get("repo") or "") for e in entries}
    takes = {str(e.get("id")) for e in entries if str(e.get("status") or DEFAULT_PACK_STATUS) in _MERGE_INTO_STATUSES}
    for e in entries:
        repo = str(e.get("repo") or "")
        if (e.get("layer") == "world_model" or e.get("kind") in _NO_TITLE_MATCH_KINDS
                or (e.get("duplicate_of") and repo_of.get(str(e["duplicate_of"]), repo) == repo
                    and not (e.get(person_close.KEY) and str(e["duplicate_of"]) not in takes))
                or str(e.get("status") or DEFAULT_PACK_STATUS) not in _MERGE_INTO_STATUSES):
            continue
        out[(repo, str(e.get("file_path") or ""))].append(e)
    return out


def merge_into_existing(packs: list[AgentCodingPack], output_dir: str | Path) -> dict[str, str]:
    """Re-key each new pack that repeats an existing pack to that pack's id, in place.

    A repeat is in the same repo and file with a reworded title (``finding_match``), from a
    different run: within one run, near-identical titles in a file are often distinct bugs.
    Each existing pack absorbs at most one new pack, best match first, preferring the pack
    furthest along the lifecycle. Writing the re-keyed pack then carries that pack's status
    over (``write_pack``), so a claimed or wontfix issue stays claimed or wontfix instead of
    reappearing as a fresh open twin. Returns ``{new_id: existing_id}``.
    """
    targets = _merge_targets(_index_entries(output_dir))
    if not targets:
        return {}
    batch_ids = {p.work_item_id for p in packs}
    cands: list[tuple[float, int, int, str]] = []
    for i, p in enumerate(packs):
        if p.kind in _NO_TITLE_MATCH_KINDS or pack_file_path(output_dir, p.work_item_id).exists():
            continue  # an exact-id re-emit already updates its own pack
        run = str((p.provenance or {}).get("run_id") or "")
        loc = p.location or {}
        for e in targets.get(((p.repo or {}).get("name", ""), loc.get("file_path", "")), []):
            if e["id"] in batch_ids or (run and str(e.get("run_id") or "") == run):
                continue
            score = reworded_score((p.narrative or {}).get("title", ""), str(e.get("title") or ""),
                                   loc.get("line"), e.get("line"))
            if score > 0:
                cands.append((-score, _status_rank(str(e.get("status") or "")), i, e["id"]))
    merged: dict[str, str] = {}
    used_new: set[int] = set()
    used_old: set[str] = set()
    for _neg, _rank, i, eid in sorted(cands):
        if i in used_new or eid in used_old:
            continue
        used_new.add(i)
        used_old.add(eid)
        merged[packs[i].work_item_id] = eid
        _rekey(packs[i], eid)
    return merged


def link_recurrences(packs: list[AgentCodingPack], output_dir: str | Path) -> dict[str, str]:
    """Mark each new pack that repeats a *resolved* pack with ``governance.recurrence_of``.

    Resolved packs aren't merge targets (a comeback gets a fresh open pack), but the trust
    metrics (#52) need to know the fix didn't hold. Same match as dedupe (same repo and file,
    reworded title, different run), one resolved pack per new pack, best match first. A scanner's
    rule id is matched as a rule, not as words: the same rule near the same line
    (``finding_match.came_back_score``).
    Returns ``{new_id: resolved_id}``."""
    resolved: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for e in _index_entries(output_dir):
        if (e.get("status") == "resolved" and e.get("layer") != "world_model"
                and e.get("kind") not in _NO_TITLE_MATCH_KINDS):
            resolved[(str(e.get("repo") or ""), str(e.get("file_path") or ""))].append(e)
    if not resolved:
        return {}
    cands: list[tuple[float, int, str]] = []
    for i, p in enumerate(packs):
        if p.kind in _NO_TITLE_MATCH_KINDS or (p.governance or {}).get("recurrence_of"):
            continue
        run = str((p.provenance or {}).get("run_id") or "")
        loc = p.location or {}
        for e in resolved.get(((p.repo or {}).get("name", ""), loc.get("file_path", "")), []):
            if e["id"] == p.work_item_id or (run and str(e.get("run_id") or "") == run):
                continue
            score = came_back_score((p.narrative or {}).get("title", ""), str(e.get("title") or ""),
                                    loc.get("line"), e.get("line"))
            if score > 0:
                cands.append((-score, i, e["id"]))
    linked: dict[str, str] = {}
    used_new: set[int] = set()
    used_old: set[str] = set()
    for _neg, i, eid in sorted(cands):
        if i in used_new or eid in used_old:
            continue
        used_new.add(i)
        used_old.add(eid)
        if packs[i].governance is None:
            packs[i].governance = {}
        packs[i].governance["recurrence_of"] = eid
        linked[packs[i].work_item_id] = eid
    return linked


def dedupe_packs(
    output_dir: str | Path, *, dry_run: bool = False, public_base_url: str = "",
) -> list[dict[str, Any]]:
    """Close open packs that repeat another pack as ``wontfix`` ("duplicate of <id>").

    Same matching as ``merge_into_existing``: same repo and file, reworded title, different
    runs, title-bearing kinds only. In each file the keeper is the pack furthest along the
    lifecycle (in progress, claimed, wontfix, open), newest first; only open packs are closed,
    so nobody's claimed work is touched. Closed duplicates leave the RAG collection like any
    wontfix pack. Returns ``[{id, duplicate_of, title, keeper_status}]``.
    """
    entries = list(rebuild_index(output_dir, public_base_url=public_base_url).get("packs") or [])
    links = {str(e.get("id")): str(e.get("duplicate_of") or "") for e in entries}
    dupes: list[dict[str, Any]] = []
    for group in _merge_targets(entries).values():
        group = sorted(group, key=lambda e: str(e.get("detected_at") or ""), reverse=True)
        group.sort(key=lambda e: _status_rank(str(e.get("status") or "")))
        keepers: list[dict[str, Any]] = []
        for e in group:
            best, best_score = None, 0.0
            for k in keepers:
                if str(k.get("run_id") or "") == str(e.get("run_id") or ""):
                    continue
                # A pack moved to another repo and back is a duplicate of a duplicate of this one: closing this one
                # as the first's would leave the finding on nobody's list
                if _keeper_problem(str(e["id"]), str(k["id"]), links.__contains__, lambda i: links.get(i, "")):
                    continue
                sc = reworded_score(str(e.get("title") or ""), str(k.get("title") or ""), e.get("line"), k.get("line"))
                if sc > best_score:
                    best, best_score = k, sc
            if best is not None and str(e.get("status") or DEFAULT_PACK_STATUS) == "open" and not person_close.reopened_at(
                    (load_pack(output_dir, str(e["id"])) or {}).get("status_history")):  # they want it worked: not a duplicate
                dupes.append({"id": e["id"], "duplicate_of": best["id"], "title": e.get("title", ""),
                              "keeper_status": best.get("status", "")})
            else:
                keepers.append(e)
    if dry_run or not dupes:
        return dupes
    closed: list[AgentCodingPack] = []
    done: list[dict[str, Any]] = []
    # Load, re-check and write under the lock claims take: the index snapshot above is stale by
    # now, and a pack claimed since then is someone's work, not a duplicate to close.
    with pack_lock(output_dir):
        for d in dupes:
            data = load_pack(output_dir, d["id"])
            if data is None:
                continue
            pack = AgentCodingPack.from_dict(data, fallback_id=d["id"])
            if (pack.status or DEFAULT_PACK_STATUS) != "open" or person_close.reopened_at(pack.status_history):
                continue
            pack.apply_status("wontfix", f"duplicate of {d['duplicate_of']}")
            pack.governance["duplicate_of"] = d["duplicate_of"]
            write_pack(pack, output_dir, preserve_status=False)
            closed.append(pack)
            done.append(d)
        rebuild_index(output_dir, public_base_url=public_base_url)
    if closed and pack_rag_ingest_enabled():
        try:
            ingest_packs_to_rag(closed, output_dir=output_dir)  # retires them (wontfix)
        except Exception as exc:  # the next emit re-syncs
            logger.warning("RAG retire of duplicate packs failed: %s", exc, exc_info=True)
    return done


def emit_packs_from_findings(
    findings: list[Finding],
    *,
    output_dir: str | Path,
    repo_path: str | Path = "",
    kind: str = "diff_audit",
    run_id: str = "",
    directly_changed: list[str] | None = None,
    transitively_affected: list[str] | None = None,
    public_base_url: str = "",
    ingest_rag: bool = False,
    repo_paths: dict[str, str | Path] | None = None,
    code_root: str | Path = "",
    diff_origins: list[str] | None = None,
) -> list[AgentCodingPack]:
    """*diff_origins*, when given, is one ``diff_auditor.finding_origin`` per finding, in order (#617)."""
    if diff_origins is not None and len(diff_origins) != len(findings):
        raise ValueError(f"{len(diff_origins)} diff origins for {len(findings)} findings")
    packs: list[AgentCodingPack] = []
    paths = repo_paths or {}
    for i, finding in enumerate(findings):
        root = paths.get(finding.repo, repo_path)
        packs.append(build_pack_from_finding(
            finding,
            repo_path=root,
            code_root=code_root,
            kind=kind,
            run_id=run_id,
            directly_changed=directly_changed,
            transitively_affected=transitively_affected,
            public_base_url=public_base_url,
            diff_origin=diff_origins[i] if diff_origins is not None else "",
        ))
    # Dedupe, recurrence and write_pack all read existing pack state: decide and write under one
    # lock, or two emits both see "new" and write twin packs, or an agent's claim landing in
    # between is overwritten. The index is patched, not rebuilt.
    with pack_lock(output_dir):
        merged = merge_into_existing(packs, output_dir)
        if merged:
            logger.info("%d of %d %s packs repeat an existing pack; reusing its id", len(merged), len(packs), kind)
        recurred = link_recurrences([p for p in packs if p.work_item_id not in merged.values()], output_dir)
        if recurred:
            logger.info("%d %s packs repeat a resolved pack (recurrence_of)", len(recurred), kind)
        closes = wontfix_closes(output_dir)
        for pack in packs:
            write_pack(pack, output_dir, wontfix_closes=closes)
        upsert_index_entries(output_dir, packs, public_base_url=public_base_url)
    if ingest_rag and packs:
        ingest_packs_to_rag(packs, output_dir=output_dir)
    return packs


def finding_from_violation(violation: RuleViolation) -> Finding:
    """Map an architecture RuleViolation onto the Finding contract for packing."""
    repo = ""
    file_path = ""
    line = 0
    # Forms: "repo: path/file.py:123", "repo/path.py", "a → b", "vidita contains …"
    vp = violation.violating_path or ""
    m_repo_file = re.match(
        r"^(?P<repo>[\w.-]+):\s*(?P<path>[\w./-]+\.[a-zA-Z0-9]+):(?P<line>\d+)\s*$",
        vp,
    )
    if m_repo_file:
        repo = m_repo_file.group("repo")
        file_path = m_repo_file.group("path")
        line = int(m_repo_file.group("line"))
    elif "→" in vp or "->" in vp:
        repo = (violation.entities[0] if violation.entities else vp.split("→")[0].split("->")[0]).strip()
        m = re.search(r"([\w./-]+\.[a-zA-Z0-9]+):(\d+)", violation.evidence or "")
        if m:
            file_path = m.group(1)
            line = int(m.group(2))
    elif violation.entities:
        repo = violation.entities[0]
        file_path = vp if ("/" in vp or re.search(r"\.\w+$", vp)) and ":" not in vp.split("/")[0] else ""
        if repo and file_path.startswith(f"{repo}/"):  # "repo/path.py": store the repo-relative path
            file_path = file_path[len(repo) + 1:]
        if not file_path:
            m = re.search(r"([\w./-]+\.[a-zA-Z0-9]+):(\d+)", vp + " " + (violation.evidence or ""))
            if m:
                file_path = m.group(1)
                line = int(m.group(2))
    else:
        parts = vp.split("/", 1)
        if len(parts) == 2 and parts[0]:
            repo, file_path = parts[0], parts[1]
        else:
            repo = vp or "unknown"
    if file_path and not line:  # "repo/path/file.py:123": the line is not part of the path
        m_line = re.match(r"^(.*\.[A-Za-z0-9]+):(\d+)\s*$", file_path)
        if m_line:
            file_path, line = m_line.group(1), int(m_line.group(2))
    if file_path.startswith("/") or ".." in file_path.split("/"):
        # Only a repo-relative path names a file in the repo: joined onto its root, "/etc/x.py" would replace
        # the root and "../x.py" leave it.
        file_path, line = "", 0
    if repo.startswith("/") or {".", ".."} & set(repo.split("/")):  # joined onto the mirrors root in the same way
        repo, file_path, line = "unknown", "", 0

    title = vp if len(vp) <= 120 else f"{violation.rule_name}: {vp[:100]}"
    return Finding(
        id="",
        type=violation.rule_name or "architecture",
        severity=_normalize_severity(violation.severity),
        repo=repo,
        file_path=file_path,
        line=line,
        title=title,
        description=violation.evidence,
        evidence=violation.evidence,
        recommendation=(
            f"Resolve architecture rule `{violation.rule_name}` involving "
            f"{', '.join(violation.entities) or repo}."
        ),
        source="architecture",
        detected_at=violation.detected_at or utc_now_iso(),
    )


_LINE_SUFFIX = re.compile(r":\d+\s*$")


def architecture_issue(rule_name: str, violating_path: str) -> str:
    """What makes two architecture violations the same issue across runs: the rule and the
    violating path without its line, so code moving within a file keeps one pack."""
    return f"{_issue_part(rule_name)}|{_issue_part(_LINE_SUFFIX.sub('', ' '.join((violating_path or '').split())))}"


def _issue_part(text: object) -> str:
    """One half of an architecture issue key, with its own '\\' and '|' escaped, so the single '|' between the
    halves is the only unescaped one. A half with neither is unchanged, so existing pack ids keep their digests."""
    return str(text).replace("\\", "\\\\").replace("|", "\\|")


def architecture_pack_id(repo: str, rule_name: str, violating_path: str) -> str:
    """The stable pack id for an architecture issue, the same on every run that reports it."""
    # an id, not a signature; sha256 would change every existing id
    digest = hashlib.sha1(architecture_issue(rule_name, violating_path).encode(), usedforsecurity=False).hexdigest()[:10]  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    return f"pack-{_repo_slug(repo)}-arch-{digest}"


def architecture_findings(violations: list[RuleViolation]) -> list[Finding]:
    """One finding per architecture issue, each with its stable pack id as ``Finding.id``.
    Violations of one issue (the same rule and file at several lines) share it, evidence merged."""
    by_issue: dict[str, Finding] = {}
    for v in violations:
        f = finding_from_violation(v)
        key = architecture_issue(v.rule_name, v.violating_path)
        if key in by_issue:
            kept = by_issue[key]
            if f.evidence and f.evidence not in (kept.evidence or ""):
                kept.evidence = f"{kept.evidence}\n{f.evidence}" if kept.evidence else f.evidence
                kept.description = kept.evidence
            continue
        f.id = architecture_pack_id(f.repo, v.rule_name, v.violating_path)
        by_issue[key] = f
    return list(by_issue.values())


def emit_packs_from_violations(
    violations: list[RuleViolation],
    *,
    output_dir: str | Path,
    run_id: str = "",
    public_base_url: str = "",
    ingest_rag: bool = False,
    repo_paths: dict[str, str | Path] | None = None,
    limit: int = 50,
) -> list[AgentCodingPack]:
    """One pack per architecture issue, under an id stable across runs, so a re-report updates
    the same pack (keeping its status) instead of adding another. Closing the ones a run no
    longer reports is ``pack_gc.close_unreported_architecture``.

    Only the first *limit* issues are written. The rest are still reported, so anything that closes
    or removes packs must read ``architecture_findings(violations)``, never the packs returned here."""
    reported = architecture_findings(violations)
    findings = reported[: max(1, limit)]
    if len(reported) > len(findings):
        logger.warning("architecture packs: wrote %d of %d reported issues (limit %d); the other %d "
                       "keep their existing packs", len(findings), len(reported), limit,
                       len(reported) - len(findings))
    return emit_packs_from_findings(
        findings,
        output_dir=output_dir,
        kind="architecture",
        run_id=run_id,
        public_base_url=public_base_url,
        ingest_rag=ingest_rag,
        repo_paths=repo_paths,
    )


def emit_world_model_packs(
    *,
    output_dir: str | Path,
    run_id: str = "",
    public_base_url: str = "",
    ingest_rag: bool = False,
    include_repos: bool = True,
    include_ecosystem: bool = True,
    include_memory: bool = True,
    repos: list[str] | None = None,
    code_roots: dict[str, str | Path] | None = None,
) -> list[AgentCodingPack]:
    """Compressed world model: ecosystem overview + per-repo briefings + architecture memory.

    Pass ``repos=["argus-cortex"]`` (and usually ``include_ecosystem=False``,
    ``include_memory=False``) for a lightweight single-repo refresh after a merge. *code_roots*
    maps a repo name to the tree its briefing is read from instead of its checkout (the merge
    refresh's export of the merge commit, which the mirror hasn't synced yet); the pack still
    names the checkout.

    Every pack is built before the first is written, so a briefing that raises writes none of them; only
    the writes and the index patch hold ``pack_lock``.
    """
    from auditor.config import load_ecosystem_config
    from auditor.ecosystem_briefing import (
        _get_repo_roles,
        build_ecosystem_overview,
        build_repo_briefing,
    )
    from auditor.repo_resolver import resolve_repo_path

    from auditor.profile import active

    if active() is not None:
        include_ecosystem = False  # the ecosystem pack describes the suite; a profile's repos aren't in it
    cfg = load_ecosystem_config()
    base = public_base_url.rstrip("/") if public_base_url else ""
    packs: list[AgentCodingPack] = []
    now = utc_now_iso()
    repo_filter = {n.strip().lower() for n in (repos or []) if n and n.strip()}

    if include_ecosystem:
        overview = build_ecosystem_overview(max_chars=8000)
        eco = AgentCodingPack(
            work_item_id="pack-world-ecosystem",
            kind="world_model",
            priority={"severity": "INFO", "score": 1.0},
            repo={"name": "ecosystem", "path": "", "base_branch": "dev"},
            location={"file_path": "ecosystem/ecosystem.md", "line": 1, "symbol": "", "code_snippet": "", "evidence": ""},
            narrative={
                "title": "Argus ecosystem world model",
                "description": overview,
                "recommendation": (
                    "Load this pack before specialist work. Respect cortex ownership, "
                    "agent-composer for RAG/chat, voluptas for ComfyUI, scan branch dev."
                ),
                "acceptance_criteria": [
                    "Do not reimplement argus-cortex contracts in demo UIs",
                    "Route chat/RAG through agent-composer; generation workers call voluptas",
                ],
                "missing_evidence": "",
            },
            impact={"impacted_repos": [r.name for r in cfg.repos if r.enabled]},
            governance={"architecture_rules_hit": [], "related_findings": []},
            verification={"suggested_test_commands": [], "tool": "skipped", "max_iterations": 0},
            repair={
                "pack_url": f"{base}/audit/packs/pack-world-ecosystem" if base else "",
                "intent_markdown": "",
            },
            provenance={
                "source": "ecosystem_briefing",
                "run_id": run_id,
                "task_id": "",
                "detected_at": now,
                "handoff_path": "ecosystem/ecosystem.md",
            },
        )
        packs.append(eco)

    mem_path = Path(cfg.architecture_memory_path)
    if include_memory and mem_path.exists():
        mem_text = mem_path.read_text(encoding="utf-8", errors="replace")[:6000]
        mem = AgentCodingPack(
            work_item_id="pack-world-architecture-memory",
            kind="world_model",
            priority={"severity": "INFO", "score": 0.95},
            repo={"name": "ecosystem", "path": "", "base_branch": "dev"},
            location={
                "file_path": str(mem_path),
                "line": 1,
                "symbol": "",
                "code_snippet": "",
                "evidence": mem_text[:1500],
            },
            narrative={
                "title": "Architecture memory (durable decisions)",
                "description": mem_text,
                "recommendation": "Treat these decisions as constraints unless explicitly superseded.",
                "acceptance_criteria": ["Do not revive out-of-scope legacy stacks"],
                "missing_evidence": "",
            },
            verification={"suggested_test_commands": [], "tool": "skipped", "max_iterations": 0},
            repair={"pack_url": f"{base}/audit/packs/pack-world-architecture-memory" if base else ""},
            provenance={
                "source": "architecture_memory",
                "run_id": run_id,
                "detected_at": now,
                "handoff_path": str(mem_path),
            },
        )
        packs.append(mem)

    if include_repos:
        roles = _get_repo_roles()
        for repo in cfg.repos:
            if not repo.enabled:
                continue
            if repo_filter and repo.name.lower() not in repo_filter:
                continue
            try:
                root = resolve_repo_path(repo)
            except Exception as exc:  # one unresolvable repo must not stop the rest
                logger.warning("skipping %s: can't resolve its path: %s", repo.name, exc, exc_info=True)
                continue
            if not root.exists():
                continue
            code = Path((code_roots or {}).get(repo.name) or root)
            briefing = build_repo_briefing(repo.name, code, max_chars=4000)
            role = roles.get(repo.name, {})
            pack_id = f"pack-world-{repo.name}"
            tool, cmds = suggest_test_commands(code)
            pack = AgentCodingPack(
                work_item_id=pack_id,
                kind="world_model",
                priority={"severity": "INFO", "score": 0.9},
                repo={"name": repo.name, "path": str(root), "base_branch": repo.branch or "dev"},
                location={
                    "file_path": "ecosystem/ecosystem.md",
                    "line": 0,
                    "symbol": "",
                    "code_snippet": "",
                    "evidence": role.get("role", ""),
                },
                narrative={
                    "title": f"World model: {repo.name}",
                    "description": briefing,
                    "recommendation": (
                        f"Use as compressed context when working in {repo.name}. "
                        f"Role: {role.get('label', '')} — {role.get('role', '')}"
                    ),
                    "acceptance_criteria": [
                        f"Stay within {repo.name} ownership unless cross-repo pack says otherwise",
                    ],
                    "missing_evidence": "",
                },
                impact={"impacted_repos": [repo.name]},
                verification={
                    "suggested_test_commands": cmds[:2],
                    "tool": tool,
                    "max_iterations": 0,
                },
                repair={"pack_url": f"{base}/audit/packs/{pack_id}" if base else ""},
                provenance={
                    "source": "repo_briefing",
                    "run_id": run_id,
                    "detected_at": now,
                    "handoff_path": str(root),
                },
            )
            packs.append(pack)

    with pack_lock(output_dir):
        for pack in packs:
            write_pack(pack, output_dir)
        upsert_index_entries(output_dir, packs, public_base_url=public_base_url)
    if ingest_rag and packs:
        ingest_packs_to_rag(packs, output_dir=output_dir)
    return packs


def refresh_pack_rag(output_dir: str | Path, updated: dict[str, Any] | None) -> dict[str, Any] | None:
    """Re-send (or retire, once closed) one pack's RAG doc after its status changed.

    Every status writer calls this: the RAG title carries the status, and closed packs must
    leave the collection. Best-effort; never raises."""
    if updated is None or not pack_rag_ingest_enabled():
        return None
    try:
        return ingest_packs_to_rag([AgentCodingPack.from_dict(updated)], output_dir=output_dir)
    except Exception as exc:  # the status change stands; the next emit re-syncs
        logger.warning("pack status RAG refresh failed for %s: %s", updated.get("id") or updated.get("work_item_id"), exc,
                       exc_info=True)
        return {"ingested": False, "error": str(exc)[:300]}


def ingest_packs_to_rag(packs: list[AgentCodingPack], *, output_dir: str | Path | None = None,
                        full: bool = False) -> dict[str, Any]:
    """Upsert slim pack summaries into the audit RAG collection for agent retrieval.

    Posted per repo, so each request carries ``repo:<name>`` in its tags (rag-ingest keeps
    tags, title and url per chunk, but drops other metadata). Closed packs (resolved, wontfix)
    are retired from the collection instead of re-sent, so retrieval surfaces open work. With
    ``full=True`` (``packs`` is every pack on disk), packs sent earlier that no longer exist are
    retired too. The record of what was sent is ``rag_ingested.json`` (scope ``packs``)."""
    from auditor.rag_client import post_documents, record_sent, recorded_ids, retire

    by_repo: dict[str, list[dict[str, Any]]] = {}
    closed: set[str] = set()
    # Two findings merged into one pack share its id; rag-ingest rejects a request that names a doc
    # twice (the whole repo's batch failed). The last one wins, as it did on disk.
    packs = list({p.work_item_id: p for p in packs}.values())
    for pack in packs:
        doc_id = f"agent-pack::{pack.work_item_id}"
        if (pack.status or DEFAULT_PACK_STATUS) not in ACTIVE_PACK_STATUSES:
            closed.add(doc_id)
            continue
        repo = (pack.repo or {}).get("name", "") or "ecosystem"
        sev = (pack.priority or {}).get("severity", "")
        title = (pack.narrative or {}).get("title", pack.work_item_id)
        by_repo.setdefault(repo, []).append({
            "id": doc_id,
            "title": f"{repo} · {title} [{sev} · {pack.status or DEFAULT_PACK_STATUS} · {pack.layer()}]",
            "url": (pack.repair or {}).get("pack_url") or "",
            "text": pack.to_rag_text(),
        })
    if not by_repo and not closed and not full:
        return {"ingested": False, "skipped": True, "count": 0}
    result: dict[str, Any] = {"ingested": True, "skipped": False, "count": 0, "retired": 0}
    sent: set[str] = set()
    for repo, docs in sorted(by_repo.items()):
        # each accepted batch is recorded as it lands, so a later failure can't orphan it
        r = post_documents(docs, tags=["kind:agent_coding_pack", f"repo:{repo}"],
                           on_sent=lambda batch: record_sent(output_dir, "packs", batch))
        result["count"] += r.get("count", 0)
        if not r.get("ingested"):
            return {**result, **{k: v for k, v in r.items() if k != "count"}, "ingested": False}
        sent |= {d["id"] for d in docs}
    gone = set(closed)
    if full:
        gone |= recorded_ids(output_dir, "packs") - sent
    # Closed packs may predate the record (sent before it existed), so they're deleted
    # whether or not it lists them; deleting an id that isn't there is harmless.
    d = retire(output_dir, "packs", gone)
    result["retired"] = d.get("count", 0)
    if not d.get("deleted"):
        result["retire_error"] = d.get("error")
    return result
