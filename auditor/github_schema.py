"""Structured PR and issue body schema (#1458): at-a-glance status card, canonical renderer, parser and validator.

Reviewers and automation should see why a PR is a draft, what it waits on, whether it touches a sensitive area,
its evidence state, and its dependencies at the very top of the body — never buried in prose.

Design principles:
* **Visible markdown is the single source of truth.** Only a lightweight version marker (``<!-- pr-schema:v1 -->`` /
  ``<!-- issue-schema:v1 -->``) is hidden; every field is parsed from the visible top table so machine-read values
  never drift silently from what a person reads.
* **Aligned with the PR label vocabulary (#1456 / #1459).** Draft reasons (``evidence``, ``sensitive``, ``blocked``)
  are emitted on a standalone ``**Draft:** <reasons>`` line compatible with ``pr_labels.draft_reasons()``, and
  waiting/sensitivity reason codes match ``needs-human`` / ``needs-evidence`` secondary labels directly.
* **Safe for public repos (#128, #311, #759).** Outbound text passes through :mod:`auditor.secret_screen`, table
  cells escape pipes and control characters, and duplicate ``Audit packs`` headings are stripped automatically.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from auditor import secret_screen, trailers

PR_SCHEMA_VERSION = 1
ISSUE_SCHEMA_VERSION = 1
PR_SCHEMA_MARKER = "<!-- pr-schema:v1 -->"
ISSUE_SCHEMA_MARKER = "<!-- issue-schema:v1 -->"

# ── Controlled vocabularies (aligned with #1456 / #1459) ─────────────────────

PR_KINDS: tuple[str, ...] = ("pack-fix", "class-guard", "feature", "bugfix", "docs", "chore")
DRAFT_REASONS: tuple[str, ...] = ("evidence", "sensitive", "blocked")

SENSITIVE_LABELS: tuple[str, ...] = (
    "touches-auth",
    "touches-secrets",
    "touches-security",
    "touches-workflows",
    "touches-harness",
    "touches-migrations",
    "touches-data-deletion",
    "touches-payments",
)
HUMAN_WAIT_REASONS: tuple[str, ...] = (
    *SENSITIVE_LABELS,
    "fix-attempts-exhausted",
    "agent-unavailable",
)
EVIDENCE_WAIT_REASONS: tuple[str, ...] = (
    "test-missing",
    "test-env-error",
    "test-timeout",
    "test-failing",
    "evidence-stale",
)
KNOWN_WAIT_TOKENS: frozenset[str] = frozenset({
    "awaiting-evidence",
    "pre-merge-review",
    "human-review",
    *HUMAN_WAIT_REASONS,
    *EVIDENCE_WAIT_REASONS,
})

ISSUE_TYPES: tuple[str, ...] = ("bug", "enhancement", "audit-finding", "class-guard", "ops-incident", "epic")
ISSUE_PRIORITIES: tuple[str, ...] = ("P0", "P1", "P2", "P3")
ISSUE_AREAS: tuple[str, ...] = ("packs", "evidence", "autonomy", "spend", "security", "ui")

PR_REQUIRED_FIELDS: tuple[str, ...] = ("Status", "Kind", "Waiting on", "Sensitive", "Evidence")
ISSUE_REQUIRED_FIELDS: tuple[str, ...] = ("Type", "Status")

_PR_MARKER_RE = re.compile(r"<!--\s*pr-schema:v(\d+)\s*-->")
_ISSUE_MARKER_RE = re.compile(r"<!--\s*issue-schema:v(\d+)\s*-->")
_DRAFT_LINE_RE = re.compile(r"^[ \t]*\**Draft:\**[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)
_ALERT_RE = re.compile(r"^>[ \t]*\[!(?:IMPORTANT|WARNING|CAUTION|NOTE)\][ \t]*$", re.MULTILINE)
_TABLE_ROW_RE = re.compile(r"^\|\s*\**([^|\n*]+?)\**\s*\|\s*(.*?)\s*\|[ \t]*$")
_SECTION_RE = re.compile(r"^(#{2,3})[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_AUDIT_PACKS_HEAD_RE = re.compile(r"^\s*#{2,3}[ \t]+Audit packs[ \t]*\n+", re.IGNORECASE)
_CODE_TOKEN_RE = re.compile(r"`([^`\n]+)`")
_NONE_VALUES = frozenset({"", "none", "no", "n/a", "-", "—"})


# ── Documents & results ──────────────────────────────────────────────────────

@dataclass(frozen=True)
class PrDocument:
    """Structured content for a pull request body."""
    summary: str
    kind: str = "feature"
    draft: bool = False
    draft_reasons: tuple[str, ...] = ()
    waiting_on: tuple[str, ...] = ()
    waiting_detail: str = ""
    sensitive: tuple[str, ...] = ()
    evidence: str = ""
    dependencies: tuple[str, ...] = ()
    adr: str = "n/a"
    origin: str = ""
    verification: str = ""
    finding: str = ""
    audit_packs_markdown: str = ""
    risks: str = ""
    extra_sections: tuple[tuple[str, str], ...] = ()
    footer: str = ""


@dataclass(frozen=True)
class IssueDocument:
    """Structured content for a GitHub issue body."""
    problem: str
    type: str = "enhancement"
    priority: str = ""
    areas: tuple[str, ...] = ()
    status: str = "open"
    blocked_by: tuple[str, ...] = ()
    linked: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...] = ()
    references: tuple[str, ...] = ()
    extra_sections: tuple[tuple[str, str], ...] = ()
    footer: str = ""


@dataclass(frozen=True)
class ParsedPr:
    """Structured fields parsed from a PR body (v1 schema or legacy fallback)."""
    version: int
    fields: dict[str, str] = field(default_factory=dict)
    draft_reasons: frozenset[str] = field(default_factory=frozenset)
    has_draft_line: bool = False
    has_alert_banner: bool = False
    waiting_on: tuple[str, ...] = ()
    sensitive: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()
    sections: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ParsedIssue:
    """Structured fields parsed from an issue body (v1 schema or GitHub Issue Form)."""
    version: int
    fields: dict[str, str] = field(default_factory=dict)
    sections: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ValidationResult:
    """Outcome of validating a PR or issue body against the schema."""
    ok: bool
    version: int | None
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


# ── Helpers ──────────────────────────────────────────────────────────────────

def _clean_cell(text: str, limit: int = 240) -> str:
    """Single-line table cell safe against pipe injection and invisible characters."""
    one_line = " ".join(str(text or "").split())
    if len(one_line) > limit:
        one_line = one_line[: max(0, limit - 1)].rstrip() + "…"
    return one_line.replace("|", "\\|")


def _code_list(items: Sequence[str], *, empty: str = "`none`") -> str:
    clean = [x.strip() for x in items if x and x.strip()]
    if not clean:
        return empty
    return ", ".join(trailers.code_span(x, 120, table=True) for x in clean)


def _norm_tokens(raw: str) -> tuple[str, ...]:
    """Extract backtick-quoted or comma-separated tokens from a table cell, dropping 'none'/'no'/'n/a'."""
    text = (raw or "").strip()
    if text.strip("`").lower() in _NONE_VALUES:
        return ()
    quoted = [m.strip() for m in _CODE_TOKEN_RE.findall(text) if m.strip()]
    parts = quoted if quoted else [p.strip().strip("`") for p in re.split(r"[,;]+", text) if p.strip()]
    out: list[str] = []
    for p in parts:
        if p.lower() in _NONE_VALUES:
            continue
        if p not in out:
            out.append(p)
    return tuple(out)


def _strip_audit_packs_heading(markdown: str) -> str:
    """Remove a leading '## Audit packs' or '### Audit packs' heading so producers never emit double headings."""
    return _AUDIT_PACKS_HEAD_RE.sub("", (markdown or "").strip()).strip()


def _infer_draft_reasons(doc: PrDocument) -> tuple[str, ...]:
    """Draft reasons in canonical order, deriving from sensitive/waiting_on when not supplied explicitly."""
    if doc.draft_reasons:
        return tuple(dict.fromkeys(r.strip().lower() for r in doc.draft_reasons if r and r.strip()))
    inferred: list[str] = []
    waits_lower = {w.strip().lower() for w in doc.waiting_on if w and w.strip()}
    if waits_lower & ({*EVIDENCE_WAIT_REASONS, "awaiting-evidence", "evidence"}):
        inferred.append("evidence")
    if doc.sensitive or (waits_lower & set(SENSITIVE_LABELS)):
        inferred.append("sensitive")
    if any(w.startswith(("dep:", "blocked", "#")) or w in ("pre-merge-review", "human-review") for w in waits_lower):
        inferred.append("blocked")
    if doc.draft and not inferred:
        inferred.append("blocked")
    return tuple(inferred)


def _parse_top_table(text: str) -> dict[str, str]:
    """Parse the first Markdown key/value table in *text*."""
    fields: dict[str, str] = {}
    in_table = False
    for line in text.splitlines():
        m = _TABLE_ROW_RE.match(line)
        if not m:
            if in_table:
                break
            continue
        key, val = m.group(1).strip(), m.group(2).strip()
        if set(key.replace("-", "").replace(":", "").strip()) == set() and key:
            continue  # separator row
        if key.lower() == "field" and val.lower() == "value":
            in_table = True
            continue
        in_table = True
        fields[key] = val.replace("\\|", "|")
    return fields


def _parse_sections(text: str) -> dict[str, str]:
    """Split *text* into ``{heading: body}`` for level-2 and level-3 markdown headings."""
    matches = list(_SECTION_RE.finditer(text))
    sections: dict[str, str] = {}
    for idx, m in enumerate(matches):
        heading = m.group(2).strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        sections[heading] = text[start:end].strip()
    return sections


# ── Label derivation (aligned with #1456 / #1459) ────────────────────────────

def derive_labels(doc: PrDocument) -> tuple[str, ...]:
    """Expected ``needs-human`` / ``needs-evidence`` primary + secondary labels for *doc*."""
    out: list[str] = []

    def add(name: str) -> None:
        if name not in out:
            out.append(name)

    human_reasons: list[str] = []
    for s in doc.sensitive:
        tok = s.strip().lower()
        if tok in SENSITIVE_LABELS:
            human_reasons.append(tok)
        elif f"touches-{tok}" in SENSITIVE_LABELS:
            human_reasons.append(f"touches-{tok}")
        elif tok:
            human_reasons.append("touches-security")
    for w in doc.waiting_on:
        tok = w.strip().lower()
        if tok in HUMAN_WAIT_REASONS and tok not in human_reasons:
            human_reasons.append(tok)
    if human_reasons:
        add("needs-human")
        for r in human_reasons:
            add(r)

    ev_reasons = [w.strip().lower() for w in doc.waiting_on if w.strip().lower() in EVIDENCE_WAIT_REASONS]
    if not ev_reasons and any(w.strip().lower() == "awaiting-evidence" for w in doc.waiting_on):
        ev_reasons = ["test-env-error"]
    if ev_reasons:
        add("needs-evidence")
        for r in ev_reasons:
            add(r)
    return tuple(out)


# ── Rendering ────────────────────────────────────────────────────────────────

def render_pr_header(doc: PrDocument) -> str:
    """Render just the v1 marker, optional Draft line + alert banner, and top metadata table."""
    reasons = _infer_draft_reasons(doc) if doc.draft else ()
    kind = doc.kind.strip().lower() if doc.kind.strip() else "feature"
    status_val = f"`draft` ({_code_list(reasons, empty='')})" if doc.draft and reasons else (
        "`draft`" if doc.draft else "`ready`"
    )
    waits_val = _code_list(doc.waiting_on)
    sensitive_val = f"`yes` ({_code_list(doc.sensitive, empty='')})" if doc.sensitive else "`no`"
    evidence_val = _clean_cell(doc.evidence) if doc.evidence.strip() else "`none yet`"
    deps_val = _code_list(doc.dependencies)
    adr_val = _clean_cell(doc.adr) if doc.adr.strip() else "`n/a`"
    origin_val = _clean_cell(doc.origin) if doc.origin.strip() else "`human`"

    top_parts: list[str] = [PR_SCHEMA_MARKER]
    if doc.draft:
        # Clean standalone Draft: line compatible with pr_labels.draft_reasons() (#1459).
        top_parts.append(f"**Draft:** {', '.join(reasons)}")
        banner_detail = doc.waiting_detail.strip() or ", ".join(doc.waiting_on) or ", ".join(reasons)
        top_parts.append(f"> [!IMPORTANT]\n> **Draft — waiting on:** {_clean_cell(banner_detail, 300)}")

    table = "\n".join([
        "| Field | Value |",
        "|---|---|",
        f"| **Status** | {status_val} |",
        f"| **Kind** | `{_clean_cell(kind, 40)}` |",
        f"| **Waiting on** | {waits_val} |",
        f"| **Sensitive** | {sensitive_val} |",
        f"| **Evidence** | {evidence_val} |",
        f"| **Dependencies** | {deps_val} |",
        f"| **ADR** | {adr_val} |",
        f"| **Origin** | {origin_val} |",
    ])
    top_parts.append(table)
    return "\n\n".join(top_parts)


def draft_detail(body: str | None) -> str:
    """Short human-readable reason why a PR is a draft, from its v1 schema or Draft: line (empty if none)."""
    parsed = parse_pr_body(body)
    parts: list[str] = []
    if parsed.draft_reasons:
        parts.append(", ".join(sorted(parsed.draft_reasons)))
    if parsed.waiting_on:
        waits = ", ".join(parsed.waiting_on[:4])
        if waits not in parts:
            parts.append(waits)
    return ": ".join(parts) if len(parts) == 2 else (parts[0] if parts else "")


def render_pr_body(doc: PrDocument, *, max_chars: int = 0) -> str:
    """Render a v1 structured PR body, screened for secrets. When *max_chars* > 0, trims summary first."""
    head = render_pr_header(doc)

    tail_sections: list[str] = []
    if doc.finding.strip():
        tail_sections.append(f"## Finding\n\n{doc.finding.strip()}")
    if doc.verification.strip():
        tail_sections.append(f"## Verification\n\n{doc.verification.strip()}")
    packs_body = _strip_audit_packs_heading(doc.audit_packs_markdown)
    if packs_body:
        tail_sections.append(f"## Audit packs\n\n{packs_body}")
    if doc.risks.strip():
        tail_sections.append(f"## Risks & Follow-ups\n\n{doc.risks.strip()}")
    for sec_title, sec_body in doc.extra_sections:
        if sec_title.strip() and sec_body.strip():
            # Preserve an explicit markdown heading level (e.g. "### Finding") when supplied.
            prefix = "" if sec_title.lstrip().startswith("#") else "## "
            tail_sections.append(f"{prefix}{sec_title.strip()}\n\n{sec_body.strip()}")
    if doc.footer.strip():
        tail_sections.append(doc.footer.strip())

    tail = ("\n\n" + "\n\n".join(tail_sections)) if tail_sections else ""
    summary = doc.summary.strip() or "(no summary provided)"
    summary_prefix = "\n\n## Summary\n\n"

    if max_chars > 0:
        room = max_chars - len(head) - len(summary_prefix) - len(tail)
        if room < len(summary):
            summary = (summary[: max(0, room - 1)].rstrip() + "…") if room > 0 else ""

    rendered = head + (summary_prefix + summary if summary else "") + tail
    return secret_screen.redact(rendered, where="pr body")


def render_issue_body(doc: IssueDocument) -> str:
    """Render a v1 structured GitHub issue body, screened for secrets."""
    itype = doc.type.strip().lower() if doc.type.strip() else "enhancement"
    priority_val = f"`{_clean_cell(doc.priority.strip(), 16)}`" if doc.priority.strip() else "`unset`"
    areas_val = _code_list(doc.areas, empty="`none`")
    status_val = _clean_cell(doc.status.strip() or "open", 120)
    blocked_val = _code_list(doc.blocked_by)
    linked_val = _code_list(doc.linked)

    parts: list[str] = [ISSUE_SCHEMA_MARKER]
    if doc.blocked_by or status_val.lower().startswith("parked"):
        reason = ", ".join(doc.blocked_by) if doc.blocked_by else status_val
        parts.append(f"> [!WARNING]\n> **Blocked / Parked:** {_clean_cell(reason, 300)}")

    parts.append("\n".join([
        "| Field | Value |",
        "|---|---|",
        f"| **Type** | `{_clean_cell(itype, 40)}` |",
        f"| **Priority** | {priority_val} |",
        f"| **Area** | {areas_val} |",
        f"| **Status** | {status_val} |",
        f"| **Blocked by** | {blocked_val} |",
        f"| **Linked** | {linked_val} |",
    ]))

    parts.append(f"## Problem\n\n{doc.problem.strip() or '(no description provided)'}")
    for sec_title, sec_body in doc.extra_sections:
        if sec_title.strip() and sec_body.strip():
            prefix = "" if sec_title.lstrip().startswith("#") else "## "
            parts.append(f"{prefix}{sec_title.strip()}\n\n{sec_body.strip()}")
    if doc.acceptance_criteria:
        boxes = "\n".join(
            item if item.lstrip().startswith("- [") else f"- [ ] {item.strip()}"
            for item in doc.acceptance_criteria
            if item and item.strip()
        )
        if boxes:
            parts.append(f"## Acceptance criteria\n\n{boxes}")
    if doc.references:
        refs = "\n".join(f"- {r.strip()}" for r in doc.references if r and r.strip())
        if refs:
            parts.append(f"## References\n\n{refs}")
    if doc.footer.strip():
        parts.append(doc.footer.strip())

    return secret_screen.redact("\n\n".join(parts), where="issue body")


# ── Parsing ──────────────────────────────────────────────────────────────────

def parse_pr_body(body: str | None) -> ParsedPr:
    """Parse structured PR metadata from *body*; returns ``version=0`` for legacy free-form PRs."""
    text = body or ""
    m_ver = _PR_MARKER_RE.search(text)
    version = int(m_ver.group(1)) if m_ver else 0
    m_draft = _DRAFT_LINE_RE.search(text)
    has_draft_line = m_draft is not None
    draft_reasons = (
        frozenset(w for w in re.split(r"[\s,;]+", m_draft.group(1).strip().strip("*`").lower()) if w)
        if m_draft
        else frozenset()
    )
    has_alert = bool(_ALERT_RE.search(text))
    fields = _parse_top_table(text) if version else {}
    sections = _parse_sections(text)

    waiting_on = _norm_tokens(fields.get("Waiting on", ""))
    sensitive_raw = fields.get("Sensitive", "")
    sensitive_tokens = tuple(
        t for t in _norm_tokens(sensitive_raw) if t.lower() not in ("yes", "no")
    )
    if not sensitive_tokens and sensitive_raw.strip().strip("`").lower().startswith("yes"):
        sensitive_tokens = ("sensitive",)
    dependencies = _norm_tokens(fields.get("Dependencies", ""))

    return ParsedPr(
        version=version,
        fields=fields,
        draft_reasons=draft_reasons,
        has_draft_line=has_draft_line,
        has_alert_banner=has_alert,
        waiting_on=waiting_on,
        sensitive=sensitive_tokens,
        dependencies=dependencies,
        sections=sections,
    )


def parse_issue_body(body: str | None) -> ParsedIssue:
    """Parse structured issue metadata from *body* (v1 table or GitHub Issue Form ``### <Label>``)."""
    text = body or ""
    m_ver = _ISSUE_MARKER_RE.search(text)
    version = int(m_ver.group(1)) if m_ver else 0
    fields = _parse_top_table(text) if version else {}
    sections = _parse_sections(text)
    return ParsedIssue(version=version, fields=fields, sections=sections)


# ── Validation ───────────────────────────────────────────────────────────────

def validate_pr_body(
    body: str | None,
    *,
    is_draft: bool = False,
    labels: Iterable[str] = (),
    commit_messages: Iterable[str] = (),
) -> ValidationResult:
    """Validate a PR body against schema v1 and cross-check draft state, labels and pack trailers."""
    text = body or ""
    parsed = parse_pr_body(text)
    errors: list[str] = []
    warnings: list[str] = []
    label_set = {str(lb).strip().lower() for lb in labels if str(lb).strip()}

    if parsed.version == 0:
        errors.append(f"missing schema marker {PR_SCHEMA_MARKER!r} and top metadata table")
        if is_draft and not parsed.has_draft_line:
            warnings.append("draft PR has no 'Draft: <reason>' line explaining why it is a draft")
        return ValidationResult(ok=False, version=None, errors=tuple(errors), warnings=tuple(warnings))

    for req in PR_REQUIRED_FIELDS:
        if req not in parsed.fields or not parsed.fields[req].strip():
            errors.append(f"missing required metadata row: {req}")

    kind_val = parsed.fields.get("Kind", "").strip().strip("`").lower()
    if kind_val and kind_val not in PR_KINDS:
        errors.append(f"unknown Kind {kind_val!r}; expected one of {', '.join(PR_KINDS)}")

    status_raw = parsed.fields.get("Status", "").strip().lower()
    if is_draft:
        if status_raw and not status_raw.startswith("`draft`") and not status_raw.startswith("draft"):
            errors.append(f"PR is a draft on GitHub, but Status row says {parsed.fields.get('Status')!r}")
        if not parsed.has_draft_line:
            errors.append("draft PR must include a standalone '**Draft:** <reason>' line (evidence, sensitive, blocked)")
        else:
            bad_reasons = sorted(r for r in parsed.draft_reasons if r not in DRAFT_REASONS)
            if not parsed.draft_reasons:
                errors.append("Draft: line names no reason (expected evidence, sensitive, or blocked)")
            elif bad_reasons:
                warnings.append(f"non-standard Draft: reason(s): {', '.join(bad_reasons)}")
        if not parsed.has_alert_banner:
            warnings.append("draft PR is missing a top '> [!IMPORTANT]' callout banner")
        if not parsed.waiting_on:
            errors.append("draft PR must list at least one blocker in the 'Waiting on' row")
    else:
        if status_raw and not status_raw.startswith("`ready`") and not status_raw.startswith("ready"):
            errors.append(f"PR is ready for review on GitHub, but Status row says {parsed.fields.get('Status')!r}")
        if parsed.has_draft_line:
            errors.append("ready PR must not carry a 'Draft:' line")

    sensitive_yes = parsed.fields.get("Sensitive", "").strip().strip("`").lower().startswith("yes")
    if sensitive_yes:
        if "awaiting-evidence" in label_set:
            errors.append("sensitive PR must not carry the 'awaiting-evidence' label")
        if not is_draft and "needs-human" not in label_set:
            warnings.append("sensitive PR is ready for review without a 'needs-human' label")

    waiting_evidence = any(
        w.lower() in ({*EVIDENCE_WAIT_REASONS, "awaiting-evidence"}) for w in parsed.waiting_on
    )
    if waiting_evidence and not sensitive_yes and not ({"needs-evidence", "awaiting-evidence"} & label_set):
        warnings.append("Waiting on names missing evidence, but neither 'needs-evidence' nor 'awaiting-evidence' label is set")

    if "Summary" not in parsed.sections and "What" not in parsed.sections and "What changed" not in parsed.sections:
        warnings.append("PR body has no '## Summary' section")

    has_pack_trailer = any(trailers.pack_ids(msg) for msg in commit_messages)
    audit_pack_headings = len(re.findall(r"^#{2,3}[ \t]+Audit packs[ \t]*$", text, re.IGNORECASE | re.MULTILINE))
    if has_pack_trailer and audit_pack_headings == 0:
        errors.append("commits carry Pack: trailers, but PR body has no '## Audit packs' section")
    if audit_pack_headings > 1:
        errors.append(f"PR body contains duplicate 'Audit packs' headings ({audit_pack_headings})")

    return ValidationResult(ok=not errors, version=parsed.version, errors=tuple(errors), warnings=tuple(warnings))


def validate_issue_body(body: str | None) -> ValidationResult:
    """Validate an issue body against schema v1."""
    text = body or ""
    parsed = parse_issue_body(text)
    errors: list[str] = []
    warnings: list[str] = []

    if parsed.version == 0:
        errors.append(f"missing schema marker {ISSUE_SCHEMA_MARKER!r} and top metadata table")
        return ValidationResult(ok=False, version=None, errors=tuple(errors), warnings=tuple(warnings))

    for req in ISSUE_REQUIRED_FIELDS:
        if req not in parsed.fields or not parsed.fields[req].strip():
            errors.append(f"missing required metadata row: {req}")

    itype = parsed.fields.get("Type", "").strip().strip("`").lower()
    if itype and itype not in ISSUE_TYPES:
        errors.append(f"unknown Type {itype!r}; expected one of {', '.join(ISSUE_TYPES)}")

    prio = parsed.fields.get("Priority", "").strip().strip("`")
    if prio and prio.lower() != "unset" and prio not in ISSUE_PRIORITIES:
        warnings.append(f"non-standard Priority {prio!r}; expected one of {', '.join(ISSUE_PRIORITIES)}")

    if "Problem" not in parsed.sections:
        errors.append("issue body is missing a '## Problem' section")

    return ValidationResult(ok=not errors, version=parsed.version, errors=tuple(errors), warnings=tuple(warnings))
