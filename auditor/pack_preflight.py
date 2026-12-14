"""Pack-loop pre-flight (#545 task 2): before a paid session starts, check from the repo's mirror that the pack's
finding can still hold on ``dev``. It is free (git reads of the mirror and the merged-PR cache, no model call) and it
only skips: a pack it fails stays as it is, and only pack GC's own rules (:mod:`auditor.pack_gc`) close one.

Only a change that landed on the mirror's ``origin/dev`` (else ``HEAD``) after the finding was last seen
(``detected_at``, refreshed by every re-report) counts. A pick is then skipped when:

* ``file_gone``: that change removed the pack's file (:func:`pack_gc._file_gone`, which keeps a pack whose unanchored
  path some file still ends with);
* ``code_gone``: the cited lines (:func:`pack_gc.cited_core`, the pack's line ±2 from its snippet) appear nowhere in
  the file, and no merged PR names the pack. With such a PR the session still runs: its work is then to prove the
  fix already merged, and on past nights those sessions resolved their packs.

Before any of that, a pick is skipped as ``rule_excluded`` when its finding came from a scanner rule the scans now
drop (:func:`static_tools.dropped_rules`: a semgrep rule in ``config/semgrep_exclude.yaml``, or a bandit test in
``static_tools.BANDIT_LEFT_OUT`` that isn't run): the scans no longer run that rule, which was cut because its packs
were closed as noise, so packs made before the cut are what is left of it. The rule id is the one the pack records
(``provenance.finding_id``, ``<source>:<rule id>:<path>:<line>``, from a ``semgrep`` or ``bandit`` source), never a
rule id quoted in a narrative: an LLM finding *about* an exclusion still runs. ``ask`` packs (filed
by a person) run whatever their rule.

Then a pick is skipped as ``rule_held`` when a session tonight judged another pack of the same scanner rule in the
same repo a false positive (:mod:`auditor.rule_hold`, #639: at or below the judged pack's severity, never CRITICAL, for
the rest of the night only).

The landed-after rule matters because a mirror can lag ``dev``: a merge audit reads newer code than the nightly
sync, and without it a file added since the sync reads as deleted.

Only ``open`` packs are checked, and not ``ask`` packs for ``code_gone`` (pack GC closes those only when the file is
gone). An ``unverified`` pack has a fix in hand that may be what changed the code; a stale claim's holder may have
done the same. A missing mirror, an unreadable file or a snippet with nothing to compare proves nothing, so the
session runs.

A skip is safe to repeat: a nightly finding that moved and is still reported is re-emitted with a new snippet and
passes the next night, and a diff-audit pack whose lines are gone is what pack GC's ``code_changed`` rule closes.

The backtest (the PR that added this, #545 task 2): of the 59 paid sessions on 2026-12-05..07, the 24 that resolved
nothing and opened no PR were nearly all findings judged wrong on code that was still there, which no staleness check
can see. It would have skipped none of the 59. On the queue of 2026-12-08 it skips 11 of 903 eligible picks.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from auditor import pack_feedback, pack_gc, rule_hold, static_tools
from auditor.repo_paths import mirror_paths
from auditor.trust_metrics import load_prs_cache, pack_view

logger = logging.getLogger(__name__)

AGENT = rule_hold.PREFLIGHT_AGENT
FEEDBACK_PREFIX = "pack-loop pre-flight skipped this pack without a session: "


@dataclass
class Preflight:
    """The check for one loop run: mirrors and the merged-PR cache are read once, lazily."""
    output_dir: Path
    mirror_dirs: dict[str, Path] | None = None  # repo -> mirror path; None: the configured mirrors
    _mirrors: dict[str, pack_gc.Mirror] = field(default_factory=dict)
    _fixed: set[str] | None = None
    excluded_rules: frozenset[str] | None = None  # None: static_tools.dropped_rules()
    night: str = ""  # the run's night (UTC date it started): whose rule holds apply; "" holds nothing

    def _mirror(self, repo: str) -> pack_gc.Mirror | None:
        if self.mirror_dirs is None:
            self.mirror_dirs = mirror_paths()
        if repo not in self._mirrors:
            path = self.mirror_dirs.get(repo)
            self._mirrors[repo] = pack_gc.Mirror(Path(path)) if path else pack_gc.Mirror(None)
        m = self._mirrors[repo]
        return m if m.ok else None

    def _merged_pr_names(self, pack_id: str) -> bool:
        if self._fixed is None:
            self._fixed = {str(pid) for pr in load_prs_cache(self.output_dir) or []
                           if pr.get("merge_sha") or pr.get("merged_at") for pid in pr.get("pack_ids") or []}
        return pack_id in self._fixed

    def _excluded(self, data: dict[str, Any]) -> str:
        """The dropped scanner rule (semgrep or bandit) this pack's finding came from, or ""."""
        if self.excluded_rules is None:
            self.excluded_rules = frozenset(static_tools.dropped_rules())
        rule = scanner_rule(data)
        return rule if rule in self.excluded_rules else ""

    def why_skip(self, pack_id: str, status: str) -> str:
        """Why the finding can't hold on dev any more, or "" to run the session."""
        if status != "open":
            return ""
        from auditor.agent_pack import load_pack

        data = load_pack(self.output_dir, pack_id)
        if not isinstance(data, dict):
            return ""
        p = pack_view(data)
        if not p.is_finding:
            return ""
        if p.kind not in pack_gc.HUMAN_KINDS and (rule := self._excluded(data)):
            source = str((data.get("provenance") or {}).get("source") or "")
            return (f"rule_excluded: {static_tools.dropped_note(source, rule)}, so the scans no longer "
                    "run it; this pack predates the exclusion")
        if p.kind not in pack_gc.HUMAN_KINDS and (why := rule_hold.held(self.output_dir, self.night, data)):
            return why
        if not p.path:
            return ""
        m = self._mirror(p.repo)
        if m is None or p.detected_at is None:
            return ""
        # Only a change that landed after the finding was last seen counts. A mirror that lags dev (a merge audit
        # reads newer code than the nightly sync) would otherwise read a new file as deleted, or new lines as gone.
        landed = m.last_landed(p.path)
        if landed is None or landed <= p.detected_at:
            return ""
        since = f"changed on {m.ref} of the mirror at {landed:%Y-%m-%d %H:%M}, after the finding was last seen"
        if pack_gc._file_gone(p, m.files()):
            return f"file_gone: {p.path} is not on {m.ref} of the mirror ({since})"
        if p.kind in pack_gc.HUMAN_KINDS:
            return ""
        core = pack_gc.cited_core(p.snippet, p.line)
        current = m.lines(p.path) if core else None
        if current is None or pack_gc.code_still_there(core, current):
            return ""
        if self._merged_pr_names(pack_id):
            return ""  # the fix merged: the session proves it
        return (f"code_gone: the cited lines around L{p.line} of {p.path} appear nowhere in it ({since}), "
                "and no merged PR names this pack")

    def __call__(self, pack_id: str, status: str) -> str:
        try:
            return self.why_skip(pack_id, status)
        except Exception:  # noqa: BLE001 — a pre-flight that can't decide must never stop the loop: run the session
            logger.exception("pack-loop pre-flight failed for %s; running the session", pack_id)
            return ""


def scanner_rule(data: dict[str, Any]) -> str:
    """The scanner rule id (semgrep or bandit) a pack's finding came from, from its own record (``provenance``),
    or ""."""
    prov = data.get("provenance")
    narrative = data.get("narrative")
    if not isinstance(prov, dict):
        return ""
    title = str(narrative.get("title") or "") if isinstance(narrative, dict) else ""
    return static_tools.recorded_rule(str(prov.get("source") or ""), str(prov.get("finding_id") or ""), title)


def feed_back(output_dir: str | Path, pack_id: str, why: str) -> dict[str, Any] | None:
    """Tell the pack's next reader why the loop skipped it, as ``other`` feedback (never a blocking category: the
    check runs again each night). Not repeated while the last entry already says the same; a rule hold names the
    pack that set it, another one each night, so for it the same rule and repo is the same note."""
    tail = (" Only pack GC closes packs." if why.startswith("rule_excluded") else
            " The hold ends with tonight's run: the next night's pre-flight runs it." if why.startswith("rule_held") else
            " pack GC closes it by its own rules, and a re-report with a new snippet passes the next pre-flight.")
    message = (FEEDBACK_PREFIX + why + ". The pack stays as it is." + tail)[:pack_feedback.MAX_MESSAGE]
    last = (pack_feedback.verdicts(pack_feedback.for_pack(output_dir, pack_id)) or [{}])[-1]
    said = str(last.get("message") or "")
    same = said == message or (why.startswith("rule_held") and " (" in why
                               and said.startswith(FEEDBACK_PREFIX + why.split(" (", 1)[0] + " ("))
    if last.get("agent") == AGENT and same:
        return None
    return pack_feedback.record(output_dir, pack_id, category="other", message=message, agent=AGENT)
