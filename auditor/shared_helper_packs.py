"""Distiller specialist coding packs from ``shared_helpers`` scan copies (#2330, Epic #2259).

Turns unexempted local helper copies reported by :mod:`auditor.shared_helpers` (``reports/shared_helpers.json``)
into deterministic ``cortex_dedupe`` specialist packs, grouped by ``(repo, file_path, rule)`` so one PR cleanly
replaces every duplicated helper of a rule in a given file.

Design notes
------------
* **Clean ``validate_patch`` evidence.** Packs carry ``kind="cortex_dedupe"``,
  ``narrative.finding_type="cortex_copy"``, and ``governance.finding_class={"id": "cortex_copy", ...}`` so
  :func:`auditor.evidence.needs_repro` is ``False`` (a deduplication refactor has no failing-on-dev bug to show).
  One resolves when the tests pass and the rule that reported the copy no longer finds it with the patch
  (:func:`auditor.shared_helpers.judge`), and :func:`auditor.lifecycle_cost.classify_task_type`
  / :func:`auditor.task_routing.classify_task_type` / :func:`auditor.rankings.classify_task_type` all route
  them to ``"cortex_dedupe"`` (``LOW`` tier).
* **No collision with human-approved extraction packs.** Keeping ``kind="cortex_dedupe"`` separate from
  ``kind="extraction"`` avoids :func:`auditor.extraction.sync_packs` closing unapproved open packs and avoids
  ``validate_patch`` forcing ``in_progress`` instead of ``resolved``.
* **Lifecycle preservation & safety.** Existing ``claimed``, ``in_progress``, ``unverified``, ``resolved``,
  ``wontfix`` statuses, ``status_history``, ``attempts``, ``evidence``, and ``draft_pr_url`` survive re-emits.
  When a repo is scanned (``scanned=True``) and a previously reported file's copies are gone on ``dev``, open
  packs become ``obsolete`` while active/closed history is preserved. A ``resolved`` pack whose copy is still
  reported reopens only once its fix had its chance on ``dev``: the scan read a merged PR that names the pack, or the
  pack loop's PR for it was closed unmerged. While a PR may still be open it stays resolved, or a second agent would
  be paid for the same fix; the result's ``still_reported`` and the log say why (``_reopens``). One a person
  resolved by override stays. Unscanned repos (``scanned=False``)
  never mark existing packs obsolete. All repo-derived text in briefs is fenced via :mod:`auditor.untrusted`
  (through :meth:`auditor.agent_pack.AgentCodingPack.to_brief_md`).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from argus_cortex.fs import PathRefused, safe_join

from auditor import agent_pack, person_close, shared_helpers, yamlio
from auditor.contracts import utc_now_iso
from auditor.textio import read_text_lenient
from auditor.validator import suggest_test_commands

logger = logging.getLogger(__name__)

KIND = "cortex_dedupe"
FINDING_CLASS = "cortex_copy"
SOURCE = "shared_helpers"
SKIP_REPOS: frozenset[str] = frozenset({"argus-cortex"})
ACTIVE_HELD: frozenset[str] = frozenset({"claimed", "in_progress", "unverified"})
DEFAULT_SEVERITY = "LOW"
DEFAULT_SCORE = 0.3

REGISTRY = shared_helpers.REGISTRY
REPORT_NAME = shared_helpers.REPORT_NAME


def _safe_repo_slug(repo: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (repo or "repo").lower()).strip("-")[:32] or "repo"


def _normalize_rel_path(raw: str) -> str:
    path = str(raw or "").strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def _parse_copy_loc(raw: Any) -> tuple[str, int] | None:
    """Parse ``"path/to/file.py:42"`` (or ``"path/to/file.py"``) into a safe repo-relative ``(path, line)``."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or "\x00" in text:
        return None
    line = 0
    path_part = text
    if ":" in text:
        head, tail = text.rsplit(":", 1)
        if tail.isdigit():
            path_part = head
            line = int(tail)
    rel = _normalize_rel_path(path_part)
    if not rel or rel.startswith("/"):
        return None
    parts = PurePosixPath(rel).parts
    if not parts or ".." in parts:
        return None
    return rel, max(0, line)


def pack_id(repo: str, rule: str, file_path: str) -> str:
    """Deterministic specialist pack id ``pack-<safe_repo>-<10hex>`` for ``(repo, rule, file_path)``."""
    norm_path = _normalize_rel_path(file_path)
    key = f"shared_helper:{repo}:{rule}:{norm_path}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]
    return f"pack-{_safe_repo_slug(repo)}-{digest}"


def load_registry(path: str | Path = REGISTRY) -> dict[str, dict[str, Any]]:
    """Load ``config/shared_helpers.yaml`` via :func:`auditor.yamlio.safe_load`."""
    p = Path(path)
    data = yamlio.safe_load(read_text_lenient(p)) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{p}: top level must be a mapping")
    rules = data.get("rules")
    if not isinstance(rules, dict) or not rules:
        raise ValueError(f"{p}: needs a non-empty `rules` mapping")
    out: dict[str, dict[str, Any]] = {}
    for rule, entry in rules.items():
        if entry is not None and not isinstance(entry, dict):
            raise ValueError(f"{p}: rule {rule} needs a mapping")
        helpers = (entry or {}).get("helpers")
        if not isinstance(helpers, list) or not helpers or not all(isinstance(h, str) for h in helpers):
            raise ValueError(f"{p}: rule {rule} needs a list of helpers")
        out[str(rule)] = {"since": str((entry or {}).get("since") or ""), "helpers": list(helpers)}
    return out


def load_report(output_dir: str | Path, *, report_path: str | Path | None = None) -> dict[str, Any] | None:
    """Load ``<output_dir>/shared_helpers.json`` leniently; return ``None`` if absent or unreadable."""
    if report_path is not None:
        path = Path(report_path)
    else:
        try:
            path = safe_join(Path(output_dir), REPORT_NAME, label="shared helpers report")
        except PathRefused as exc:
            logger.warning("shared helper packs: refused report path: %s", exc)
            return None
    if not path.is_file():
        return None
    try:
        data = json.loads(read_text_lenient(path))
    except (OSError, ValueError) as exc:
        logger.warning("shared helper packs: unreadable report %s: %s", path, exc)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("rules"), dict):
        logger.warning("shared helper packs: malformed report %s (missing rules mapping)", path)
        return None
    return data


def _format_lines(lines: Sequence[int]) -> str:
    pos = [ln for ln in lines if ln > 0]
    if not pos:
        return "unspecified line"
    if len(pos) == 1:
        return f"line {pos[0]}"
    return "lines " + ", ".join(str(ln) for ln in pos)


def build_pack(
    *,
    repo: str,
    rule: str,
    file_path: str,
    lines: Sequence[int],
    helpers: Sequence[str],
    since: str = "",
    pin: str | None = None,
    reaches: bool = False,
    exempt_count: int = 0,
    repo_path: str | Path = "",
    public_base_url: str = "",
    run_id: str = "",
) -> agent_pack.AgentCodingPack:
    """Build a ``cortex_dedupe`` specialist :class:`AgentCodingPack` for one ``(repo, file_path, rule)`` group."""
    norm_path = _normalize_rel_path(file_path)
    dedup_lines = sorted({max(0, int(ln)) for ln in lines})
    pos_lines = [ln for ln in dedup_lines if ln > 0]
    primary_line = pos_lines[0] if pos_lines else 0
    copy_locs = [f"{norm_path}:{ln}" if ln else norm_path for ln in (pos_lines or [0])]
    helper_list = [str(h) for h in helpers if str(h).strip()]
    pid = pack_id(repo, rule, norm_path)

    count = len(copy_locs)
    noun = "copy" if count == 1 else "copies"
    count_prefix = "" if count == 1 else f"{count} "
    title = f"Replace {count_prefix}local {rule} helper {noun} in {norm_path}"

    since_clause = f"argus-cortex >= {since}" if since else "argus-cortex"
    helper_bullets = [f"- `{h}`" for h in helper_list] or ["- (see `config/shared_helpers.yaml`)"]
    helper_inline = ", ".join(f"`{h}`" for h in helper_list[:4])
    if len(helper_list) > 4:
        helper_inline += f", and {len(helper_list) - 4} more"
    if not helper_inline:
        helper_inline = "canonical `argus_cortex` helper(s)"

    if reaches:
        pin_note = (
            f"Suite-rules pin status: `suite-rules.yml@{pin}` already carries `{rule}` (`reaches=true`), "
            "so CI enforces this rule."
        )
        pin_short = f"`suite-rules.yml@{pin}` already carries `{rule}`."
    else:
        pin_label = f"`{pin}`" if pin else "none configured"
        pin_note = (
            f"Suite-rules pin status: `suite-rules.yml` pin ({pin_label}) lags and does NOT yet carry "
            f"`{rule}` (`reaches=false`); updating the `suite-rules.yml` workflow pin (or tracking that "
            "follow-up) is also needed so CI stops future copies."
        )
        pin_short = f"the repo's `suite-rules.yml` pin ({pin_label}) lags and does not yet carry `{rule}`."

    exemption_note = (
        f"Exemption policy: prefer replacing the local copy with the canonical `argus_cortex` import. "
        f"Add `# nosemgrep: {rule} <reason>` on the definition line ONLY when this module is intentionally "
        f"standalone without an `argus_cortex` dependency (or intentionally diverges in semantics); "
        f"a bare `# nosemgrep: {rule}` without a reason still counts as a copy. An exemption keeps the copy, so it "
        f"doesn't resolve this pack: close it as `wontfix` with the same reason."
    )

    description = "\n".join([
        f"Shared-helper rule `{rule}` detected {count} unexempted local helper {noun} in "
        f"`{norm_path}` ({_format_lines(pos_lines)}) of `{repo}`.",
        "",
        f"Canonical `argus_cortex` helpers (available since `{since_clause}`):",
        *helper_bullets,
        "",
        pin_note,
        "",
        exemption_note,
    ])

    recommendation = (
        f"Replace the local helper {noun} in `{norm_path}` ({_format_lines(pos_lines)}) with the canonical "
        f"`argus_cortex` helper(s) for `{rule}` ({since_clause}): {helper_inline}. "
        f"Note: {pin_short} "
        f"Add `# nosemgrep: {rule} <reason>` ONLY when intentionally standalone without an `argus_cortex` dependency."
    )

    acceptance_criteria = [
        f"Replace local copy at {', '.join(copy_locs)} with canonical `argus_cortex` import(s) ({since_clause})",
        f"Or, only when intentionally standalone without `argus_cortex`, add `# nosemgrep: {rule} <reason>` "
        "and close the pack as `wontfix` with that reason",
        "Preserve existing behavior and ensure unit tests pass",
    ]
    if not reaches:
        acceptance_criteria.append(
            f"Note: `suite-rules.yml` pin ({pin or 'none'}) does not yet carry `{rule}`; update or track pin upgrade"
        )

    root = Path(repo_path) if repo_path else None
    snippet = ""
    tool = "pytest"
    cmds: list[str] = ["pytest -q --tb=short"]
    if root is not None and root.is_dir():
        try:
            safe_join(root, norm_path, label="shared helper source")
        except PathRefused as exc:
            logger.warning("shared helper packs: refused source path %s/%s: %s", repo, norm_path, exc)
        else:
            snippet = agent_pack.read_code_snippet(root, norm_path, primary_line)
            suggested_tool, suggested_cmds = suggest_test_commands(root, norm_path)
            if suggested_cmds:
                tool, cmds = suggested_tool, suggested_cmds

    base = public_base_url.rstrip("/")
    pack_url = f"{base}/audit/packs/{pid}" if base else ""
    evidence_lines = [f"- {loc} ({rule})" for loc in copy_locs]

    return agent_pack.AgentCodingPack(
        work_item_id=pid,
        kind=KIND,
        priority={"severity": DEFAULT_SEVERITY, "score": DEFAULT_SCORE},
        repo={"name": repo, "path": str(root) if root else "", "base_branch": "dev"},
        location={
            "file_path": norm_path,
            "line": primary_line,
            "symbol": "",
            "code_snippet": snippet,
            "evidence": "\n".join(evidence_lines)[:2000],
        },
        narrative={
            "title": title,
            "finding_type": FINDING_CLASS,
            "description": description,
            "recommendation": recommendation,
            "acceptance_criteria": acceptance_criteria,
            "missing_evidence": "",
        },
        impact={
            "impacted_repos": [repo],
            "call_path": [],
            "directly_changed": [norm_path],
        },
        governance={
            "architecture_rules_hit": [],
            "related_findings": [],
            "finding_class": {"id": FINDING_CLASS, "guard": "semgrep", "by": f"static:{SOURCE}"},
            "shared_helper": {
                "rule": rule,
                "since": since,
                "helpers": helper_list,
                "file_path": norm_path,
                "lines": pos_lines,
                "copies": copy_locs,
                "pin": pin,
                "reaches": bool(reaches),
                "exempt_count": max(0, int(exempt_count)),
            },
        },
        verification={
            "validate_endpoint": "POST /audit/validate_patch",
            "suggested_test_commands": cmds,
            "tool": tool,
            "max_iterations": 3,
        },
        repair={
            "slug": pid.replace("pack-", "repair/", 1),
            "draft_pr_url": None,
            "pack_url": pack_url,
            "intent_markdown": "",
        },
        provenance={
            "source": SOURCE,
            "finding_id": f"{SOURCE}:{rule}:{norm_path}",
            "run_id": run_id,
            "detected_at": utc_now_iso(),
            "handoff_path": REPORT_NAME,
        },
    )


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _material(data: Mapping[str, Any]) -> Any:
    """Fields whose change warrants rewriting a pack on disk (ignoring timestamps)."""
    nar = _as_mapping(data.get("narrative"))
    gov = _as_mapping(data.get("governance"))
    sh = _as_mapping(gov.get("shared_helper"))
    rep = _as_mapping(data.get("repair"))
    loc = _as_mapping(data.get("location"))
    return (
        nar.get("title"),
        nar.get("recommendation"),
        sh.get("rule"),
        sh.get("since"),
        tuple(sh.get("helpers") or ()),
        sh.get("file_path"),
        tuple(sh.get("lines") or ()),
        tuple(sh.get("copies") or ()),
        sh.get("pin"),
        bool(sh.get("reaches")),
        rep.get("pack_url") or "",
        loc.get("code_snippet") or "",
    )


def _existing_packs(output_dir: Path) -> dict[str, dict[str, Any]]:
    root = agent_pack.packs_dir(output_dir)
    if not root.is_dir():
        return {}
    found: dict[str, dict[str, Any]] = {}
    for path in sorted(root.glob("pack-*.yaml")):
        try:
            raw = yamlio.safe_load(read_text_lenient(path))
        except (OSError, yaml.YAMLError) as exc:
            logger.warning("shared helper packs: skip unreadable pack %s: %s", path, exc)
            continue
        if not isinstance(raw, dict):
            continue
        prov = raw.get("provenance")
        if raw.get("kind") != KIND or not isinstance(prov, dict) or prov.get("source") != SOURCE:
            continue
        pid = str(raw.get("work_item_id") or path.stem)
        if pid:
            found[pid] = raw
    return found


@dataclass
class _KnownPrs:
    """The PRs the records tie to each pack. ``opened_prs`` isn't one of them: it keeps neither pack ids nor how a PR
    ended, so a PR an interactive agent opened is unknown until it merges."""
    merged: dict[str, list[dict[str, Any]]]  # the merged-PR cache's
    loop: dict[str, list[Mapping[str, Any]]]  # the pack loop's own, open or ended

    @classmethod
    def read(cls, output_dir: Path) -> _KnownPrs:
        from auditor import pack_loop, revalidate, trust_metrics

        loop: dict[str, list[Mapping[str, Any]]] = {}
        for url, pr in pack_loop._load_prs(output_dir).items():
            pr = {**_as_mapping(pr), "url": url}
            loop.setdefault(str(pr.get("pack_id") or ""), []).append(pr)
        return cls(revalidate.prs_by_pack(trust_metrics.load_prs_cache(output_dir) or []), loop)


def _after(at: Any, since: Any) -> bool:
    try:
        return datetime.fromisoformat(str(at)) > datetime.fromisoformat(str(since))
    except (TypeError, ValueError):  # TypeError: one of them names no timezone
        return False


def _reopens(prev: Mapping[str, Any], prs: _KnownPrs, *, dev_sha: str, mirror: str | Path | None) -> tuple[bool, str]:
    """``(reopen, why)`` for a resolved pack whose copy the scan of *dev_sha* still reports.

    Only a PR that ended after the resolution speaks for it: an earlier one is an earlier try's, and this
    try's own PR may be open."""
    pid, since = str(prev.get("work_item_id") or ""), prev.get("status_updated_at")
    # The loop never reads a PR again once a person has it, so its record can say "red" long after the merge: an earlier
    # try's too.
    landed_urls = {p.get("url") for p in prs.merged.get(pid, [])}
    merged = [p for p in prs.merged.get(pid, []) if _after(p.get("merged_at"), since)]
    loop = [p for p in prs.loop.get(pid, []) if p["url"] not in landed_urls]
    if live := next((p for p in loop if p.get("state") not in ("merged", "closed")), None):
        return False, f"its PR is still open: {live['url']}"
    for pr in merged:
        if mirror and shared_helpers.contains(Path(mirror), dev_sha, str(pr.get("merge_sha") or "")):
            return True, f"its PR merged and the scanned dev holds it: {pr.get('url')}"
    if merged:
        return False, f"its PR merged, but the scanned dev isn't known to hold it: {merged[0].get('url')}"
    ended = [p for p in loop if _after(p.get("checked_at"), since)]
    if landed := next((p for p in ended if p.get("state") == "merged"), None):
        return False, f"its PR merged, but isn't in the merged-PR cache yet: {landed['url']}"
    if ended:
        return True, f"its PR was closed unmerged: {ended[0]['url']}"
    return False, "no record says what became of its PR, which may be open"


def _validate_pack_paths(output_dir: Path, pid: str) -> None:
    root = agent_pack.packs_dir(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    safe_join(root, f"{pid}.yaml", label="shared helper pack yaml")
    safe_join(root, f"{pid}.md", label="shared helper pack brief")


def _group_copies(
    report_data: Mapping[str, Any],
    registry: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[tuple[str, str, str], dict[str, Any]], set[tuple[str, str]]]:
    """Group unexempted ``copies`` deterministically by ``(repo, file_path, rule)`` and return ``scanned_pairs``."""
    rules_map = report_data.get("rules")
    if not isinstance(rules_map, Mapping):
        return {}, set()

    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    scanned_pairs: set[tuple[str, str]] = set()

    for rule_name, rule_body in sorted(rules_map.items()):
        rule = str(rule_name).strip()
        if not rule or not isinstance(rule_body, Mapping):
            continue
        reg_entry = registry.get(rule)
        helpers_raw = (reg_entry or {}).get("helpers") if isinstance(reg_entry, Mapping) else None
        if not helpers_raw:
            helpers_raw = rule_body.get("helpers")
        helpers = [str(h) for h in helpers_raw] if isinstance(helpers_raw, list) else []
        since = str((reg_entry.get("since") or "") if isinstance(reg_entry, Mapping) else "") or str(
            rule_body.get("since") or ""
        )

        rows = rule_body.get("repos")
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            repo = str(row.get("repo") or "").strip()
            if not repo or repo in SKIP_REPOS:
                continue
            if row.get("scanned") is False:
                continue
            scanned_pairs.add((repo, rule))
            raw_copies = row.get("copies")
            if not isinstance(raw_copies, list) or not raw_copies:
                continue
            pin_raw = row.get("pin")
            pin = str(pin_raw).strip() if isinstance(pin_raw, str) and pin_raw.strip() else None
            reaches = bool(row.get("reaches"))
            exempt_raw = row.get("exempt")
            exempt_count = len(exempt_raw) if isinstance(exempt_raw, list) else 0

            for raw_loc in raw_copies:
                parsed = _parse_copy_loc(raw_loc)
                if parsed is None:
                    logger.warning("shared helper packs: skip invalid copy location %r in %s (%s)", raw_loc, repo, rule)
                    continue
                file_path, line = parsed
                key = (repo, file_path, rule)
                bucket = grouped.get(key)
                if bucket is None:
                    bucket = {
                        "repo": repo,
                        "file_path": file_path,
                        "rule": rule,
                        "lines": [],
                        "helpers": helpers,
                        "since": since,
                        "pin": pin,
                        "reaches": reaches,
                        "exempt_count": exempt_count,
                        "dev_sha": str(row.get("dev_sha") or ""),
                    }
                    grouped[key] = bucket
                else:  # the same repo listed again for this rule: keep what either row says, and each line once
                    bucket["pin"] = bucket["pin"] or pin
                    bucket["reaches"] = bucket["reaches"] or reaches
                    bucket["exempt_count"] = max(bucket["exempt_count"], exempt_count)
                    bucket["dev_sha"] = bucket["dev_sha"] or str(row.get("dev_sha") or "")
                if line not in bucket["lines"]:
                    bucket["lines"].append(line)

    return grouped, scanned_pairs


def emit_packs(
    report_data: Mapping[str, Any],
    output_dir: str | Path,
    *,
    registry: Mapping[str, Mapping[str, Any]] | None = None,
    repo_paths: Mapping[str, str | Path] | None = None,
    public_base_url: str = "",
    run_id: str = "",
    rebuild: bool = True,
    read_at: datetime | None = None,
) -> dict[str, Any]:
    """Emit and reconcile ``cortex_dedupe`` packs from *report_data* into *output_dir*. *read_at* is when the report was made
    (now when not given): a pack a person reopened since is not closed by it."""
    out = Path(output_dir)
    reg: Mapping[str, Mapping[str, Any]] = load_registry() if registry is None else registry
    grouped, scanned_pairs = _group_copies(report_data, reg)
    paths = repo_paths or {}

    written = updated = reopened = unchanged = obsolete = held_kept = 0
    wanted_ids: set[str] = set()
    still_reported: dict[str, str] = {}  # resolved packs whose copy is still on dev, left resolved, and why
    known_prs: _KnownPrs | None = None  # read only when a resolved pack asks

    with agent_pack.pack_lock(out):
        existing = _existing_packs(out)

        for key in sorted(grouped):
            item = grouped[key]
            repo = str(item["repo"])
            file_path = str(item["file_path"])
            rule = str(item["rule"])
            pack = build_pack(
                repo=repo,
                rule=rule,
                file_path=file_path,
                lines=item["lines"],
                helpers=item["helpers"],
                since=str(item["since"]),
                pin=item["pin"],
                reaches=bool(item["reaches"]),
                exempt_count=int(item["exempt_count"]),
                repo_path=paths.get(repo, ""),
                public_base_url=public_base_url,
                run_id=run_id,
            )
            pid = pack.work_item_id
            wanted_ids.add(pid)
            _validate_pack_paths(out, pid)

            prev = existing.get(pid)
            if prev is None:
                agent_pack.write_pack(pack, out, preserve_status=False)
                written += 1
                continue
            if str(prev.get("status") or "open") == "obsolete":
                agent_pack.write_pack(pack, out, preserve_status=True)
                reopened += pack.status == "open"  # one a person closed stays closed
                continue
            if prev.get("status") == "resolved" and not str(prev.get("status_note") or "").startswith(
                    agent_pack.OVERRIDE_PREFIX):
                known_prs = known_prs or _KnownPrs.read(out)
                reopen, why = _reopens(prev, known_prs, dev_sha=item["dev_sha"], mirror=paths.get(repo))
                if reopen:
                    agent_pack.write_pack(pack, out, preserve_status=True)
                    pack.apply_status("open", f"shared_helpers scan still reports {rule} copies in {file_path} on dev "
                                              f"({item['dev_sha'][:12]}); {why}")
                    agent_pack.write_pack(pack, out, preserve_status=False)
                    reopened += 1
                    continue
                still_reported[pid] = why
                logger.warning("shared helper packs: %s stays resolved though its copy is still on dev: %s", pid, why)
            if _material(prev) != _material(pack.to_dict()):
                agent_pack.write_pack(pack, out, preserve_status=True)
                updated += 1
            else:
                unchanged += 1

        for pid, prev in sorted(existing.items()):
            if pid in wanted_ids:
                continue
            gov = _as_mapping(prev.get("governance"))
            sh = _as_mapping(gov.get("shared_helper"))
            repo_map = _as_mapping(prev.get("repo"))
            repo = str(repo_map.get("name") or "")
            rule = str(sh.get("rule") or "")
            file_path = str(sh.get("file_path") or "")
            if (repo, rule) not in scanned_pairs:
                continue
            status = str(prev.get("status") or "open")
            if status == "open" and person_close.reopened_after(prev.get("status_history"), read_at or datetime.now(UTC)):
                held_kept += 1
            elif status == "open":
                _validate_pack_paths(out, pid)
                pack = agent_pack.AgentCodingPack.from_dict(prev, fallback_id=pid)
                pack.apply_status(
                    "obsolete",
                    f"shared_helpers scan no longer reports {rule} copies in {file_path or repo} on dev",
                )
                agent_pack.write_pack(pack, out, preserve_status=False)
                obsolete += 1
            elif status in ACTIVE_HELD:
                held_kept += 1

        if rebuild:
            agent_pack.rebuild_index(out, public_base_url=public_base_url)

    return {
        "emitted": len(wanted_ids),
        "written": written,
        "updated": updated,
        "reopened": reopened,
        "unchanged": unchanged,
        "obsolete": obsolete,
        "held_kept": held_kept,
        "still_reported": still_reported,
        "pack_ids": sorted(wanted_ids),
    }


def sync_from_report(
    output_dir: str | Path,
    *,
    report_path: str | Path | None = None,
    registry_path: str | Path = REGISTRY,
    repo_paths: Mapping[str, str | Path] | None = None,
    public_base_url: str = "",
    run_id: str = "",
    rebuild: bool = True,
) -> dict[str, Any]:
    """Read ``shared_helpers.json`` from *output_dir* and reconcile ``cortex_dedupe`` packs."""
    report_data = load_report(output_dir, report_path=report_path)
    if report_data is None:
        return {"skipped": "no shared_helpers report"}
    registry = load_registry(registry_path)
    made_in = Path(report_path) if report_path is not None else Path(output_dir) / REPORT_NAME
    made = datetime.fromtimestamp(made_in.stat().st_mtime, UTC)  # the report holds no time of its own
    return emit_packs(
        report_data,
        output_dir,
        registry=registry,
        repo_paths=repo_paths,
        public_base_url=public_base_url,
        run_id=run_id,
        rebuild=rebuild,
        read_at=made,
    )
