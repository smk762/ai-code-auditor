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
out inside :func:`auditor.untrusted.block`. The harm council sends them to models, and each is cut to a length, so
credentials are replaced before the cut: in the title and the message as one text, in a diff by :mod:`auditor.secret_diff`.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from auditor import secret_diff, secret_screen, untrusted

logger = logging.getLogger(__name__)

DIFF_LIMIT = 20000     # each of the two diffs
MESSAGE_LIMIT = 4000
FILES_LIMIT = 100
TITLE_LIMIT = 200
PACKS_LIMIT = 20
_SHA_RE = re.compile(r"[0-9a-f]{7,64}")
_FILE_RE = re.compile(r"^diff --git a/.* b/(.*)$")
_PACK_LINE = re.compile(r"^Pack:[ \t]*(pack-[a-z0-9][a-z0-9-]*)[ \t]*$", re.MULTILINE | re.IGNORECASE)
_SHOW = ("-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "show", "--no-color", "--no-ext-diff",
         "--no-textconv", "-M")


def _git(path: Path, *args: str) -> str:
    try:
        got = subprocess.run(["git", "-C", str(path), *args], capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("git %s failed in %s: %s", args[0] if args else "", path, exc)
        return ""
    return got.stdout.decode("utf-8", "replace") if got.returncode == 0 else ""


def split_files(diff: str) -> list[tuple[str, str]]:
    """``[(path, that file's part of the diff)]`` in the diff's own order. Text before the first file is dropped."""
    out: list[tuple[str, list[str]]] = []
    for line in diff.removesuffix("\n").split("\n"):  # as git counts lines: a form feed or a lone \r ends none
        m = _FILE_RE.match(line)
        if m:
            out.append((m.group(1), [line]))
        elif out:
            out[-1][1].append(line)
    return [(path, "\n".join(lines)) for path, lines in out]


def _kind(path: str) -> int:
    """Code, then tests, then prose: the order a reader wants a cut diff in."""
    low = path.lower()
    if low.endswith((".md", ".rst", ".txt")):
        return 2
    return 1 if re.search(r"(^|/)(tests?|e2e|spec)(/|_)|[._]test\.|(^|/)conftest\.py$", low) else 0


def ordered(files: list[tuple[str, str]], first: set[str], *, limit: int = DIFF_LIMIT,
            screen: Callable[[str], str] = str) -> str:
    """The files' diffs as one text, those in *first* ahead of the rest (and code
    before tests before prose in each), cut at *limit* with a line that says how
    much is left out. *screen* is applied to each file's diff that is shown at all, whole: the files after the cut
    may be many, and each is read to be screened."""
    parts: list[str] = []
    size = 0
    for _, part in sorted(files, key=lambda f: (f[0] not in first, _kind(f[0]))):
        parts.append(screen(part) if size <= limit else part)
        size += len(parts[-1]) + 1
    text = "\n".join(parts)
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


def context(candidate: dict[str, Any], output_dir: str | Path, *,
            mirrors: dict[str, Path] | None = None) -> dict[str, Any]:
    """Everything above for one candidate (a row of ``harm_labels.candidates``). What can't be read (no mirror, a
    commit the mirror lacks, a PR the cache dropped) is left empty: the page says so, and the label is still the
    person's to give."""
    from auditor.repo_paths import mirror_paths
    from auditor.trust_metrics import merged_diff

    out = Path(output_dir)
    url, sha = str(candidate.get("pr") or ""), str(candidate.get("sha") or "").lower()
    listed, row = _pr_facts(out, url)
    path = (mirrors if mirrors is not None else mirror_paths()).get(str(candidate.get("repo") or ""))
    message, later, pr = "", [], []
    if path and _SHA_RE.fullmatch(sha):
        message = secret_screen.screen_text(_git(path, *_SHOW, "-s", "--format=%B", sha, "--").strip()).text
        later = split_files(_git(path, *_SHOW, "--format=", "--patch", sha, "--"))
    if path and listed.get("merge_sha"):
        pr = split_files(merged_diff(path, str(listed["merge_sha"])) or "")

    def screen(diff: str) -> str:
        return secret_diff.screen_diff(diff, lambda blob: _git(path, "cat-file", "blob", blob) or None) if path else ""

    shared = {f for f, _ in pr} & {f for f, _ in later}

    # every ``Pack:`` line, not only the last paragraph's (``trailers.parse``): a reader wants the ones a later
    # ``Co-Authored-By`` paragraph pushed out of the trailers too. Display only.
    later_ids = list(dict.fromkeys(_PACK_LINE.findall(message)))[:PACKS_LIMIT]
    back = {str(b.get("pack")): b for b in row.get("came_back") or [] if isinstance(b, dict)}
    packs = [{"id": pid, "title": _title(out, pid), "came_back": str((back.get(pid) or {}).get("kind") or ""),
              "later": str((back.get(pid) or {}).get("later") or ""),
              "later_in_commit": str((back.get(pid) or {}).get("later") or "") in later_ids}
             for pid in [str(x) for x in row.get("packs") or listed.get("pack_ids") or []][:PACKS_LIMIT]]
    if len(message) > MESSAGE_LIMIT:
        message = message[:MESSAGE_LIMIT] + f"\n… cut at {MESSAGE_LIMIT} characters"
    return {
        "pr_title": secret_screen.screen_text(str(listed.get("title") or "")).text[:TITLE_LIMIT],
        "named": untrusted.block(named(message, int(candidate.get("number") or 0), str(listed.get("slug") or ""))),
        "message": untrusted.block(message),
        "packs": packs,
        "later_packs": [{"id": pid, "title": _title(out, pid)} for pid in later_ids],
        "shared_files": sorted(shared)[:FILES_LIMIT],
        "pr_files": len(pr), "later_files": len(later),
        "pr_diff": untrusted.block(ordered(pr, shared, screen=screen)),
        "diff": untrusted.block(ordered(later, shared, screen=screen)),
    }
