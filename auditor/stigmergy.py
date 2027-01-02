"""Stigmergic neighborhood field for specialist coding packs (Phase 3.1).

Exposes a zero-LLM, strictly read-only ``Environment (server-derived)`` neighborhood summary and
time-decayed evaporating pressure signal across pack bundles, individual pack briefs, work hand-offs,
and proactive pre-escalation routing:

1. **Active Neighbor Work:** Open unmerged ``dev`` PRs within 1 hop of the pack's :class:`BlastRadius`
   (direct file, enclosing symbol, symbol caller/callee, covering test, or non-hub 1-hop import).
   Surfaces only server-verified PR URLs/numbers, overlap kinds, and sanitized repo-relative file paths
   — never free-text PR titles or descriptions, eliminating prompt-injection vectors.
2. **Local Constraints & Proof Targets:** Proven deterministic class guards (``proof.status == "proven"``
   in ``pack-class-*.yaml``; unproven rules are never shown) and existing covering test files resolved
   from the repo's git mirror graph.
3. **Evaporating Pressure Signal:** Exponentially time-decayed friction score
   (``0.5 ** (age_days / half_life_days)``, default 7-day half-life) over server-recorded failed
   ``validate_patch`` attempts, claim-release / unverified stalls in ``status_history``, and same-file
   resolved-then-recurred packs (``recurrence_of`` in ``INDEX.json``). High pressure proactively raises
   non-trial ``LOW``/``MEDIUM`` packs one tier before burning additional low-tier retries, and naturally
   evaporates as old attempts age out.

Leaf-adjacent module: imports only leaf helpers (``blast_radius``, ``repo_paths``, ``textio``,
``untrusted``, ``yamlio``) so ``agent_pack``, ``work``, ``pack_loop``, and ``audit_api`` can all read it
without module cycles, and it never writes any file.
"""
from __future__ import annotations

import json
import math
import posixpath
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml

from auditor import blast_radius, repo_paths, untrusted, yamlio
from auditor.textio import read_text_lenient

DEFAULT_HALF_LIFE_DAYS = 7.0
ELEVATED_PRESSURE_THRESHOLD = 1.0
HIGH_PRESSURE_THRESHOLD = 1.75

FAILED_ATTEMPT_WEIGHT = 1.0
STALL_HISTORY_WEIGHT = 0.5
SELF_RECURRENCE_WEIGHT = 1.0
NEIGHBOR_RECURRENCE_WEIGHT = 0.75
MAX_RECURRENCE_PRESSURE = 2.0
MAX_STALL_EVENTS = 6

MAX_NEIGHBOR_PRS = 5
MAX_FILES_PER_PR = 4
MAX_COVERING_TESTS = 6
MAX_PROVEN_GUARDS = 8

PressureTier = Literal["low", "elevated", "high"]

_SAFE_PR_URL = re.compile(r"\Ahttps://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/(\d+)\Z")
_SAFE_REL_PATH = re.compile(r"\A[A-Za-z0-9._@+-]+(?:/[A-Za-z0-9._@+-]+)*\Z")
_SAFE_GUARD_TOKEN = re.compile(r"\A[A-Za-z0-9._,:-]+\Z")
_TERMINAL_PR_STATES = frozenset({"merged", "closed"})
_CLAIM_HELD_STATUSES = frozenset({"claimed", "in_progress"})


def _clean_safe_rel(repo: str, raw_path: Any) -> str:
    """Sanitize *raw_path* to a strict single-line repo-relative posix path, or ``""``."""
    text = str(raw_path or "").strip().replace("\\", "/")
    if not text or "\n" in text or "\r" in text:
        return ""
    rel = repo_paths.rel_path(repo, text).replace("\\", "/") if repo else text
    if not rel:
        return ""
    norm = posixpath.normpath(rel)
    if norm in ("", ".", "..") or norm.startswith(("/", "../")) or "/../" in f"/{norm}/":
        return ""
    if not _SAFE_REL_PATH.match(norm):
        return ""
    return norm


def _coerce_line(raw: Any) -> int:
    """Coerce *raw* pack line metadata (int, finite float, ``'42'``, ``'42-50'``, ``'L42'``) to an int >= 0."""
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, float):
        return max(0, int(raw)) if math.isfinite(raw) else 0
    m = re.match(r"\D*(\d+)", str(raw))
    return int(m.group(1)) if m is not None else 0


def _validate_half_life(half_life_days: float) -> None:
    if isinstance(half_life_days, bool) or half_life_days <= 0 or not math.isfinite(half_life_days):
        raise ValueError(f"half_life_days must be finite and > 0, got {half_life_days!r}")


def decay_weight(
    event_at: datetime | str | None,
    *,
    now: datetime,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> float:
    """Exponential decay factor ``0.5 ** (age_days / half_life_days)`` in ``(0.0, 1.0]``.

    Undated legacy events receive one half-life (``0.5``) so they neither dominate forever nor vanish.
    """
    _validate_half_life(half_life_days)
    dt: datetime | None = None
    if isinstance(event_at, datetime):
        dt = event_at
    elif isinstance(event_at, str) and (text := event_at.strip()):
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            dt = None
    if dt is None:
        return 0.5
    dt_utc = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    now_utc = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
    age_days = max(0.0, (now_utc - dt_utc).total_seconds() / 86_400.0)
    return float(0.5 ** (age_days / half_life_days))


def classify_pressure_tier(score: float) -> PressureTier:
    if score >= HIGH_PRESSURE_THRESHOLD:
        return "high"
    if score >= ELEVATED_PRESSURE_THRESHOLD:
        return "elevated"
    return "low"


@dataclass(frozen=True)
class NeighborPr:
    """Server-verified open unmerged ``dev`` PR overlapping a pack's 1-hop blast radius."""

    pr_url: str
    pr_number: int
    overlap: str
    files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "pr_url": self.pr_url,
            "pr_number": self.pr_number,
            "overlap": self.overlap,
            "files": list(self.files),
        }


@dataclass(frozen=True)
class ProvenGuard:
    """A proven deterministic class guard (``proof.status == 'proven'``)."""

    class_id: str
    rule: str
    repo_proven: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "class_id": self.class_id,
            "rule": self.rule,
            "repo_proven": self.repo_proven,
        }


@dataclass(frozen=True)
class PressureSignal:
    """Time-decayed evaporating friction signal for a pack and its file neighborhood."""

    score: float = 0.0
    tier: PressureTier = "low"
    failed_attempts: int = 0
    decayed_failures: float = 0.0
    stall_events: int = 0
    decayed_stalls: float = 0.0
    same_file_recurrences: int = 0
    decayed_recurrences: float = 0.0
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS

    @property
    def pre_escalate(self) -> bool:
        """Whether evaporating pressure warrants proactive tier-up pre-escalation."""
        return self.tier == "high"

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": round(self.score, 3),
            "tier": self.tier,
            "pre_escalate": self.pre_escalate,
            "failed_attempts": self.failed_attempts,
            "decayed_failures": round(self.decayed_failures, 3),
            "stall_events": self.stall_events,
            "decayed_stalls": round(self.decayed_stalls, 3),
            "same_file_recurrences": self.same_file_recurrences,
            "decayed_recurrences": round(self.decayed_recurrences, 3),
            "half_life_days": self.half_life_days,
        }


@dataclass(frozen=True)
class PackEnvironment:
    """Server-derived stigmergic neighborhood summary for one specialist pack."""

    pack_id: str
    repo: str
    file_path: str
    active_neighbors: tuple[NeighborPr, ...] = ()
    proven_guards: tuple[ProvenGuard, ...] = ()
    covering_tests: tuple[str, ...] = ()
    pressure: PressureSignal = PressureSignal()

    @property
    def has_signals(self) -> bool:
        return bool(
            self.active_neighbors
            or self.proven_guards
            or self.covering_tests
            or self.pressure.score > 0.0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_neighbors": [n.to_dict() for n in self.active_neighbors],
            "proven_guards": [g.to_dict() for g in self.proven_guards],
            "covering_tests": list(self.covering_tests),
            "pressure": self.pressure.to_dict(),
        }

    def brief_section(self, *, compact: bool = False) -> str:
        """Render the ``## Environment (server-derived)`` markdown section (``""`` when empty)."""
        if not self.has_signals:
            return ""
        if compact:
            parts: list[str] = []
            if self.active_neighbors:
                prs = ", ".join(f"#{n.pr_number} ({n.overlap.split(':', 1)[0]})" for n in self.active_neighbors)
                parts.append(f"neighbor PRs: {prs}")
            if self.proven_guards:
                guards = ", ".join(f"{g.class_id} [{g.rule}]" for g in self.proven_guards[:4])
                parts.append(f"proven guards: {guards}")
            if self.pressure.score > 0.0:
                parts.append(f"pressure: {self.pressure.tier} ({self.pressure.score:.2f})")
            line = "Environment: " + "; ".join(parts) if parts else ""
            if self.covering_tests:
                tests_block = untrusted.block("covering_tests: " + ", ".join(self.covering_tests[:3]))
                return (f"{line}\n{tests_block}" if line else tests_block)
            return line

        lines = ["", "## Environment (server-derived)"]
        if self.active_neighbors:
            for n in self.active_neighbors:
                kind = n.overlap.split(":", 1)[0]
                lines.append(f"- **Active neighbor PR:** #{n.pr_number} ({n.pr_url}) — overlap `{kind}`")
        if self.proven_guards:
            rendered_guards = ", ".join(
                f"`{g.class_id}` ({g.rule}{', proven here' if g.repo_proven else ', suite ruff'})"
                for g in self.proven_guards
            )
            lines.append(f"- **Proven guards active:** {rendered_guards}")
        if self.pressure.score > 0.0:
            p = self.pressure
            detail = (
                f"failed_attempts={p.failed_attempts}, stalls={p.stall_events}, "
                f"same_file_recurrences={p.same_file_recurrences}, half_life={p.half_life_days:g}d"
            )
            lines.append(f"- **Friction pressure:** `{p.tier}` (score `{p.score:.2f}`; {detail})")
        path_rows: list[str] = []
        for n in self.active_neighbors:
            if n.files:
                path_rows.append(f"neighbor_pr #{n.pr_number} files: {', '.join(n.files)}")
        if self.covering_tests:
            path_rows.append(f"covering_tests: {', '.join(self.covering_tests)}")
        if path_rows:
            lines.append(untrusted.block("\n".join(path_rows)))
        return "\n".join(lines)


def _pack_yaml_path(output_dir: Path, pack_id: str) -> Path | None:
    """Resolve ``agent_packs/<id>.yaml`` without importing ``agent_pack`` or using SHA-1."""
    if not pack_id:
        return None
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "-", pack_id).strip("-")[:120]
    packs_dir = output_dir / "agent_packs"
    if safe and safe == pack_id:
        return packs_dir / f"{safe}.yaml"
    for entry in _load_index_entries(output_dir):
        if str(entry.get("id") or "") == pack_id and entry.get("path"):
            rel = str(entry["path"]).strip()
            cand = (output_dir / rel).resolve()
            if cand.parent == packs_dir.resolve():
                return cand
    return None


def _read_pack_dict(output_dir: Path, pack_id: str) -> dict[str, Any]:
    path = _pack_yaml_path(output_dir, pack_id)
    if path is None or not path.is_file():
        return {}
    try:
        loaded = yamlio.safe_load(read_text_lenient(path))
    except (OSError, yaml.YAMLError):
        return {}
    return dict(loaded) if isinstance(loaded, Mapping) else {}


def _load_index_entries(output_dir: Path) -> list[dict[str, Any]]:
    """INDEX.json's packs, shared by every caller until the file changes: read them, never change them."""
    idx_path = output_dir / "agent_packs" / "INDEX.json"
    return blast_radius.kept_for_files("index", [idx_path], lambda: _read_index_entries(idx_path))


def _read_index_entries(idx_path: Path) -> list[dict[str, Any]]:
    if not idx_path.is_file():
        return []
    try:
        raw = json.loads(read_text_lenient(idx_path))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, Mapping):
        return []
    packs = raw.get("packs")
    return [dict(e) for e in packs if isinstance(e, Mapping)] if isinstance(packs, list) else []


def load_proven_guards(output_dir: str | Path, repo: str, *, is_python: bool = True) -> tuple[ProvenGuard, ...]:
    """Return proven class guards applicable to *repo* (never unproven or failed guards).

    - Any guard proven directly on *repo* (ruff rule or repo proof test) is included.
    - When *is_python* is True, proven ``ruff`` class-guard selections from any suite repo are also
      included because ``auditor.guard_hook`` enforces them across Python edits suite-wide.
    """
    packs_dir = Path(output_dir) / "agent_packs"
    if not packs_dir.is_dir():
        return ()
    found: dict[tuple[str, str], ProvenGuard] = {}
    for yaml_path in sorted(packs_dir.glob("pack-class-*.yaml")):
        try:
            data = yamlio.safe_load(read_text_lenient(yaml_path))
        except (OSError, yaml.YAMLError):
            continue
        if not isinstance(data, Mapping):
            continue
        gov = data.get("governance")
        if not isinstance(gov, Mapping):
            continue
        fc = gov.get("finding_class")
        cls_id = str((fc.get("id") if isinstance(fc, Mapping) else "") or yaml_path.stem.removeprefix("pack-class-")).strip()
        if not cls_id or not _SAFE_GUARD_TOKEN.match(cls_id):
            continue
        guards_by_repo = gov.get("class_guard")
        if not isinstance(guards_by_repo, Mapping):
            continue
        for guard_repo, rec in sorted(guards_by_repo.items()):
            if not isinstance(rec, Mapping):
                continue
            proof = rec.get("proof")
            if not isinstance(proof, Mapping) or proof.get("status") != "proven":
                continue
            repo_match = str(guard_repo) == repo
            rule_obj = rec.get("rule")
            rule_desc = ""
            if isinstance(rule_obj, Mapping) and rule_obj.get("tool") == "ruff" and isinstance(rule_obj.get("select"), list):
                codes = [str(c).strip() for c in rule_obj["select"] if str(c).strip() and _SAFE_GUARD_TOKEN.match(str(c).strip())]
                if codes:
                    rule_desc = "ruff:" + ",".join(sorted(codes))
            if repo_match:
                label = rule_desc or "proof_test"
                key = (cls_id, label)
                found[key] = ProvenGuard(class_id=cls_id, rule=label, repo_proven=True)
            elif is_python and rule_desc:
                key = (cls_id, rule_desc)
                if key not in found:
                    found[key] = ProvenGuard(class_id=cls_id, rule=rule_desc, repo_proven=False)
    ordered = sorted(found.values(), key=lambda g: (not g.repo_proven, g.class_id, g.rule))
    return tuple(ordered[:MAX_PROVEN_GUARDS])


def _count_history_stalls(
    status_history: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    half_life_days: float,
) -> tuple[int, float]:
    """Count server-recorded stalls in ``status_history`` (claim releases back to ``open`` or ``unverified`` stops)."""
    events: list[str | None] = []
    prev_status = ""
    for entry in status_history:
        st = str(entry.get("status") or "").strip().lower()
        if not st:
            continue
        if (st == "open" and prev_status in _CLAIM_HELD_STATUSES) or (st == "unverified" and prev_status != "unverified"):
            at_raw = entry.get("at")
            events.append(at_raw if isinstance(at_raw, str) else None)
        prev_status = st
    capped = events[-MAX_STALL_EVENTS:]
    decayed = sum(STALL_HISTORY_WEIGHT * decay_weight(ts, now=now, half_life_days=half_life_days) for ts in capped)
    return len(capped), decayed


def compute_pressure(
    *,
    pack_id: str,
    repo: str,
    file_path: str,
    pack_data: Mapping[str, Any] | None,
    index_entries: Sequence[Mapping[str, Any]],
    now: datetime | None = None,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> PressureSignal:
    """Compute the deterministic time-decayed :class:`PressureSignal` for *pack_id*."""
    _validate_half_life(half_life_days)
    ref_now = now or datetime.now(UTC)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=UTC)
    rel_target = _clean_safe_rel(repo, file_path)
    data = pack_data or {}

    # 1. Failed validate_patch attempts recorded on the pack
    ver = data.get("verification")
    raw_attempts = ver.get("attempts") if isinstance(ver, Mapping) else None
    attempts = [a for a in raw_attempts if isinstance(a, Mapping)] if isinstance(raw_attempts, list) else []
    failed = [a for a in attempts if str(a.get("outcome") or "").strip().lower() != "resolved"]
    decayed_failures = sum(
        FAILED_ATTEMPT_WEIGHT * decay_weight(a.get("at") or a.get("timestamp"), now=ref_now, half_life_days=half_life_days)
        for a in failed
    )

    # 2. Server-recorded stalls (claim releases & unverified stops) in status_history
    raw_hist = data.get("status_history")
    hist = [h for h in raw_hist if isinstance(h, Mapping)] if isinstance(raw_hist, list) else []
    stall_count, decayed_stalls = _count_history_stalls(hist, now=ref_now, half_life_days=half_life_days)

    # 3. Same-file resolved-then-recurred density (from INDEX.json + pack governance)
    gov = data.get("governance")
    self_rec = str(gov.get("recurrence_of") or "").strip() if isinstance(gov, Mapping) else ""
    self_detected: Any = (data.get("provenance") or {}).get("detected_at") if isinstance(data.get("provenance"), Mapping) else None

    recurrence_count = 0
    raw_rec_pressure = 0.0
    seen_rec_ids: set[str] = set()

    if self_rec:
        recurrence_count += 1
        seen_rec_ids.add(pack_id)
        raw_rec_pressure += SELF_RECURRENCE_WEIGHT * decay_weight(
            self_detected, now=ref_now, half_life_days=half_life_days
        )

    for entry in index_entries:
        eid = str(entry.get("id") or "").strip()
        if not eid or str(entry.get("repo") or "") != repo:
            continue
        rec_of = str(entry.get("recurrence_of") or "").strip()
        if not rec_of:
            continue
        if eid == pack_id:
            if eid not in seen_rec_ids:
                recurrence_count += 1
                seen_rec_ids.add(eid)
                raw_rec_pressure += SELF_RECURRENCE_WEIGHT * decay_weight(
                    entry.get("detected_at"), now=ref_now, half_life_days=half_life_days
                )
            continue
        if rel_target and _clean_safe_rel(repo, entry.get("file_path")) == rel_target and eid not in seen_rec_ids:
            recurrence_count += 1
            seen_rec_ids.add(eid)
            raw_rec_pressure += NEIGHBOR_RECURRENCE_WEIGHT * decay_weight(
                entry.get("detected_at"), now=ref_now, half_life_days=half_life_days
            )

    decayed_recurrences = min(MAX_RECURRENCE_PRESSURE, raw_rec_pressure)
    total = round(decayed_failures + decayed_stalls + decayed_recurrences, 6)
    return PressureSignal(
        score=total,
        tier=classify_pressure_tier(total),
        failed_attempts=len(failed),
        decayed_failures=decayed_failures,
        stall_events=stall_count,
        decayed_stalls=decayed_stalls,
        same_file_recurrences=recurrence_count,
        decayed_recurrences=decayed_recurrences,
        half_life_days=half_life_days,
    )


class StigmergyField:
    """Cached read-only stigmergic environment evaluator for one ``output_dir`` snapshot."""

    def __init__(
        self,
        output_dir: str | Path,
        *,
        mirrors: Mapping[str, str | Path] | None = None,
        tracker: blast_radius.BlastRadiusTracker | None = None,
        now: datetime | None = None,
        half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    ) -> None:
        _validate_half_life(half_life_days)
        self.output_dir = Path(output_dir)
        self._explicit_mirrors = mirrors is not None
        if mirrors is not None:
            resolved_mirrors: dict[str, Path] = {k: Path(v) for k, v in mirrors.items()}
        else:
            try:
                resolved_mirrors = dict(repo_paths.mirror_paths())
            except (OSError, ValueError):
                resolved_mirrors = {}
        self.mirrors = resolved_mirrors
        self.tracker = tracker or blast_radius.BlastRadiusTracker(self.output_dir, mirror_dirs=self.mirrors)
        self.now = (now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)) if now is not None else datetime.now(UTC)
        self.half_life_days = half_life_days
        self._index_entries: list[dict[str, Any]] | None = None
        self._guards_cache: dict[tuple[str, bool], tuple[ProvenGuard, ...]] = {}
        self._fallback_prs_cache: dict[str, list[blast_radius.OpenPrEntry]] = {}

    def _mirror_usable_for(self, repo: str, *, raw_file_path: str = "", repo_path_hint: str = "") -> Path | None:
        """Return the git mirror for *repo* only when explicitly configured or backed by the pack's own path.

        Prevents synthetic unit-test packs (where ``repo.path == ''`` and ``file_path`` is a bare relative stub)
        from leaking host ``~/mirrors/<repo>`` state into hermetic ``tmp_path`` tests.
        """
        if self._explicit_mirrors:
            cand = self.mirrors.get(repo)
            return cand if cand is not None and cand.is_dir() else None
        if repo_path_hint:
            hint = Path(repo_path_hint)
            if hint.is_dir() and (hint / ".git").exists():
                self.mirrors[repo] = hint
                self.tracker.register_mirror(repo, hint)
                return hint
            cand = self.mirrors.get(repo)
            return cand if cand is not None and cand.is_dir() else None
        cand = self.mirrors.get(repo)
        if cand is not None and cand.is_dir() and raw_file_path.startswith("/"):
            try:
                if Path(raw_file_path).is_relative_to(cand):
                    return cand
            except OSError:
                return None
        return None

    def _entries(self) -> list[dict[str, Any]]:
        if self._index_entries is None:
            self._index_entries = _load_index_entries(self.output_dir)
        return self._index_entries

    def _open_prs(self, repo: str, *, use_mirror: bool = False) -> list[blast_radius.OpenPrEntry]:
        """Mirror-verified open PRs when *use_mirror* is True, falling back to local file-level PR records otherwise."""
        if use_mirror:
            return self.tracker.open_prs_for_repo(repo)
        if repo in self._fallback_prs_cache:
            return self._fallback_prs_cache[repo]

        terminal_urls: set[str] = set()
        esc_path = self.output_dir / "pack_escalations.json"
        if esc_path.is_file():
            try:
                esc_raw = json.loads(read_text_lenient(esc_path))
            except (OSError, ValueError):
                esc_raw = {}
            if isinstance(esc_raw, Mapping) and isinstance(esc_raw.get("packs"), Mapping):
                for esc_item in esc_raw["packs"].values():
                    if isinstance(esc_item, Mapping) and esc_item.get("closed_pr_url"):
                        terminal_urls.add(str(esc_item["closed_pr_url"]).strip())

        pack_file_map: dict[str, str] = {}
        by_url: dict[str, tuple[set[str], set[str]]] = {}
        for entry in self._entries():
            if str(entry.get("repo") or "") != repo:
                continue
            pid = str(entry.get("id") or "").strip()
            fp = _clean_safe_rel(repo, entry.get("file_path"))
            if pid and fp:
                pack_file_map[pid] = fp
            url = str(entry.get("draft_pr_url") or "").strip()
            st = str(entry.get("status") or "").strip()
            if url and url not in terminal_urls and st in _CLAIM_HELD_STATUSES and _SAFE_PR_URL.match(url):
                pids, files = by_url.setdefault(url, (set(), set()))
                if pid:
                    pids.add(pid)
                if fp:
                    files.add(fp)

        prs_path = self.output_dir / "pack_loop" / "prs.json"
        if prs_path.is_file():
            try:
                prs_data = json.loads(read_text_lenient(prs_path))
            except (OSError, ValueError):
                prs_data = {}
            if isinstance(prs_data, Mapping):
                for url_raw, info in prs_data.items():
                    if not isinstance(info, Mapping):
                        continue
                    url = str(url_raw).strip()
                    st = str(info.get("state") or "").strip().lower()
                    if st in _TERMINAL_PR_STATES:
                        terminal_urls.add(url)
                        by_url.pop(url, None)
                        continue
                    if str(info.get("repo") or "") != repo or url in terminal_urls or not _SAFE_PR_URL.match(url):
                        continue
                    pids, files = by_url.setdefault(url, (set(), set()))
                    for raw_pid in (info.get("pack_id"), *(info.get("pack_ids") or ())):
                        pid = str(raw_pid or "").strip()
                        if pid:
                            pids.add(pid)
                            if pid in pack_file_map:
                                files.add(pack_file_map[pid])
                    for raw_f in info.get("files") or ():
                        if clean_f := _clean_safe_rel(repo, raw_f):
                            files.add(clean_f)

        intel_path = self.output_dir / "pr_intel.json"
        if intel_path.is_file():
            try:
                intel_data = json.loads(read_text_lenient(intel_path))
            except (OSError, ValueError):
                intel_data = {}
            if isinstance(intel_data, Mapping) and isinstance(intel_data.get("prs"), list):
                for item in intel_data["prs"]:
                    if not isinstance(item, Mapping):
                        continue
                    if str(item.get("base") or item.get("baseRefName") or "dev") != "dev":
                        continue
                    if str(item.get("state") or "open").strip().lower() in _TERMINAL_PR_STATES:
                        continue
                    raw_repo = str(item.get("repo") or "")
                    item_repo = raw_repo.rsplit("/", 1)[-1] if "/" in raw_repo else raw_repo
                    url = str(item.get("url") or "").strip()
                    if item_repo != repo or url in terminal_urls or not _SAFE_PR_URL.match(url):
                        continue
                    pids, files = by_url.setdefault(url, (set(), set()))
                    for raw_f in item.get("files") or ():
                        if clean_f := _clean_safe_rel(repo, raw_f):
                            files.add(clean_f)

        out: list[blast_radius.OpenPrEntry] = []
        for url, (pids, files) in sorted(by_url.items()):
            if not files:
                continue
            out.append(
                blast_radius.OpenPrEntry(
                    key=url,
                    repo=repo,
                    pack_ids=frozenset(pids),
                    blast_radius=blast_radius.BlastRadius.for_files(repo, files),
                )
            )
        self._fallback_prs_cache[repo] = out
        return out

    def for_pack(
        self,
        pack_id: str,
        *,
        repo: str = "",
        file_path: str = "",
        line: int = 0,
        pack_data: Mapping[str, Any] | None = None,
    ) -> PackEnvironment:
        """Compute the read-only :class:`PackEnvironment` for *pack_id*."""
        data = dict(pack_data) if isinstance(pack_data, Mapping) else _read_pack_dict(self.output_dir, pack_id)
        raw_repo = data.get("repo")
        repo_obj: Mapping[str, Any] = raw_repo if isinstance(raw_repo, Mapping) else {}
        repo_name = str(repo or repo_obj.get("name") or "").strip()
        repo_path_hint = str(repo_obj.get("path") or "").strip()
        raw_loc = data.get("location")
        loc: Mapping[str, Any] = raw_loc if isinstance(raw_loc, Mapping) else {}
        raw_fp = file_path or str(loc.get("file_path") or "")
        rel_fp = _clean_safe_rel(repo_name, raw_fp)
        ln = _coerce_line(line if line else loc.get("line"))

        mirror = self._mirror_usable_for(repo_name, raw_file_path=raw_fp, repo_path_hint=repo_path_hint) if repo_name else None
        use_mirror = mirror is not None
        if repo_name and rel_fp and use_mirror:
            pack_br = self.tracker.for_pack(repo_name, rel_fp, ln)
        elif repo_name and rel_fp:
            pack_br = blast_radius.BlastRadius.for_files(repo_name, (rel_fp,))
        else:
            pack_br = blast_radius.BlastRadius.empty(repo_name)

        neighbors: list[NeighborPr] = []
        if repo_name and pack_br.direct_files:
            for pr_entry in self._open_prs(repo_name, use_mirror=use_mirror):
                if pack_id and pack_id in pr_entry.pack_ids:
                    continue
                m = _SAFE_PR_URL.match(pr_entry.key)
                if m is None:
                    continue
                overlap = blast_radius.overlaps_open_pr(pack_br, pr_entry.blast_radius)
                if not overlap:
                    continue
                safe_files = tuple(
                    sorted(f for f in pr_entry.blast_radius.direct_files if _clean_safe_rel(repo_name, f))[:MAX_FILES_PER_PR]
                )
                neighbors.append(
                    NeighborPr(
                        pr_url=pr_entry.key,
                        pr_number=int(m.group(1)),
                        overlap=overlap,
                        files=safe_files,
                    )
                )
        neighbors.sort(key=lambda n: (n.pr_number, n.pr_url))

        is_py = not rel_fp or rel_fp.endswith(".py")
        guard_key = (repo_name, is_py)
        if guard_key not in self._guards_cache:
            self._guards_cache[guard_key] = load_proven_guards(self.output_dir, repo_name, is_python=is_py) if repo_name else ()
        guards = self._guards_cache[guard_key]

        covering = tuple(
            sorted(t for t in pack_br.covering_tests if _clean_safe_rel(repo_name, t) and t != rel_fp)[:MAX_COVERING_TESTS]
        )

        pressure = compute_pressure(
            pack_id=pack_id,
            repo=repo_name,
            file_path=rel_fp,
            pack_data=data,
            index_entries=self._entries(),
            now=self.now,
            half_life_days=self.half_life_days,
        )

        return PackEnvironment(
            pack_id=pack_id,
            repo=repo_name,
            file_path=rel_fp,
            active_neighbors=tuple(neighbors[:MAX_NEIGHBOR_PRS]),
            proven_guards=guards,
            covering_tests=covering,
            pressure=pressure,
        )


def pack_pressure(
    output_dir: str | Path,
    pack_id: str,
    *,
    repo: str = "",
    file_path: str = "",
    now: datetime | None = None,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> PressureSignal:
    """Fast pressure-only lookup for routing/pre-escalation (no git mirror traversal)."""
    out = Path(output_dir)
    data = _read_pack_dict(out, pack_id)
    raw_repo = data.get("repo")
    repo_obj: Mapping[str, Any] = raw_repo if isinstance(raw_repo, Mapping) else {}
    repo_name = str(repo or repo_obj.get("name") or "").strip()
    raw_loc = data.get("location")
    loc: Mapping[str, Any] = raw_loc if isinstance(raw_loc, Mapping) else {}
    raw_fp = file_path or str(loc.get("file_path") or "")
    return compute_pressure(
        pack_id=pack_id,
        repo=repo_name,
        file_path=raw_fp,
        pack_data=data,
        index_entries=_load_index_entries(out),
        now=now,
        half_life_days=half_life_days,
    )


def brief_section(
    output_dir: str | Path,
    pack_data: Mapping[str, Any],
    *,
    mirrors: Mapping[str, str | Path] | None = None,
    now: datetime | None = None,
) -> str:
    """Render ``## Environment (server-derived)`` for ``GET /audit/packs/<id>/brief`` (``""`` for world_model or empty)."""
    if str(pack_data.get("kind") or "") == "world_model":
        return ""
    pid = str(pack_data.get("work_item_id") or pack_data.get("id") or "").strip()
    field = StigmergyField(output_dir, mirrors=mirrors, now=now)
    return field.for_pack(pid, pack_data=pack_data).brief_section()


def handoff_lines(
    output_dir: str | Path,
    repo: str,
    entries: Iterable[Mapping[str, Any]],
    *,
    mirrors: Mapping[str, str | Path] | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Render a compact ``Environment (server-derived):`` block for ``work._handoff`` (``[]`` when nothing active)."""
    pack_entries = list(entries)
    if not pack_entries or not repo:
        return []
    field = StigmergyField(output_dir, mirrors=mirrors, now=now)
    envs = [
        field.for_pack(
            str(e.get("id") or ""),
            repo=repo,
            file_path=str(e.get("file_path") or ""),
            line=_coerce_line(e.get("line")),
        )
        for e in pack_entries
    ]
    neighbors_by_num: dict[int, NeighborPr] = {}
    guards_by_key: dict[tuple[str, str], ProvenGuard] = {}
    covering_tests: set[str] = set()
    elevated_packs: list[str] = []

    for env in envs:
        for n in env.active_neighbors:
            neighbors_by_num.setdefault(n.pr_number, n)
        for g in env.proven_guards:
            guards_by_key.setdefault((g.class_id, g.rule), g)
        covering_tests.update(env.covering_tests)
        if env.pressure.tier in ("elevated", "high"):
            elevated_packs.append(f"{env.pack_id} ({env.pressure.tier}, {env.pressure.score:.2f})")

    if not (neighbors_by_num or guards_by_key or covering_tests or elevated_packs):
        return []

    lines = ["", "Environment (server-derived):"]
    if neighbors_by_num:
        prs_str = ", ".join(
            f"#{n.pr_number} ({n.pr_url}, {n.overlap.split(':', 1)[0]})"
            for _, n in sorted(neighbors_by_num.items())[:MAX_NEIGHBOR_PRS]
        )
        lines.append(f"- Active neighbor PRs on {repo} dev: {prs_str}")
    if guards_by_key:
        g_str = ", ".join(f"{g.class_id} [{g.rule}]" for _, g in sorted(guards_by_key.items())[:MAX_PROVEN_GUARDS])
        lines.append(f"- Proven guards enforced on edits: {g_str}")
    if elevated_packs:
        lines.append(f"- Elevated friction pressure: {', '.join(elevated_packs[:6])}")
    if covering_tests:
        lines.append(untrusted.block("Covering test files: " + ", ".join(sorted(covering_tests)[:MAX_COVERING_TESTS])))
    return lines
