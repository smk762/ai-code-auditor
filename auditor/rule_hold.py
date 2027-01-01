"""Rule holds (#639): once a pack-loop session judges a scanner rule's finding a false positive, the rule's other
packs in that repo wait out the night instead of going to paid sessions, and one pack asks for the rule to be fixed.

**Trigger** (:func:`after_session`, called by the loop after every session): the session's pack came from a scanner
rule, and the session judged it wrong. The rule is the one the pack records (``provenance.source`` ``semgrep``,
``bandit`` or ``suite``, and the rule id in its ``provenance.finding_id``, ``<source>:<rule>:<path>:<line>``), never
a rule named in a title, a brief or an agent's feedback text (nor the placeholder ``unknown`` a scanner result without
an id gets). "Judged wrong" is ``false_positive`` feedback the session left on its own pack during the session, as
the agent its work token names (the feedback route records that, not a self-reported one), and the pack not fixed
after all (``resolved``, ``unverified``, ``in_progress``). A bare ``wontfix`` blames no rule: it can mean "real but
not worth fixing", and some briefs ask for one on a single harmless instance. Feedback the session left in another
category last (``too_big``, ``blocked_by_env``, ...) says the finding may be real, so it doesn't count; feedback
anyone else left on the pack in that window is not the session's verdict, either way.

**The hold** is per rule and per repo: a row ``{source, rule, repo, ...}`` in ``pack_loop/rule-holds-<night>.jsonl``,
where the night is the UTC date the run started (``Report.started_at``). Pre-flight (:mod:`auditor.pack_preflight`)
skips an ``open`` pack whose recorded rule and repo match a row of its own night's file, with the reason on the pack
as ``other`` feedback. It expires with the night: the next night's run reads a file named for its own date, which
has no rows until a session there judges the rule wrong again. A run that starts after midnight UTC is a new night.
Compare lanes started the same night share the file.

**How severe a held pack may be**: at or below the severity of the pack that was judged, which the row records as
``severity``, read from the server's copy of that pack (never from the agent's text). A HIGH verdict holds the rule's
HIGH, MEDIUM and LOW packs there; a MEDIUM one MEDIUM and LOW; a LOW one (perhaps a cheaper model's) only LOW. Several
verdicts on the rule and repo the same night: the most severe judged pack sets the bar. Whatever was judged,
:data:`HELD_CEILING` (HIGH) is the most severe a held pack may be: a CRITICAL pack is never held. A row with no known
severity (one the code before this wrote, or a judged pack without one) holds up to :data:`OLD_CAP` (MEDIUM), as
before; a candidate pack without a known severity counts as MEDIUM. So a wrong HIGH verdict costs a night: that rule's
other HIGH packs in that repo wait until the next night's run.

A held pack is skipped, never closed or wontfixed: it stays on the board, in bundles and in the next night's queue
(CLAUDE.md: a scanner miss is a finding about the guard, not a reason to hide its packs).

**The rule-fix pack** (:func:`ensure_fix_pack`): one ``rule_fix`` pack per rule, ``pack-rule-fix-<source>-<rule>``,
in the repo the rule lives in (:data:`RULE_HOME`: argus-ci's catalogue for a suite rule, this repo's exclusions for
semgrep and bandit). It names the rule and lists every pack judged a false positive under it. Idempotent: a rule
that already has its pack gets the new pack id added to it, never a second pack, and its status is left as it is,
a closed one included (agent feedback never changes a pack's status, :mod:`auditor.pack_feedback`; a person reopens a closed one).
Changing a rule or an exclusion is a guard change that needs a person and a ``harness-change`` record, so the
unattended loop never picks this kind (``person_packs.PERSON_KINDS``).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import urllib.parse
from pathlib import Path
from typing import Any

from auditor import pack_feedback, untrusted
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

KIND = "rule_fix"
PREFLIGHT_AGENT = "pack-loop:preflight"  # pre-flight's own feedback (pack_preflight.AGENT): never a session's verdict
SCANNER_SOURCES = frozenset({"semgrep", "bandit", "suite"})
# Where each scanner's rule is fixed or excluded: the pack's repo.
RULE_HOME = {"suite": "argus-ci", "semgrep": "ai-code-auditor", "bandit": "ai-code-auditor"}
RULE_WHERE = {"suite": "its rule in argus-ci's `suite-rules/` (with a negative fixture for this case)",
              "semgrep": "its exclusion or path scope in `config/semgrep_exclude.yaml`",
              "bandit": "its entry in `static_tools.BANDIT_LEFT_OUT` (or a path scope)"}
FIXED = frozenset({"resolved", "unverified", "in_progress"})  # the session fixed the finding after all
_SEV_RANK = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "INFO": 4}
HELD_CEILING = "HIGH"  # the most severe a held pack may ever be, whatever was judged: CRITICAL always gets a session
OLD_CAP = "MEDIUM"  # the cap of a hold row with no known severity (written before rows recorded one), as before
REPORT_DIR = "pack_loop"
PREFIX = "rule-holds-"
MAX_LISTED = 50
_LOCK = threading.Lock()


def scanner_rule(data: dict[str, Any]) -> tuple[str, str]:
    """``(source, rule id)`` from the pack's own ``provenance``, or ``("", "")`` when it didn't come from a scanner
    rule. Only ``finding_id`` names the rule: no title or prose is read."""
    prov = data.get("provenance")
    if not isinstance(prov, dict):
        return "", ""
    source, fid = str(prov.get("source") or ""), str(prov.get("finding_id") or "")
    if source not in SCANNER_SOURCES or not fid.startswith(f"{source}:") or fid.count(":") < 2:
        return "", ""
    rule = fid.split(":", 2)[1].strip()
    return (source, rule) if rule and rule != "unknown" else ("", "")  # static_tools: no check/test id → unknown


def _repo(data: dict[str, Any]) -> str:
    r = data.get("repo")
    return str((r.get("name") if isinstance(r, dict) else r) or "")


def _severity(data: dict[str, Any]) -> str:
    p = data.get("priority")
    return str((p.get("severity") if isinstance(p, dict) else "") or "").upper()


def _rank(severity: Any, unknown: str) -> int:
    return _SEV_RANK.get(str(severity or "").upper(), _SEV_RANK[unknown])


def cap(row: dict[str, Any]) -> int:
    """The rank of the most severe pack *row* holds: its judged pack's ``severity``, never above
    :data:`HELD_CEILING`; :data:`OLD_CAP` when the row has no known severity."""
    return max(_rank(row.get("severity"), OLD_CAP), _SEV_RANK[HELD_CEILING])


def holdable(severity: str, row: dict[str, Any]) -> bool:
    """A pack at *severity* is held by *row*: at or below its :func:`cap` (an unknown severity counts as MEDIUM)."""
    return _rank(severity, "MEDIUM") >= cap(row)


def _file(output_dir: str | Path, night: str) -> Path:
    return Path(output_dir) / REPORT_DIR / f"{PREFIX}{night}.jsonl"


def holds(output_dir: str | Path, night: str) -> list[dict[str, Any]]:
    """The night's hold rows (each a pack judged wrong: its rule, repo and id)."""
    rows = []
    # lenient: a bad byte (an append cut mid-character) spoils its own row, not the night's other holds
    for line in read_text_lenient(_file(output_dir, night), default="").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def held(output_dir: str | Path, night: str, data: dict[str, Any]) -> str:
    """Why pre-flight holds this pack tonight, or "": its recorded rule and repo match a hold of *night*."""
    source, rule = scanner_rule(data)
    if not rule or not night:
        return ""
    repo, me = _repo(data), str(data.get("work_item_id") or "")
    hits = [h for h in holds(output_dir, night) if h.get("source") == source and h.get("rule") == rule
            and h.get("repo") == repo and h.get("pack_id") != me]
    if not hits:
        return ""
    top = min(hits, key=cap)  # the most severe judged pack sets the bar
    if not holdable(_severity(data), top):
        return ""
    bar = next(s for s, r in _SEV_RANK.items() if r == cap(top))
    # Whatever follows " (" may change from night to night: pre-flight's one-note check compares what comes before it.
    return (f"rule_held: a session tonight judged {source} rule {rule} a false positive in {repo} "
            f"({top.get('pack_id')}, judged at {bar}), so its other packs there at {bar} and below wait for the "
            f"next night; {top.get('fix_pack') or 'a rule-fix pack'} asks for the rule to be fixed")


def judged_wrong(output_dir: str | Path, pack_id: str, *, started_at: str, status_after: str, agent: str) -> str:
    """``"false_positive"`` when the session that started at *started_at*, signing as *agent*, judged its pack's
    finding wrong, else "". Only *agent*'s feedback left on this pack during the session counts, and only its
    category; a pack the session fixed after all (:data:`FIXED`) is no verdict on the rule."""
    from auditor.work import _ts

    start = _ts(started_at)
    if not agent or agent == PREFLIGHT_AGENT or start is None or status_after in FIXED:
        return ""
    mine = [f for f in pack_feedback.verdicts(pack_feedback.for_pack(output_dir, pack_id))
            if f.get("agent") == agent and (t := _ts(f.get("at"))) and t >= start]
    return "false_positive" if mine and mine[-1].get("category") == "false_positive" else ""


def fix_pack_id(source: str, rule: str) -> str:
    """The rule's fix-pack id, ``pack-rule-fix-<source>-<rule>``.

    Unambiguous: *source* is one of :data:`SCANNER_SOURCES` and no scanner name contains a hyphen or is a hyphen
    prefix of another, so the join splits only one way — a hyphen inside *rule* ("urllib-scheme-allowlist") is read
    as part of the rule, never as another source's. A source the loop doesn't read is refused instead of joined into
    an id another pair could spell too (``night-scan`` + ``x`` vs ``night`` + ``scan-x``), and :func:`scanner_rule`
    never returns one: this is the only place the id is built.
    """
    if source not in SCANNER_SOURCES:
        raise ValueError(f"fix pack id: {source!r} is not a scanner source the loop reads")
    return f"pack-rule-fix-{source}-{rule}"


def _build(source: str, rule: str, fps: list[dict[str, str]], base: str) -> Any:
    from auditor.agent_pack import AgentCodingPack
    from auditor.contracts import utc_now_iso

    pid = fix_pack_id(source, rule)
    home = RULE_HOME[source]
    repos = sorted({str(f.get("repo") or "") for f in fps} - {""})

    def link(p: str) -> str:
        q = urllib.parse.quote(p, safe="")  # a pack id with ")" or "/" can't break or redirect the link
        return f"[`{p}`]({base}/audit/packs/{q})" if base else f"`{p}` (`/audit/packs/{q}`)"

    # why, repo and pack id come from pack-loop session records (LLM output), so the list is one untrusted block.
    listed = [f"- {link(str(f.get('pack_id') or ''))} in {f.get('repo') or '?'} ({f.get('why') or '?'}, "
              f"{str(f.get('at') or '')[:10]})" for f in fps[-MAX_LISTED:]]
    return AgentCodingPack(
        work_item_id=pid, kind=KIND,
        priority={"severity": "MEDIUM", "score": min(1.0, 0.5 + 0.05 * len(fps))},
        repo={"name": home, "path": "", "base_branch": "dev"},
        location={"file_path": "", "line": 0, "symbol": rule, "code_snippet": "",
                  "evidence": json.dumps([f.get("pack_id") for f in fps[-MAX_LISTED:]])},
        narrative={
            "title": f"Fix {source} rule {rule}: pack-loop sessions judged its findings false positives",
            "description": "\n".join([
                f"**Rule:** {source} `{rule}`",
                "",
                (f"Pack-loop sessions judged {len(fps)} of this rule's findings false positives (in "
                f"{', '.join(repos)}). Each night one does, the rule's other packs in that repo at or below the judged "
                "pack's severity (never CRITICAL) wait for the next night (pre-flight `rule_held`); they are not "
                "closed."),
                "",
                "**Judged false positive:**",
                untrusted.block("\n".join(listed)),
                "",
                (f"Fix the rule so it stays silent on these cases, or change {RULE_WHERE[source]}. A miss is a "
                "finding about the rule: fix it before excluding it, and record the change with "
                "`ai-audit harness-change add`."),
            ]),
            "recommendation": f"Fix {source} rule `{rule}` (or {RULE_WHERE[source]}) so it no longer fires on the "
                              "cases listed.",
            "acceptance_criteria": [
                ("Each listed pack's case is a fixture the rule must stay silent on, or the rule is excluded or "
                "path-scoped with its reason"),
                "A harness-change record names the change and the metric that judges it",
            ],
            "missing_evidence": "",
            "finding_type": KIND,
        },
        impact={"impacted_repos": repos, "call_path": [], "directly_changed": []},
        governance={"architecture_rules_hit": [], "related_findings": [f.get("pack_id") for f in fps],
                    "rule_fix": {"source": source, "rule": rule, "false_positives": fps}},
        verification={"suggested_test_commands": [], "validate_endpoint": ""},
        repair={"pack_url": f"{base}/audit/packs/{pid}" if base else ""},
        provenance={"source": "rule_hold", "detected_at": utc_now_iso()},
    )


def ensure_fix_pack(output_dir: str | Path, source: str, rule: str, fp: dict[str, str]) -> tuple[str, str]:
    """The rule's one fix pack, with *fp* (``pack_id``, ``repo``, ``why``, ``at``) listed. Returns
    ``(pack id, what happened)``: ``created``, ``updated`` (status kept) or ``unchanged``."""
    from auditor.agent_pack import (
        load_pack,
        pack_lock,
        upsert_index_entries,
        write_pack,
    )

    out = Path(output_dir)
    pid = fix_pack_id(source, rule)
    base = os.getenv("AI_AUDIT_PUBLIC_BASE_URL", "").rstrip("/")
    with pack_lock(out):
        prev = load_pack(out, pid)
        gov = (prev or {}).get("governance") if isinstance(prev, dict) else None
        rf = (gov if isinstance(gov, dict) else {}).get("rule_fix")
        stored = (rf if isinstance(rf, dict) else {}).get("false_positives")
        fps = list(stored) if isinstance(stored, list) else []
        known = {f.get("pack_id") for f in fps if isinstance(f, dict)}
        if prev is not None and fp["pack_id"] in known:
            return pid, "unchanged"
        fps = [f for f in fps if isinstance(f, dict)] + [fp]
        pack = _build(source, rule, fps, base)
        if prev is None:
            write_pack(pack, out, preserve_status=False)
            happened = "created"
        else:
            # Kept as stored, a closed one included: an explicit status is carried over as it is, where the default
            # "open" would let write_pack reopen an obsolete pack as "reported again".
            pack.status = str(prev.get("status") or "open")
            pack.status_note = str(prev.get("status_note") or "")
            pack.status_updated_at = str(prev.get("status_updated_at") or "")
            write_pack(pack, out)  # carries the stored history (and evidence) over
            happened = "updated"
        upsert_index_entries(out, [pack])
    return pid, happened


def record(output_dir: str | Path, night: str, row: dict[str, Any]) -> None:
    path = _file(output_dir, night)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK, path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def after_session(output_dir: str | Path, night: str, *, pack_id: str, started_at: str, status_after: str,
                  agent: str) -> dict[str, Any] | None:
    """After a session on *pack_id*, signing as *agent*: if it judged a scanner rule's finding wrong, hold the rule
    in that repo for *night* and list the pack on the rule's fix pack. Returns the hold row, or None. The hold is
    recorded even when the fix pack can't be written: that only costs the listing."""
    from auditor.agent_pack import load_pack

    if not night:
        return None
    data = load_pack(output_dir, pack_id)
    if not isinstance(data, dict):
        return None
    source, rule = scanner_rule(data)
    if not rule:
        return None
    why = judged_wrong(output_dir, pack_id, started_at=started_at, status_after=status_after, agent=agent)
    if not why:
        return None
    repo = _repo(data)
    fp = {"pack_id": pack_id, "repo": repo, "why": why, "at": started_at}
    fix, happened = fix_pack_id(source, rule), "failed"
    try:
        fix, happened = ensure_fix_pack(output_dir, source, rule, fp)
    except Exception:  # the hold still saves tonight's sessions; the listing waits for the next one
        logger.exception("pack-loop: couldn't list %s on the %s rule %s fix pack", pack_id, source, rule)
    row = {"night": night, "source": source, "rule": rule, "repo": repo, "pack_id": pack_id, "why": why,
           "severity": _severity(data), "at": started_at, "fix_pack": fix, "fix_pack_was": happened}
    record(output_dir, night, row)
    logger.info("pack-loop: %s rule %s held in %s tonight after %s (%s); %s %s", source, rule, repo, pack_id, why,
                fix, happened)
    return row
