"""Structured PR and issue body schema (#1458): at-a-glance status card, canonical renderer, parser and validator.

Reviewers and automation should see why a PR is a draft, what it waits on, whether it touches a sensitive area,
its evidence state, and its dependencies at the very top of the body — never buried in prose.

Design principles:
* **Visible markdown is the single source of truth.** Only a lightweight version marker (``<!-- pr-schema:v1 -->`` /
  ``<!-- issue-schema:v1 -->``) is hidden; every field is parsed from the visible top table (with HTML comments and
  fenced code blocks stripped) so machine-read values never drift silently from what a person reads.
* **Aligned with the PR label vocabulary (#1456 / #1459).** Vocabulary constants come directly from
  :mod:`auditor.pr_labels`. Draft reasons (``evidence``, ``sensitive``, ``blocked``) are emitted on a standalone
  ``**Draft:** <reasons>`` line compatible with ``pr_labels.draft_reasons()``.
* **Safe for public repos (#128, #311, #759).** Every outbound field is screened by :mod:`auditor.secret_screen`
  *before* any truncation or cell quoting so a credential spanning a cut boundary is never leaked in part.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from auditor import pr_labels, secret_screen, trailers

PR_SCHEMA_MARKER = "<!-- pr-schema:v1 -->"
ISSUE_SCHEMA_MARKER = "<!-- issue-schema:v1 -->"

# ── Controlled vocabularies (sourced from auditor.pr_labels) ─────────────────

PR_KINDS: tuple[str, ...] = ("pack-fix", "class-guard", "feature", "bugfix", "docs", "chore")
DRAFT_REASONS: tuple[str, ...] = pr_labels.DRAFT_REASONS
EVIDENCE_WAIT_REASONS: tuple[str, ...] = tuple(sorted(pr_labels.EVIDENCE_REASONS))

ISSUE_TYPES: tuple[str, ...] = ("bug", "enhancement", "audit-finding", "class-guard", "ops-incident", "epic")
ISSUE_PRIORITIES: tuple[str, ...] = ("P0", "P1", "P2", "P3")

PR_REQUIRED_FIELDS: tuple[str, ...] = ("Status", "Kind", "Waiting on", "Sensitive", "Evidence")
ISSUE_REQUIRED_FIELDS: tuple[str, ...] = ("Type", "Status")

_PR_MARKER_RE = re.compile(r"<!--\s*pr-schema:v(\d+)\s*-->")
_ISSUE_MARKER_RE = re.compile(r"<!--\s*issue-schema:v(\d+)\s*-->")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_COMMENT_OPEN_RE = re.compile(r" {0,3}<!--")
_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_DRAFT_LINE_RE = re.compile(r"^[ \t]*\**Draft:\**[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)
_ALERT_RE = re.compile(r"^>[ \t]*\[!(?:IMPORTANT|WARNING|CAUTION|NOTE)\][ \t]*$", re.MULTILINE)
_TABLE_ROW_RE = re.compile(r"^\|\s*\**([^|\n*]+?)\**\s*\|\s*(.*?)\s*\|[ \t]*$")
_CELL_UNESCAPE_RE = re.compile(r"\\([\\|])")
_SECTION_RE = re.compile(r"^(#{2,3})[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_AUDIT_PACKS_HEAD_RE = re.compile(r"^\s*#{2,3}[ \t]+Audit packs[ \t]*\n+", re.IGNORECASE)
_NONE_VALUES = frozenset({"", "none", "no", "n/a", "-", "—"})
_CONTROL_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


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
    sections: dict[str, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class ParsedIssue:
    """Structured fields parsed from an issue body (v1 schema or GitHub Issue Form)."""
    version: int
    fields: dict[str, str] = field(default_factory=dict)
    sections: dict[str, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class ValidationResult:
    """Outcome of validating a PR or issue body against the schema."""
    ok: bool
    version: int | None
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


# ── Helpers ──────────────────────────────────────────────────────────────────

def _visible(text: str) -> str:
    return "".join(" " if unicodedata.category(ch) in _CONTROL_CATEGORIES else ch for ch in text)


def _redact(text: str, *, where: str) -> str:
    """Screen *text* for credentials before any truncation or quoting (#759)."""
    return secret_screen.redact(str(text or ""), where=where)


def _norm_newlines(text: str | None) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def _clean_inline(text: str, limit: int = 240, *, where: str = "schema text") -> str:
    """Single-line non-table text: secret-screened first, control chars stripped, bounded."""
    screened = _redact(text, where=where)
    one_line = " ".join(_visible(screened).split())
    if len(one_line) > limit:
        one_line = one_line[: max(0, limit - 1)].rstrip() + "…"
    return one_line


def _clean_cell(text: str, limit: int = 240, *, where: str = "schema cell") -> str:
    """Single-line table cell: secret-screened first, control chars stripped, escaped, then bounded.

    Backslashes are escaped before pipes, so a ``\\`` already in the text can't cancel the escape of the pipe
    after it or of the cell's closing delimiter. *limit* bounds the escaped output, and a cut never splits a pair.
    """
    escaped = _clean_inline(text, max(limit, 1) * 2, where=where).replace("\\", "\\\\").replace("|", "\\|")
    if len(escaped) <= limit:
        return escaped
    cut = escaped[: max(0, limit - 1)]
    trailing = len(cut) - len(cut.rstrip("\\"))
    if trailing % 2:
        cut = cut[:-1]  # drop the half of an escape pair
    return cut.rstrip() + "…"


def _code_cell(text: str, limit: int = 120, *, where: str = "schema cell") -> str:
    """Code-span table cell: secret-screened first, then safely quoted via ``trailers.code_span``."""
    return trailers.code_span(_redact(text, where=where), limit, table=True)


def _code_list(items: Sequence[str], *, empty: str = "`none`", where: str = "schema list") -> str:
    clean = [x.strip() for x in items if x and x.strip()]
    if not clean:
        return empty
    return ", ".join(_code_cell(x, 120, where=where) for x in clean)


def _fence_indent_columns(line: str) -> int:
    """Leading-whitespace width in columns: a space is 1, a tab advances to the next multiple of four."""
    col = 0
    for ch in line:
        if ch == " ":
            col += 1
        elif ch == "\t":
            col += 4 - (col % 4)
        else:
            break
    return col


def strip_comments_and_fences(text: str) -> str:
    """Remove fenced code blocks and HTML comments before structural parsing.

    Both are read in one pass, as CommonMark does: a fence line inside a comment opens no block, and a comment inside
    a fenced block is code. A ``<!--`` that nothing closes is no comment here, so the text after it still counts."""
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    in_comment = False
    lines = _norm_newlines(text).split("\n")
    last_close = max((i for i, line in enumerate(lines) if "-->" in line), default=-1)
    for i, line in enumerate(lines):
        if in_comment:
            in_comment = "-->" not in line
            out.append(line)
            continue
        if fence_char:
            stripped = line.lstrip(" ")
            # A tab expands to column 4, so a tab-indented line is indented >= 4 and never closes a fence.
            indent = _fence_indent_columns(line)
            body = stripped.rstrip(" \t")
            if indent <= 3 and len(body) >= fence_len and set(body) == {fence_char}:
                fence_char = ""
                fence_len = 0
            continue
        m = _FENCE_OPEN_RE.match(line)
        if m:
            tok = m.group(1)
            # Backtick info strings cannot contain backticks in CommonMark
            if tok[0] != "`" or "`" not in line[m.end():]:
                fence_char = tok[0]
                fence_len = len(tok)
                continue
        opened = _COMMENT_OPEN_RE.match(line)
        in_comment = bool(opened and "-->" not in line[opened.end():] and last_close > i)
        out.append(line)
    return _HTML_COMMENT_RE.sub("", "\n".join(out))


def _norm_tokens(raw: str) -> tuple[str, ...]:
    """Extract comma/semicolon-separated tokens (backticked or bare), dropping 'none'/'no'/'n/a'."""
    text = (raw or "").strip()
    if text.strip("`").lower() in _NONE_VALUES:
        return ()
    out: list[str] = []
    for part in re.split(r"[,;]+", text):
        tok = part.strip().strip("`").strip()
        if not tok or tok.lower() in _NONE_VALUES:
            continue
        if tok not in out:
            out.append(tok)
    return tuple(out)


def _strip_audit_packs_heading(markdown: str) -> str:
    """Remove a leading '## Audit packs' or '### Audit packs' heading so producers never emit double headings."""
    return _AUDIT_PACKS_HEAD_RE.sub("", _norm_newlines(markdown).strip()).strip()


def _infer_draft_reasons(doc: PrDocument) -> tuple[str, ...]:
    """Draft reasons in canonical order, deriving from sensitive/waiting_on when not supplied explicitly."""
    explicit = tuple(dict.fromkeys(r.strip().lower() for r in doc.draft_reasons if r and r.strip()))
    if explicit:
        return explicit
    inferred: list[str] = []
    waits_lower = {w.strip().lower() for w in doc.waiting_on if w and w.strip()}
    if waits_lower & ({*EVIDENCE_WAIT_REASONS, pr_labels.LEGACY_EVIDENCE, pr_labels.DRAFT_EVIDENCE}):
        inferred.append(pr_labels.DRAFT_EVIDENCE)
    if doc.sensitive or (waits_lower & pr_labels.TOUCHES):
        inferred.append(pr_labels.DRAFT_SENSITIVE)
    if any(w.startswith(("dep:", "blocked", "#")) or w in ("pre-merge-review", "human-review") for w in waits_lower):
        inferred.append(pr_labels.DRAFT_BLOCKED)
    if doc.draft and not inferred:
        inferred.append(pr_labels.DRAFT_BLOCKED)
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
        fields[key] = _CELL_UNESCAPE_RE.sub(r"\1", val)
    return fields


def _parse_sections(text: str) -> dict[str, list[str]]:
    """Split *text* into ``{heading: [body, ...]}`` for level-2 and level-3 markdown headings."""
    matches = list(_SECTION_RE.finditer(text))
    sections: dict[str, list[str]] = {}
    for idx, m in enumerate(matches):
        heading = m.group(2).strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        sections.setdefault(heading, []).append(text[start:end].strip())
    return sections


# ── Label derivation (aligned with #1456 / #1459) ────────────────────────────

def derive_labels(doc: PrDocument) -> tuple[str, ...]:
    """Expected ``needs-human`` / ``needs-evidence`` primary + secondary labels for *doc*."""
    out: list[str] = []

    def add(name: str) -> None:
        if name not in out:
            out.append(name)

    human_reasons: list[str] = []
    needs_human_only = False
    for s in doc.sensitive:
        tok = s.strip().lower()
        if tok in pr_labels.TOUCHES:
            human_reasons.append(tok)
        elif f"touches-{tok}" in pr_labels.TOUCHES:
            human_reasons.append(f"touches-{tok}")
        elif tok:
            human_reasons.append(pr_labels.TOUCHES_SECURITY)
    for w in doc.waiting_on:
        tok = w.strip().lower()
        if tok in pr_labels.HUMAN_REASONS and tok not in human_reasons:
            human_reasons.append(tok)
        elif tok == "human-review":
            needs_human_only = True
    if human_reasons or needs_human_only:
        add(pr_labels.NEEDS_HUMAN)
        for r in human_reasons:
            add(r)

    ev_reasons = [w.strip().lower() for w in doc.waiting_on if w.strip().lower() in pr_labels.EVIDENCE_REASONS]
    if not ev_reasons and any(w.strip().lower() == pr_labels.LEGACY_EVIDENCE for w in doc.waiting_on):
        ev_reasons = [pr_labels.TEST_ENV_ERROR]
    if ev_reasons:
        add(pr_labels.NEEDS_EVIDENCE)
        for r in ev_reasons:
            add(r)
    return tuple(out)


# ── Rendering ────────────────────────────────────────────────────────────────

def render_pr_header(doc: PrDocument, *, infer_reasons: bool = True) -> str:
    """Render the v1 marker, optional Draft line + alert banner, and top metadata table (secret-screened).

    With *infer_reasons* off, a draft whose document names no reason gets no ``Draft:`` line: code reads that line
    to decide whether a draft may be marked ready (``pr_labels.may_ready``), so only its author may write one
    (``auditor/pr_card.py``)."""
    if not doc.draft:
        reasons: tuple[str, ...] = ()
    elif infer_reasons:
        reasons = _infer_draft_reasons(doc)
    else:
        reasons = tuple(dict.fromkeys(r.strip().lower() for r in doc.draft_reasons if r and r.strip()))
    kind = doc.kind.strip().lower() if doc.kind.strip() else "feature"
    status_val = f"`draft` ({_code_list(reasons, empty='', where='pr status')})" if doc.draft and reasons else (
        "`draft`" if doc.draft else "`ready`"
    )
    waits_val = _code_list(doc.waiting_on, where="pr waiting_on")
    sensitive_val = (
        f"`yes` ({_code_list(doc.sensitive, empty='', where='pr sensitive')})" if doc.sensitive else "`no`"
    )
    evidence_val = _clean_cell(doc.evidence, where="pr evidence") if doc.evidence.strip() else "`none yet`"
    deps_val = _code_list(doc.dependencies, where="pr dependencies")
    adr_val = _clean_cell(doc.adr, where="pr adr") if doc.adr.strip() else "`n/a`"
    origin_val = _clean_cell(doc.origin, where="pr origin") if doc.origin.strip() else "`human`"

    top_parts: list[str] = []
    if doc.draft:
        # Clean first-line Draft: header compatible with pr_labels.draft_reasons() and fix_loop tests (#1459).
        clean_reasons = [_clean_cell(r, 40, where="pr draft_reasons") for r in reasons]
        if clean_reasons:
            top_parts.append(f"Draft: {', '.join(clean_reasons)}")
        top_parts.append(PR_SCHEMA_MARKER)
        banner_raw = (doc.waiting_detail.strip() or ", ".join(doc.waiting_on) or ", ".join(reasons)
                      or "not stated: its author should say what this draft waits for")
        top_parts.append(f"> [!IMPORTANT]\n> **Draft — waiting on:** {_clean_cell(banner_raw, 300, where='pr waiting_detail')}")
    else:
        top_parts.append(PR_SCHEMA_MARKER)

    table = "\n".join([
        "| Field | Value |",
        "|---|---|",
        f"| **Status** | {status_val} |",
        f"| **Kind** | {_code_cell(kind, 40, where='pr kind')} |",
        f"| **Waiting on** | {waits_val} |",
        f"| **Sensitive** | {sensitive_val} |",
        f"| **Evidence** | {evidence_val} |",
        f"| **Dependencies** | {deps_val} |",
        f"| **ADR** | {adr_val} |",
        f"| **Origin** | {origin_val} |",
    ])
    top_parts.append(table)
    return _redact("\n\n".join(top_parts), where="pr header")


def draft_detail(body: str | None) -> str:
    """Short canonical reason why a PR is a draft, from its v1 schema or canonical Draft: tokens (empty if none)."""
    parsed = parse_pr_body(body)
    canonical = [r for r in DRAFT_REASONS if r in parsed.draft_reasons]
    parts: list[str] = []
    if canonical:
        parts.append(", ".join(canonical))
    if parsed.waiting_on:
        waits = ", ".join(parsed.waiting_on[:4])
        if waits not in parts:
            parts.append(waits)
    joined = ": ".join(parts) if len(parts) == 2 else (parts[0] if parts else "")
    return _clean_inline(joined, 140, where="pr draft_detail") if joined else ""


def render_pr_body(doc: PrDocument, *, max_chars: int = 0) -> str:
    """Render a v1 structured PR body, screened for secrets before any truncation. When *max_chars* > 0, trims summary first."""
    head = render_pr_header(doc)

    tail_sections: list[str] = []
    if doc.finding.strip():
        tail_sections.append(f"## Finding\n\n{_redact(doc.finding.strip(), where='pr finding')}")
    if doc.verification.strip():
        tail_sections.append(f"## Verification\n\n{_redact(doc.verification.strip(), where='pr verification')}")
    packs_body = _strip_audit_packs_heading(_redact(doc.audit_packs_markdown, where="pr audit_packs"))
    if packs_body:
        tail_sections.append(f"## Audit packs\n\n{packs_body}")
    if doc.risks.strip():
        tail_sections.append(f"## Risks & Follow-ups\n\n{_redact(doc.risks.strip(), where='pr risks')}")
    for sec_title, sec_body in doc.extra_sections:
        if sec_title.strip() and sec_body.strip():
            # Preserve an explicit markdown heading level (e.g. "### Finding") when supplied.
            prefix = "" if sec_title.lstrip().startswith("#") else "## "
            tail_sections.append(
                f"{prefix}{_redact(sec_title.strip(), where='pr section')}\n\n"
                f"{_redact(sec_body.strip(), where='pr section')}"
            )
    if doc.footer.strip():
        tail_sections.append(_redact(doc.footer.strip(), where="pr footer"))

    tail = ("\n\n" + "\n\n".join(tail_sections)) if tail_sections else ""
    # Screen summary BEFORE max_chars truncation so a credential spanning the cut cannot leak its prefix (#759).
    summary = _redact(doc.summary.strip(), where="pr summary") or "(no summary provided)"
    summary_prefix = "\n\n## Summary\n\n"

    if max_chars > 0:
        room = max_chars - len(head) - len(summary_prefix) - len(tail)
        if room < len(summary):
            summary = (summary[: max(0, room - 1)].rstrip() + "…") if room > 0 else ""

    rendered = _redact(head + (summary_prefix + summary if summary else "") + tail, where="pr body")
    # Header plus tail can exceed the budget on their own; hard-cut the already-redacted body so max_chars holds.
    if max_chars > 0 and len(rendered) > max_chars:
        rendered = rendered[: max(0, max_chars - 1)].rstrip() + "…"
    return rendered


def render_issue_body(doc: IssueDocument) -> str:
    """Render a v1 structured GitHub issue body, screened for secrets before any truncation."""
    itype = doc.type.strip().lower() if doc.type.strip() else "enhancement"
    priority_val = _code_cell(doc.priority.strip(), 16, where="issue priority") if doc.priority.strip() else "`unset`"
    areas_val = _code_list(doc.areas, empty="`none`", where="issue areas")
    status_val = _clean_cell(doc.status.strip() or "open", 120, where="issue status")
    blocked_val = _code_list(doc.blocked_by, where="issue blocked_by")
    linked_val = _code_list(doc.linked, where="issue linked")

    parts: list[str] = [ISSUE_SCHEMA_MARKER]
    if doc.blocked_by or status_val.lower().startswith("parked"):
        reason = ", ".join(doc.blocked_by) if doc.blocked_by else doc.status.strip()
        parts.append(f"> [!WARNING]\n> **Blocked / Parked:** {_clean_cell(reason, 300, where='issue blocked')}")

    parts.append("\n".join([
        "| Field | Value |",
        "|---|---|",
        f"| **Type** | {_code_cell(itype, 40, where='issue type')} |",
        f"| **Priority** | {priority_val} |",
        f"| **Area** | {areas_val} |",
        f"| **Status** | {status_val} |",
        f"| **Blocked by** | {blocked_val} |",
        f"| **Linked** | {linked_val} |",
    ]))

    problem = _redact(doc.problem.strip(), where="issue problem") or "(no description provided)"
    parts.append(f"## Problem\n\n{problem}")
    for sec_title, sec_body in doc.extra_sections:
        if sec_title.strip() and sec_body.strip():
            prefix = "" if sec_title.lstrip().startswith("#") else "## "
            parts.append(
                f"{prefix}{_redact(sec_title.strip(), where='issue section')}\n\n"
                f"{_redact(sec_body.strip(), where='issue section')}"
            )
    if doc.acceptance_criteria:
        boxes = "\n".join(
            _redact(item, where="issue criterion")
            if item.lstrip().startswith("- [")
            else f"- [ ] {_redact(item.strip(), where='issue criterion')}"
            for item in doc.acceptance_criteria
            if item and item.strip()
        )
        if boxes:
            parts.append(f"## Acceptance criteria\n\n{boxes}")
    if doc.references:
        refs = "\n".join(f"- {_redact(r.strip(), where='issue ref')}" for r in doc.references if r and r.strip())
        if refs:
            parts.append(f"## References\n\n{refs}")
    if doc.footer.strip():
        parts.append(_redact(doc.footer.strip(), where="issue footer"))

    return _redact("\n\n".join(parts), where="issue body")


# ── Parsing ──────────────────────────────────────────────────────────────────

def parse_pr_body(body: str | None) -> ParsedPr:
    """Parse structured PR metadata from *body*; returns ``version=0`` for legacy free-form PRs."""
    text = _norm_newlines(body)
    m_ver = _PR_MARKER_RE.search(text)
    version = int(m_ver.group(1)) if m_ver else 0
    visible = strip_comments_and_fences(text)

    m_draft = _DRAFT_LINE_RE.search(visible)
    has_draft_line = m_draft is not None
    draft_reasons = (
        frozenset(w for w in re.split(r"[\s,;]+", m_draft.group(1).strip().strip("*`").lower()) if w)
        if m_draft
        else frozenset()
    )
    has_alert = bool(_ALERT_RE.search(visible))
    fields = _parse_top_table(visible) if version else {}
    sections = _parse_sections(visible)

    waiting_on = _norm_tokens(fields.get("Waiting on", ""))
    sensitive_raw = fields.get("Sensitive", "").strip()
    m_sens = re.match(r"^`?yes`?\s*\((.*)\)$", sensitive_raw, re.IGNORECASE)
    sensitive_tokens = tuple(
        t for t in _norm_tokens(m_sens.group(1) if m_sens else sensitive_raw) if t.lower() not in ("yes", "no")
    )
    if not sensitive_tokens and sensitive_raw.strip("`").lower().startswith("yes"):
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
    text = _norm_newlines(body)
    m_ver = _ISSUE_MARKER_RE.search(text)
    version = int(m_ver.group(1)) if m_ver else 0
    visible = strip_comments_and_fences(text)
    fields = _parse_top_table(visible) if version else {}
    sections = _parse_sections(visible)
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
    text = _norm_newlines(body)
    parsed = parse_pr_body(text)
    visible = strip_comments_and_fences(text)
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
        if pr_labels.LEGACY_EVIDENCE in label_set:
            errors.append(f"sensitive PR must not carry the '{pr_labels.LEGACY_EVIDENCE}' label")
        if not is_draft and pr_labels.NEEDS_HUMAN not in label_set:
            warnings.append(f"sensitive PR is ready for review without a '{pr_labels.NEEDS_HUMAN}' label")

    waiting_evidence = any(
        w.lower() in ({*EVIDENCE_WAIT_REASONS, pr_labels.LEGACY_EVIDENCE}) for w in parsed.waiting_on
    )
    if waiting_evidence and not sensitive_yes and not ({pr_labels.NEEDS_EVIDENCE, pr_labels.LEGACY_EVIDENCE} & label_set):
        warnings.append(
            f"Waiting on names missing evidence, but neither '{pr_labels.NEEDS_EVIDENCE}' nor "
            f"'{pr_labels.LEGACY_EVIDENCE}' label is set"
        )

    if "Summary" not in parsed.sections and "What" not in parsed.sections and "What changed" not in parsed.sections:
        warnings.append("PR body has no '## Summary' section")

    has_pack_trailer = any(trailers.pack_ids(msg) for msg in commit_messages)
    audit_pack_headings = len(re.findall(r"^#{2,3}[ \t]+Audit packs[ \t]*$", visible, re.IGNORECASE | re.MULTILINE))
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
