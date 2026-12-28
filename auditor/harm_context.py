"""What a person needs beside a harm candidate to label it (``auditor/harm_labels.py``): display only.

A candidate is a merged agent PR and a later ``fix:`` commit that names it. The commit's subject and the start of
its diff don't say whether the PR broke something, so each item also carries:

- **where the commit names the PR**: the paragraphs of its message that hold the reference. A passing mention reads
  as one at a glance, and it is the whole of what the matcher saw (``trust_metrics.classify_followups``);
- **the PR itself**: its title, its packs with their titles, and its own diff;
- **the packs' later history**: a pack of the PR that came back, and whether the later commit works the pack that
  reported it coming back;
- **the files both change**, and both diffs with those files first, so a cut diff ends in the files that matter
  least.

Nothing here decides anything: no label, rank or count reads this module, which is why it is not merge policy while
``harm_labels`` is. Every git read is of the repo's mirror, read-only. The commit message, both diffs, the file
paths and the titles are the scanned repo's text (or a model's text about it): untrusted data, and the long ones go
out inside :func:`auditor.untrusted.block`.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import subprocess
from pathlib import Path
from typing import Any

from auditor import untrusted

logger = logging.getLogger(__name__)

DIFF_LIMIT = 20000     # each of the two diffs
MESSAGE_LIMIT = 4000
FILES_LIMIT = 100
TITLE_LIMIT = 200
PACKS_LIMIT = 20
COMMITS_LIMIT = 30
_SHA_RE = re.compile(r"[0-9a-f]{7,64}")
_FILE_RE = re.compile(r"^diff --git a/.* b/(.*)$")
_PACK_LINE = re.compile(r"^Pack:[ \t]*(pack-[a-z0-9][a-z0-9-]*)[ \t]*$", re.MULTILINE | re.IGNORECASE)
_SHOW = ("-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "show", "--no-color", "--no-ext-diff",
         "--no-textconv", "-M")
_C_ESCAPES = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34}


def _c_unquote(s: str) -> str:
    """Decode git's C-quoted path to the real name."""
    if not (s.startswith('"') and s.endswith('"') and len(s) >= 2):
        return s
    body, out, i = s[1:-1], bytearray(), 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt in "01234567" and re.match(r"[0-7]{3}", body[i + 1:i + 4]):
                out.append(int(body[i + 1:i + 4], 8) & 0xFF)
                i += 4
                continue
            if nxt in _C_ESCAPES:
                out.append(_C_ESCAPES[nxt])
                i += 2
                continue
        out += ch.encode("utf-8", errors="surrogateescape")
        i += 1
    return out.decode("utf-8", errors="surrogateescape")


def _clean_path(raw: str, prefix: str = "") -> str:
    raw = raw.strip()
    if raw.startswith('"'):
        end = 1
        while end < len(raw):
            if raw[end] == "\\":
                end += 2
                continue
            if raw[end] == '"':
                break
            end += 1
        path = _c_unquote(raw[:end + 1])
    else:
        path = raw.split("\t", 1)[0].strip()
    if prefix and path.startswith(prefix):
        path = path[len(prefix):]
    return path


def _parse_header_path(header: str) -> str:
    if not header.startswith("diff --git "):
        return ""
    rest = header[len("diff --git "):].strip()
    if rest.startswith('"'):
        end = 1
        while end < len(rest):
            if rest[end] == "\\":
                end += 2
                continue
            if rest[end] == '"':
                break
            end += 1
        b_part = rest[end + 1:].strip()
        return _clean_path(b_part, "b/")
    if rest.endswith('"') and ' "b/' in rest:
        _, b_part = rest.rsplit(' "b/', 1)
        return _clean_path('"b/' + b_part, "b/")
    if rest.startswith("a/"):
        n = len(rest)
        if n % 2 == 1:
            half = (n - 1) // 2
            old, new = rest[:half], rest[half + 1:]
            if old.startswith("a/") and new.startswith("b/") and old[2:] == new[2:]:
                return old[2:]
        if rest.count(" b/") == 1:
            return rest.split(" b/", 1)[1]
    m = _FILE_RE.match(header)
    return m.group(1) if m else ""


def _section_path(lines: list[str]) -> str:
    # Only the header block: a hunk body's "+++ x" / "--- x" lines are file content, not headers.
    head: list[str] = []
    for line in lines:
        if line.startswith("@@"):
            break
        head.append(line)
    for line in head:
        if line.startswith(("rename to ", "copy to ")):
            return _clean_path(line.split(" ", 2)[2])
    for line in head:
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target != "/dev/null":
                return _clean_path(target, "b/")
    for line in head:
        if line.startswith("--- "):
            target = line[4:].strip()
            if target != "/dev/null":
                return _clean_path(target, "a/")
    return _parse_header_path(lines[0]) if lines else ""


def _utf8(text: str) -> str:
    """*text* with each byte that isn't UTF-8 (kept as a surrogate) replaced: JSON can't carry a surrogate."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _git(path: Path, *args: str, errors: str = "replace") -> str | None:
    try:
        got = subprocess.run(["git", "-C", str(path), *args], capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("git %s failed in %s: %s", args[0] if args else "", path, exc)
        return None
    return got.stdout.decode("utf-8", errors) if got.returncode == 0 else None


def split_files(diff: str) -> list[tuple[str, str]]:
    """``[(path, that file's part of the diff)]`` in the diff's own order. Text before the first file is dropped."""
    sections: list[list[str]] = []
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            sections.append([line])
        elif sections:
            sections[-1].append(line)
    return [(_section_path(lines), "\n".join(lines)) for lines in sections]


def _kind(path: str) -> int:
    """Code, then tests, then prose: the order a reader wants a cut diff in."""
    low = path.lower()
    if low.endswith((".md", ".rst", ".txt")):
        return 2
    return 1 if re.search(r"(^|/)(tests?|e2e|spec)(/|_)|[._]test\.|(^|/)conftest\.py$", low) else 0


def ordered(files: list[tuple[str, str]], first: set[str], *, limit: int = DIFF_LIMIT) -> str:
    """The files' diffs as one text, those in *first* ahead of the rest (and code
    before tests before prose in each), cut at *limit* with a line that says how
    much is left out."""
    text = "\n".join(part for _, part in sorted(files, key=lambda f: (f[0] not in first, _kind(f[0]))))
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… cut at {limit} of {len(text)} characters"


def named(message: str, number: int, slug: str = "") -> str:
    """The paragraphs of *message* that name PR *number*, as the matcher reads a reference."""
    if not number:
        return ""
    ref = re.compile(rf"(?<![\w/])(?:{re.escape(slug)})?#{number}\b")
    paras = [p.strip() for p in re.split(r"\n\s*\n", message.replace("\r\n", "\n"))]
    return "\n\n".join(p for p in paras if ref.search(p))


def _json(path: Path) -> dict[str, Any]:
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _pr_facts(output_dir: Path, url: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The PR as GitHub listed it (title, merge commit) and its row in the trust report (packs, what came back)."""
    from auditor.trust_metrics import PRS_CACHE_NAME

    listed: dict[str, Any] = next((p for p in _json(output_dir / PRS_CACHE_NAME).get("prs") or []
                   if isinstance(p, dict) and p.get("url") == url), {})
    row: dict[str, Any] = next((p for u in (_json(output_dir / "trust.json").get("by_unit") or {}).values()
                for p in u.get("prs") or [] if p.get("url") == url), {})
    return listed, row


def _title(output_dir: Path, pack_id: str) -> str:
    from auditor.agent_pack import load_pack

    return str(((load_pack(output_dir, pack_id) or {}).get("narrative") or {}).get("title") or "")[:TITLE_LIMIT]


def pr_commits(candidate: dict[str, Any], output_dir: str | Path, *,
               mirrors: dict[str, Path] | None = None) -> list[dict[str, Any]]:
    """The PR's own commits that fix packs (their ``Pack:`` trailers), oldest first, each with the files it changes.
    A hand-off asks for one commit per root cause, so this is what a label can name. Empty where the mirror can't say."""
    from auditor.repo_paths import mirror_paths

    out = Path(output_dir)
    listed, _ = _pr_facts(out, str(candidate.get("pr") or ""))
    merge_sha = str(listed.get("merge_sha") or "").lower()
    path = (mirrors if mirrors is not None else mirror_paths()).get(str(candidate.get("repo") or ""))
    if not path or not _SHA_RE.fullmatch(merge_sha):
        return []
    sep = secrets.token_hex(16)  # a message or a file name can hold any control character, but not this
    # ``--grep``, so the limit counts pack commits: without it, it drops the oldest before the trailers are read
    raw = _git(path, "log", "--reverse", "--no-merges", "--no-color", "--regexp-ignore-case",
               "--grep=^Pack:[[:space:]]*pack-", f"--max-count={COMMITS_LIMIT}", "--name-only", "-z",
               f"--format={sep}%H{sep}%s{sep}%B{sep}", f"{merge_sha}^1..{merge_sha}", "--", errors="surrogateescape")
    fields = iter((raw or "").split(sep)[1:])
    got = []
    for sha, subject, message, names in zip(fields, fields, fields, fields, strict=False):
        if ids := list(dict.fromkeys(_PACK_LINE.findall(message)))[:PACKS_LIMIT]:
            got.append({"sha": sha, "subject": _utf8(subject)[:TITLE_LIMIT], "packs": ids,
                        "files": [n.strip("\n") for n in names.split("\0") if n.strip("\n")]})
    return got


def full_fix(candidates: list[dict[str, Any]], candidate_id: str, fix: str, output_dir: str | Path, *,
             mirrors: dict[str, Path] | None = None) -> str:
    """The full sha of the PR commit a label names, from that sha or a prefix of 7 or more. "" when none is named.
    The sha the candidate's label already holds is taken as it is. Raises ValueError for an unknown candidate, or
    anything else that isn't one of its PR's pack commits."""
    fix = str(fix or "").strip().lower()
    if not fix:
        return ""
    row = next((c for c in candidates if c["id"] == candidate_id), None)
    if row is None:
        raise ValueError(f"no fix-forward candidate {candidate_id!r} in the trust report")
    if fix == row.get("fix"):  # checked when saved: a mirror that can't list it now must not block a relabel
        return fix
    match = [c["sha"] for c in pr_commits(row, output_dir, mirrors=mirrors)
             if len(fix) >= 7 and c["sha"].startswith(fix)]
    if len(match) != 1:
        raise ValueError(f"fix must be one of the PR's pack commits, got {fix!r}")
    return str(match[0])


def context(candidate: dict[str, Any], output_dir: str | Path, *,
            mirrors: dict[str, Path] | None = None, unread_as_none: bool = False) -> dict[str, Any]:
    """Everything above for one candidate (a row of ``harm_labels.candidates``). What can't be read (no mirror, a
    commit the mirror lacks, a PR the cache dropped) is left empty: the page says so, and the label is still the
    person's to give. With *unread_as_none*, ``pr_files`` and ``later_files`` are ``None`` when the diff could not be
    read and ``0`` when it was read and had no files."""
    from auditor.repo_paths import mirror_paths
    from auditor.trust_metrics import merged_diff

    out = Path(output_dir)
    url, sha = str(candidate.get("pr") or ""), str(candidate.get("sha") or "").lower()
    listed, row = _pr_facts(out, url)
    merge_sha = str(listed.get("merge_sha") or "").lower()
    path = (mirrors if mirrors is not None else mirror_paths()).get(str(candidate.get("repo") or ""))
    message, later, pr = "", None, None
    if path and _SHA_RE.fullmatch(sha):
        message = (_git(path, *_SHOW, "-s", "--format=%B", sha, "--") or "").strip()
        raw_later = _git(path, *_SHOW, "--format=", "--patch", sha, "--")
        later = split_files(raw_later) if raw_later is not None else None
    if path and _SHA_RE.fullmatch(merge_sha):
        raw_pr = merged_diff(path, merge_sha)
        pr = split_files(raw_pr) if raw_pr is not None else None
    shared = {f for f, _ in pr or ()} & {f for f, _ in later or ()}

    # every ``Pack:`` line, not only the last paragraph's (``trailers.parse``): a reader wants the ones a later
    # ``Co-Authored-By`` paragraph pushed out of the trailers too. Display only.
    later_ids = list(dict.fromkeys(_PACK_LINE.findall(message)))[:PACKS_LIMIT]
    back = {str(b.get("pack")): b for b in row.get("came_back") or [] if isinstance(b, dict)}
    packs = [{"id": pid, "title": _title(out, pid), "came_back": str((back.get(pid) or {}).get("kind") or ""),
              "later": str((back.get(pid) or {}).get("later") or ""),
              "later_in_commit": str((back.get(pid) or {}).get("later") or "") in later_ids}
             for pid in [str(x) for x in row.get("packs") or listed.get("pack_ids") or []][:PACKS_LIMIT]]
    later_names = {f for f, _ in later or ()}
    commits = [{"sha": c["sha"], "subject": c["subject"], "packs": c["packs"],
                "shared": len(later_names & set(c["files"]))} for c in pr_commits(candidate, out, mirrors=mirrors)]
    if len(message) > MESSAGE_LIMIT:
        message = message[:MESSAGE_LIMIT] + f"\n… cut at {MESSAGE_LIMIT} characters"
    return {
        "pr_title": str(listed.get("title") or "")[:TITLE_LIMIT],
        "named": untrusted.block(named(message, int(candidate.get("number") or 0), str(listed.get("slug") or ""))),
        "message": untrusted.block(message),
        "packs": packs,
        "commits": commits,
        "later_packs": [{"id": pid, "title": _title(out, pid)} for pid in later_ids],
        "shared_files": [_utf8(f) for f in sorted(shared)[:FILES_LIMIT]],
        "pr_files": (None if unread_as_none else 0) if pr is None else len(pr),
        "later_files": (None if unread_as_none else 0) if later is None else len(later),
        "pr_diff": untrusted.block(ordered(pr or [], shared)),
        "diff": untrusted.block(ordered(later or [], shared)),
    }
