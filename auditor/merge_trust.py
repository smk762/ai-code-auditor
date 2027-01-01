"""Merge trust from the server's own records, never from what the agent says (packs c37fa2ac16, 29591d0eb7).

``GET /audit/autonomy/decide?repo=&pr=`` used to take the change's class, paths, title and agent from the
caller, who took them from the commit trailers it wrote itself. An agent could name a low-risk class, leave an
irreversible path out, or sign as an agent with a better record. Now the answer is derived:

- **paths, title, draft**: the PR as GitHub has it (``awaiting_evidence.GitHubHub.pull``, the API's GitHub token,
  ``auditor/github_auth.py``). The paths are every file in the PR's diff.
- **packs and class**: ``validate_patch`` appends one line to ``reports/validated_changes.jsonl`` for each run
  that resolved a pack (:func:`record`): the :func:`fingerprint` of the change git made when it applied the patch
  (:func:`applied_diff`, never the text that was sent), the packs it resolved and their finding classes. A PR counts
  only those packs, and only when its diff has the same fingerprint as a run that resolved them. A ``Pack:`` trailer no such run backs counts for nothing.
- **agent**: the agent of the per-agent token (``auditor/agent_tokens.py``) that called validate_patch, as the
  server resolved it (``action_log.agent()``), never the request's ``agent`` or an ``Agent:`` trailer. A run
  made with the shared token names no agent and is passed over when an agent's run matches too (#503); with
  only such runs, or matching runs made by different agents, the agent is ``unknown`` (never promoted) and
  ``problem`` says which (:func:`credited_agent`). Agent ids are compared canonically (``trailers.parse_agent``), so
  two spellings of one agent never cancel. The nightly scope metrics credit merged PRs by the same rule
  (``trust_metrics.attribute``), so trust is earned and spent on one record.

Trailers stay display-only. Anything that can't be derived (no GitHub token, GitHub unreachable, a repo with no
GitHub mirror, a diff that can't be read, no resolving run with this fingerprint) is a :class:`Derived` with a
``problem``, and ``autonomy.decide_pr`` fails closed on it: never ``merge``.

The fingerprint keeps each file's path, its add/delete/rename/mode markers and its ``+``/``-`` lines in order,
and drops line numbers, hunk headers, context and ``index`` lines. The :func:`context_fingerprint` beside it adds the
unchanged lines git shows around each change, and where each hunk ends, so the same lines put among other lines don't
match. Places whose surrounding lines are equal too still read as one. A change still matches after ``dev`` moves under
it, until the branch merges a ``dev`` that changed the lines next to it: then it is validated again. GitHub's diff is
against the merge base, so nothing here sees what ``dev`` changed since. Decide needs both. A run recorded before the second one was kept (2026-12-20) matches no PR there; the
scope metrics still read it by the first. This file is merge policy (``autonomy.POLICY_PATHS``).

A binary file is written two ways: GitHub's PR diff (and a plain ``git diff``) says ``Binary files a/x and b/x
differ``, ``git diff --binary`` writes ``GIT binary patch`` and the data. Neither fingerprint sees the bytes (the
data lines aren't ``+``/``-`` lines), so a diff with a binary file matches only exactly (:func:`run_matches`): by
its :func:`binary_fingerprint`, which reads both forms as one ``binary`` marker per file, *and* by the post-image
blob sha of every binary file (:func:`binary_blobs`, ``deleted`` for a removed one). The run's shas are its patch's
full ``index`` lines, which validate_patch's ``git apply`` checks: it refuses a binary patch whose result doesn't
hash to them. The PR's come from GitHub's file list (``GitHubHub.pull``'s ``files``). Whatever can't be established
(a record without shas, a file list GitHub didn't serve or cut short, a path on one side only) is no match, so
``decide`` fails closed. A diff with no binary file matches by its plain fingerprint, as it always did.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor.diff_parser import split_lines
from auditor.kept_tests import why_not

logger = logging.getLogger(__name__)

RECORD_NAME = "validated_changes.jsonl"
_MARKERS = ("new file mode", "deleted file mode", "old mode", "new mode", "rename from", "rename to",
            "copy from", "copy to", "Binary files", "GIT binary patch")
_BINARY = ("Binary files", "GIT binary patch")  # the two ways a diff writes a changed binary file
_FULL_INDEX_RE = re.compile(r"^index (?:[0-9a-f]{40}|[0-9a-f]{64})\.\.([0-9a-f]{40}|[0-9a-f]{64})\b")
_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
DELETED = "deleted"
_HEADER_RE = re.compile(r'^diff --git "?a/(.+?)"? "?b/(.+?)"?$')
_HUNK_RE = re.compile(r"^@@ -[0-9]+(?:,([0-9]+))? \+[0-9]+(?:,([0-9]+))? @@")  # git's digits: \d takes any script's


class DiffError(ValueError):
    """A diff whose files can't all be named: nothing is derived from it."""


def _sections(diff: str) -> list[tuple[str, list[str]]]:
    """``(header, lines)`` per file of a ``git diff``/GitHub diff."""
    out: list[tuple[str, list[str]]] = []
    for line in split_lines(diff or ""):
        if line.startswith("diff --git "):
            out.append((line, []))
        elif out:
            out[-1][1].append(line)
        elif line.strip():
            # A patch with no "diff --git" headers (a bare ---/+++ diff) is read as one section.
            out.append(("", [line]))
    return out


_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}
_OCTAL_RE = re.compile(r"[0-3][0-7]{2}")


def _c_unquote(text: str) -> tuple[str, str]:
    """The C-quoted path git writes at the start of *text* (``"a/\\303\\251.py"``), decoded the way ``git apply``
    decodes it, and the text after its closing quote. Raises DiffError on a bad escape, no closing quote or bytes
    that aren't UTF-8: a path read one way here and another way by git would check the wrong file."""
    out = bytearray()
    i = 1
    while i < len(text):
        c = text[i]
        if c == '"':
            try:
                return out.decode("utf-8"), text[i + 1:]
            except UnicodeDecodeError:
                raise DiffError(f"quoted path isn't UTF-8: {text!r}"[:200]) from None
        if c == "\\":
            nxt = text[i + 1:i + 2]
            if nxt in _C_ESCAPES:
                out.append(_C_ESCAPES[nxt])
                i += 2
            elif _OCTAL_RE.fullmatch(text[i + 1:i + 4]):
                out.append(int(text[i + 1:i + 4], 8))
                i += 4
            else:
                raise DiffError(f"bad escape in quoted path {text!r}"[:200])
            continue
        out += c.encode("utf-8", "surrogateescape")
        i += 1
    raise DiffError(f"quoted path has no closing quote: {text!r}"[:200])


def _path_field(text: str) -> str:
    """The path in a ``---``/``+++``/``rename``/``copy`` line's value: C-quoted or plain, before any tab."""
    if text.startswith('"'):
        return _c_unquote(text)[0]
    # split on the TAB first: git writes one after an unquoted name, and a name's own spaces are part of the path
    return text.split("\t", 1)[0].rstrip("\r\n")


def _header_paths(header: str) -> list[str]:
    """Both paths of a ``diff --git`` header, each side C-quoted or plain; [] when it can't be split."""
    rest = header[len("diff --git "):]
    if rest.startswith('"'):
        a, tail = _c_unquote(rest)
        if not tail.startswith(" "):
            raise DiffError(f"can't split {header!r}"[:200])
        tail = tail[1:]
        b = _c_unquote(tail)[0] if tail.startswith('"') else tail
    elif rest.endswith('"') and (m := re.match(r'^(.*?) ("(?:[^"\\]|\\.)*")$', rest)):
        a, b = m.group(1), _c_unquote(m.group(2))[0]
    elif '"' in rest:  # git quotes any path with a quote in it: a stray one is a header we can't read
        raise DiffError(f"can't split {header!r}"[:200])
    elif m := _HEADER_RE.match(header):
        return [m.group(1), m.group(2)]
    else:
        return []
    if not (a.startswith("a/") and b.startswith("b/")):
        return []
    return [a[2:], b[2:]]


def _paths(header: str, lines: list[str]) -> list[str]:
    """Every repo path one file section changes (both sides of a rename). Raises DiffError when none."""
    found: list[str] = []
    old = new = 0  # hunk lines still to come on each side: body lines are content, never headers
    for ln in lines:
        if old > 0 or new > 0:
            if _HUNK_RE.match(ln):  # a body line starts with " ", "-", "+" or "\\": this hunk is cut short
                raise DiffError(f"a hunk in {header or lines[0]!r} is shorter than its header says"[:200])
            tag = ln[:1]
            old -= tag in (" ", "-", "")
            new -= tag in (" ", "+", "")
            continue
        if m := _HUNK_RE.match(ln):
            old, new = int(m.group(1) or 1), int(m.group(2) or 1)
            continue
        for prefix in ("rename from ", "rename to ", "copy from ", "copy to "):
            if ln.startswith(prefix):
                found.append(_path_field(ln[len(prefix):]))
        if ln.startswith(("--- ", "+++ ")):
            # unquoted before the tab split, so a quoted name followed by a tab and a timestamp loses no quote.
            # /dev/null is dropped below by an exact match, after this parse: a suffix test here also drops a
            # real path that merely ends in /dev/null (tools/dev/null) and misses a timestamped null device.
            p = _path_field(ln[4:])
            found.append(p[2:] if p[:2] in ("a/", "b/") else p)
    if old > 0 or new > 0:  # what it swallowed could name another file
        raise DiffError(f"a hunk in {header or lines[0]!r} is shorter than its header says"[:200])
    if not found and header:
        found += _header_paths(header)
    found = [p for p in dict.fromkeys(found) if p and p != "/dev/null"]
    if not found:
        raise DiffError(f"can't name the file in {header or (lines[0] if lines else '')!r}"[:200])
    return found


def diff_paths(diff: str) -> list[str]:
    """Every path a diff changes, in order. Raises DiffError when a file in it can't be named."""
    return list(dict.fromkeys(p for h, lines in _sections(diff) for p in _paths(h, lines)))


def kept_tests(diff: str) -> frozenset[str]:
    """The test files *diff* changes that are shown to keep or strengthen their tests (:mod:`auditor.kept_tests`):
    what ``autonomy.sensitive_reason`` takes as *kept_tests*. Every gate that holds a diff asks here, so they agree.
    None when the diff can't be read, and never a file with two sections."""
    try:
        files = [(_paths(header, lines), header, lines) for header, lines in _sections(diff)]
    except DiffError:
        return frozenset()
    times = Counter(p for paths, _, _ in files for p in paths)
    return frozenset(paths[0] for paths, header, lines in files
                     if header and len(paths) == 1 and _header_paths(header) == [paths[0]] * 2
                     and times[paths[0]] == 1 and not why_not(paths[0], lines))


def _change_lines(lines: list[str], *, context: bool = False) -> list[str]:
    """Mode and rename markers, and every added or removed line inside a hunk. With *context*, also a hunk's start, its
    unchanged lines and git's "no newline at end of file" note.

    ``--- a/file`` and ``+++ b/file`` are headers and are dropped. A hunk line that removes ``-- note`` is
    written ``--- note``, and one that adds ``++ flag`` is written ``+++ flag``: those are content, kept once
    the loop is inside a hunk (after an ``@@`` line), not by whether the line starts with the header prefix."""
    keep: list[str] = []
    old = new = 0
    for ln in lines:
        if ln.startswith(_MARKERS):
            keep.append(ln)
        if old > 0 or new > 0:
            if ln[:1] in "+-" and ln:
                keep.append(ln)
            elif context:
                keep.append(ln or " ")  # an empty line is context whose space was stripped
            tag = ln[:1]
            old -= tag in (" ", "-", "")
            new -= tag in (" ", "+", "")
            continue
        if m := _HUNK_RE.match(ln):
            old, new = int(m.group(1) or 1), int(m.group(2) or 1)
            if context:
                keep.append("@@")
        elif context and ln.startswith("\\"):  # after the hunk's last line
            keep.append(ln)
    return keep


def change_lines(diff: str) -> Counter[tuple[str, str]]:
    """Every ``(path, added or removed line)`` a diff makes and how often, blank lines apart. What
    ``fix_records`` (#713) compares two diffs by; nothing here trusts it. Raises DiffError like :func:`fingerprint`."""
    return Counter((_paths(header, lines)[-1], ln) for header, lines in _sections(diff) for ln in _change_lines(lines)
                   if ln[1:].strip())


def fingerprint(diff: str, *, binary_marker: bool = False, context: bool = False) -> str:
    """The change a diff makes, independent of where its hunks sit (see the module docstring). "" for none.
    *binary_marker* reads either way of writing a binary file as one marker (:func:`binary_fingerprint`); *context*
    adds the lines around each change (:func:`context_fingerprint`)."""
    files = []
    for header, lines in _sections(diff):
        keep = _change_lines(lines, context=context)
        if binary_marker:
            keep = ["binary" if ln.startswith(_BINARY) else ln for ln in keep]
        # a NUL inside a line is doubled, so one line can't read as two; a line is never empty, so it stays unambiguous
        files.append("\0".join(["|".join(_paths(header, lines)), *(ln.replace("\0", "\0\0") for ln in keep)]))
    if not files:
        return ""
    return hashlib.sha256("\n\x1e".join(sorted(files)).encode("utf-8", "surrogateescape")).hexdigest()


def context_fingerprint(diff: str) -> str:
    """The :func:`fingerprint` with the unchanged lines around each change: where the change was made, by what is next to
    it, not by line number. Both sides' diffs show three such lines, git's and GitHub's default."""
    return fingerprint(diff, binary_marker=True, context=True)


def _binary_files(diff: str) -> list[tuple[str, bool, list[str]]]:
    """``(post-image path, deleted, lines)`` for each binary file of a diff."""
    out = []
    for header, lines in _sections(diff):
        if not any(ln.startswith(_BINARY) for ln in lines):
            continue
        renamed = next((_path_field(ln[len("rename to "):]) for ln in lines if ln.startswith("rename to ")), "")
        sides = _header_paths(header) if header else []
        out.append((renamed or (sides[1] if sides else ""), any(ln.startswith("deleted file mode") for ln in lines),
                    lines))
    return out


def binary_blobs(patch: str) -> dict[str, str] | None:
    """``{path: post-image blob sha, or "deleted"}`` for each binary file of a ``git diff --binary`` patch, from its
    full ``index`` line ({} for a patch with none). None when a binary file has no full sha or no path: nothing about
    its content can be shown, so it matches nothing."""
    out: dict[str, str] = {}
    for path, deleted, lines in _binary_files(patch):
        m = next((m for ln in lines if (m := _FULL_INDEX_RE.match(ln))), None)
        if not path or path in out:
            return None
        if deleted:
            out[path] = DELETED
        elif m:
            out[path] = m.group(1)
        else:
            return None
    return out


def pr_binary_blobs(diff: str, files: Any) -> dict[str, str] | None:
    """The same map for a PR: each binary file of its *diff* (GitHub's), with the blob sha GitHub's file list
    (*files*: ``[{filename, status, sha}]``) gives for it at the PR's head. None when *files* is missing, or a
    binary file isn't in it, has no full sha, or is removed on one side only."""
    if not isinstance(files, list):
        return None
    by = {str(f.get("filename") or ""): f for f in files if isinstance(f, dict)}
    out: dict[str, str] = {}
    for path, deleted, _ in _binary_files(diff):
        f = by.get(path)
        if not path or path in out or f is None or deleted != (f.get("status") == "removed"):
            return None
        sha = str(f.get("sha") or "")
        if not deleted and not _SHA_RE.match(sha):
            return None
        out[path] = DELETED if deleted else sha
    return out


def run_matches(rec: dict[str, Any], fp: str, cfp: str, bfp: str = "", blobs: dict[str, str] | None = None) -> bool:
    """Whether a recorded run is the change a diff with fingerprint *fp* makes. A diff with a binary file (*bfp* set)
    matches only by its binary fingerprint and the exact blob of every binary file (*blobs*, both sides complete and
    equal); its plain fingerprint, blind to the bytes, never does. A diff without one matches by *fp*. Either way the
    lines around the change must be the same (*cfp*, its :func:`context_fingerprint`)."""
    if not cfp or rec.get("context_fingerprint") != cfp:
        return False
    if bfp:
        rec_blobs = rec.get("binary_blobs")
        return (rec.get("binary_fingerprint") == bfp and bool(blobs) and isinstance(rec_blobs, dict)
                and rec_blobs == blobs)
    return bool(fp) and rec.get("fingerprint") == fp


def binary_fingerprint(diff: str) -> str:
    """The fingerprint with each binary file's content as one marker, whichever way the diff writes it, or "" for
    a diff with no binary file (its plain :func:`fingerprint` is the whole match)."""
    if not any(ln.startswith(_BINARY) for _, lines in _sections(diff) for ln in lines):
        return ""
    return fingerprint(diff, binary_marker=True)


def attempt_fingerprint(diff: str) -> str:
    """What a pack's attempt keeps of the change it ran on, and a PR's diff is compared with to label it. A binary file
    is one marker, since git's diff and GitHub's write it differently. For labels only, never for merge trust."""
    return fingerprint(diff, binary_marker=True)


# As GitHub's PR diff and the mirror's (trust_metrics.merged_diff) are made: no config or driver of the tree's counts.
_GIT_DIFF = ("-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "-c", "diff.algorithm=default",
             "-c", "core.quotePath=true", "diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv", "-M",
             "--binary", "--full-index", "-U3", "--inter-hunk-context=0", "HEAD", "--")
# For a reader of the code, not a match: every file as text whatever the tree's attributes say, a move as its lines.
_GIT_READ = ("diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--text",
             "--ignore-space-at-eol", "--src-prefix=a/", "--dst-prefix=b/", "HEAD", "--")
# As sent first. Whitespace repair only for a patch that doesn't apply as sent (one whose context lost its trailing
# blanks on the way here).
APPLY_MODES = ("--whitespace=nowarn", "--whitespace=fix")
REPAIRED_NOTE = ("not recorded for merge trust: the patch applied only after git repaired its whitespace, so what was "
                 "tested may differ from your branch. Send `git diff --binary` byte for byte (trailing blanks and "
                 "carriage returns kept) and validate again.")
NO_DIFF_NOTE = "not recorded for merge trust: git could not make the diff of the applied patch"


def apply_patch(tree: Path, patch_file: Path) -> tuple[str, str]:
    """``git apply`` *patch_file* to *tree*. ``(mode, "")``, the :data:`APPLY_MODES` entry that worked, or
    ``("", error)`` (the first mode's): git apply is all or nothing, so a failed mode leaves the tree as it was."""
    error = ""
    for mode in APPLY_MODES:
        try:
            r = subprocess.run(["git", "apply", mode, str(patch_file)], cwd=tree, capture_output=True, timeout=120)
        except subprocess.TimeoutExpired:
            err_msg = f"git apply timed out after 120 seconds ({mode})"
            error = error or err_msg
            continue
        if r.returncode == 0:
            return mode, ""
        error = error or r.stderr.decode("utf-8", "replace").strip() or "git apply failed"
    return "", error


def applied_diff(tree: Path, patch_file: Path, mode: str, index: Path) -> str:
    """The change *patch_file* makes to *tree*'s ``HEAD``, as git writes it: what :func:`record` fingerprints. The text
    sent can hold lines git skips, or be repaired by *mode*, so it doesn't say what was tested.

    Made in an index of its own (*index*), from ``HEAD`` and the patch alone, so nothing a test wrote to the tree is in
    it. Call it before any of the patch's code has run: that could change the tree's ``.git``. "" when *tree* has no
    ``HEAD`` (not a git checkout) or git fails: nothing is then recorded, and decide fails closed."""
    env = {**os.environ, "GIT_INDEX_FILE": str(index), "LC_ALL": "C"}
    out = b""
    try:
        for args in (("read-tree", "HEAD"), ("apply", "--cached", mode, str(patch_file)), _GIT_DIFF):
            out = subprocess.run(["git", *args], cwd=tree, capture_output=True, timeout=120, check=True, env=env).stdout
    except (subprocess.SubprocessError, OSError) as exc:
        detail = (getattr(exc, "stderr", b"") or b"").decode("utf-8", "replace").strip()
        logger.warning("validate_patch: no applied diff, so nothing is recorded for merge trust: %s", detail or exc)
        return ""
    return out.decode("utf-8", "surrogateescape")  # by hand: text mode would turn a lone \r into a line break


def readable_diff(tree: Path, index: Path) -> str:
    """The change :func:`applied_diff` left in *index*, for the revert guard to read: no file is hidden as binary and a
    move shows its lines. Call it right after, before any of the patch's code has run. "" when git can't make it."""
    try:
        out = subprocess.run(["git", "-c", "core.quotePath=true", *_GIT_READ], cwd=tree, capture_output=True,
                             timeout=120, check=True, env={**os.environ, "GIT_INDEX_FILE": str(index), "LC_ALL": "C"})
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning("validate_patch: no readable diff, so the revert guard reads the patch as sent: %s", exc)
        return ""
    return out.stdout.decode("utf-8", "replace")


def _record_path(output_dir: str | Path | None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports") / RECORD_NAME


def record(output_dir: str | Path | None, *, repo: str, patch: str, agent: str, base_sha: str,
           packs: list[dict[str, str]], request: str = "") -> bool:
    """Append one validate_patch run that resolved *packs* (``[{id, class}]``). *patch* is the run's
    :func:`applied_diff`. *agent* is the token's agent
    (``action_log.agent()``) or "": never the request's own claim. Returns False when there is nothing to keep."""
    try:
        fp, cfp, bfp = fingerprint(patch), context_fingerprint(patch), binary_fingerprint(patch)
        blobs = binary_blobs(patch) if bfp else None
    except DiffError as exc:
        logger.info("validated change for %s not recorded: %s", repo, exc)
        return False
    if not fp or not packs:
        return False
    line = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "repo": repo, "fingerprint": fp,
            "context_fingerprint": cfp,
            **({"binary_fingerprint": bfp} if bfp else {}), **({"binary_blobs": blobs} if blobs else {}),
            "agent": agent or "", "base_sha": base_sha[:12], "packs": packs, **({"request": request} if request else {})}
    path = _record_path(output_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, sort_keys=True) + "\n")
    return True


def matching(output_dir: str | Path | None, repo: str, fp: str, cfp: str, bfp: str = "",
             blobs: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """The recorded runs for *repo* that made the change a diff with these fingerprints makes (:func:`run_matches`):
    *fp* and *cfp* for a text-only diff; for one with a binary file, *cfp*, *bfp* and every binary file's blob (*blobs*)."""
    out = []
    try:
        # strict-decode: a damaged record verifies nothing, so no merge trust comes from part of one
        lines = _record_path(output_dir).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):  # an unreadable record matches nothing: decide fails closed
        return []
    for raw in lines:
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("repo") != repo:
            continue
        if run_matches(rec, fp, cfp, bfp, blobs):
            out.append(rec)
    return out



def author_packs(output_dir: str | Path | None, repo: str, diff: str, author: str) -> list[str]:
    """Every pack a recorded run on the change *diff* makes resolved, whatever lines were around it (the
    :func:`fingerprint` and :func:`binary_fingerprint` only), as :func:`derive` counts them over all its runs: one left
    out would lower the tier of the diff validated next. [] where none of those runs is *author*'s, or one is another
    agent's: decide credits nobody with that change (:func:`credited_agent`), so the next diff isn't *author*'s either."""
    from auditor.trailers import parse_agent

    fp, bfp = fingerprint(diff), binary_fingerprint(diff)
    if not (fp and author):
        return []
    try:
        # strict-decode: a damaged record vouches for nothing, so no packs come from part of one
        lines = _record_path(output_dir).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    packs: dict[str, None] = {}
    agents: set[str] = set()
    for raw in lines:
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if (isinstance(rec, dict) and rec.get("repo") == repo and rec.get("fingerprint") == fp
                and str(rec.get("binary_fingerprint") or "") == bfp):
            agents.add(parse_agent(str(rec.get("agent") or "")))
            packs.update((str(p["id"]), None) for p in rec.get("packs") or [] if isinstance(p, dict) and p.get("id"))
    return list(packs) if agents - {""} == {author} else []

# ── the PR ───────────────────────────────────────────────────────────────────

class PrUnavailable(RuntimeError):
    """The PR couldn't be read from GitHub: nothing about it is derived."""


def github_slug(repo: str) -> str:
    """``owner/name`` of *repo* from the mirror config, or "" when it has no GitHub mirror."""
    from auditor.merge_poll import list_poll_targets

    return next((slug for name, slug in list_poll_targets() if name == repo), "")


def fetch_pr(repo: str, number: int) -> dict[str, Any]:
    """The PR from GitHub (``GitHubHub.pull``). Raises PrUnavailable for anything that stops it."""
    from auditor.awaiting_evidence import GitHubHub
    from auditor.github_auth import github_token

    slug = github_slug(repo)
    if not slug:
        raise PrUnavailable(f"{repo} has no GitHub mirror in the mirror config")
    token = github_token()
    if not token:
        raise PrUnavailable("the API has no GitHub token (GITHUB_TOKEN / GH_TOKEN)")
    try:
        return GitHubHub(token).pull(slug, number)
    except Exception as exc:
        raise PrUnavailable(f"GitHub: {type(exc).__name__}: {exc}"[:300]) from exc


@dataclass
class Derived:
    """What the server could establish about a PR or submitted patch. ``paths`` is None when unreadable."""
    pr: int
    paths: list[str] | None = None
    title: str = ""
    draft: bool = False
    head: str = ""
    packs: list[str] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)
    agent: str = ""
    problem: str = ""
    claimed_packs: list[str] = field(default_factory=list)  # Pack: trailers, display only
    claimed_agents: list[str] = field(default_factory=list)  # Agent: trailers, display only
    validated_at: str = ""
    fingerprint: str = ""
    context_fingerprint: str = ""
    kept_tests: frozenset[str] = frozenset()  # of ``paths``, from GitHub's diff (:func:`kept_tests`)

    def as_dict(self) -> dict[str, Any]:
        return {"pr": self.pr, "paths": self.paths, "title": self.title, "draft": self.draft, "head": self.head,
                "packs": self.packs, "classes": self.classes, "agent": self.agent or "unknown",
                "problem": self.problem,
                "unverified_claims": {"packs": [p for p in self.claimed_packs if p not in self.packs],
                                      "agents": [a for a in self.claimed_agents if a != self.agent]}}


def derive(repo: str, number: int, output_dir: str | Path | None = None,
           *, fetch: Callable[[str, int], dict[str, Any]] | None = None) -> Derived:
    """Everything decide needs about PR *number*, from GitHub and validate_patch's record (module docstring)."""
    from auditor import trailers

    d = Derived(pr=number)
    try:
        pr = (fetch or fetch_pr)(repo, number)
    except PrUnavailable as exc:
        d.problem = str(exc)
        return d
    diff = str(pr.get("diff") or "")
    try:
        paths, fp, bfp = diff_paths(diff), fingerprint(diff), binary_fingerprint(diff)
        cfp = context_fingerprint(diff)
    except DiffError as exc:
        d.problem = f"the PR's diff can't be read: {exc}"
        return d
    if not paths:
        d.problem = "GitHub returned no diff for the PR"
        return d
    d.kept_tests = kept_tests(diff)
    d.paths, d.title, d.draft, d.head = paths, str(pr.get("title") or ""), bool(pr.get("draft")), str(pr.get("head") or "")
    msgs = [str(m) for m in pr.get("messages") or []]
    d.claimed_packs = list(dict.fromkeys(p for m in msgs for p in trailers.pack_ids(m)))
    d.claimed_agents = list(dict.fromkeys(a for m in msgs for a in trailers.agents(m)))
    blobs = pr_binary_blobs(diff, pr.get("files")) if bfp else None
    runs = matching(output_dir, repo, fp, cfp, bfp, blobs)
    if not runs:
        d.problem = ("the PR changes a binary file whose content GitHub's file list doesn't confirm, so no run can "
                     "be matched to it" if bfp and blobs is None else
                     "no validate_patch run resolved a pack on this PR's diff (its fingerprint matches none, "
                     "or the lines around it differ from those it was validated in; merge `dev` into the branch, then "
                     "validate the exact diff the PR carries)")
        return d
    # Every class any of the runs gave a pack: one can be validated before it has its class and again after, and the
    # security class a later run names must be judged too. "" only for a pack no run gave a class.
    classes: dict[str, set[str]] = {}
    for run in runs:
        for p in run.get("packs") or []:
            if isinstance(p, dict) and p.get("id"):
                classes.setdefault(str(p["id"]), set()).add(str(p.get("class") or ""))
    d.packs = list(classes)
    d.classes = sorted({c for got in classes.values() for c in (got - {""} or got)})
    d.validated_at = max((str(r.get("at") or "") for r in runs), default="")
    d.fingerprint, d.context_fingerprint = fp, cfp
    d.agent, problem = credited_agent(runs)
    if not d.agent:
        d.problem = problem
    return d


def derive_patch(repo: str, patch: str, output_dir: str | Path | None = None,
                 *, title: str = "", message: str = "") -> Derived:
    """Establish server-verified facts about a submitted unified *patch* (no GitHub PR) from ``validated_changes.jsonl``."""
    from auditor import trailers

    d = Derived(pr=0, title=title)
    try:
        paths, fp, bfp = diff_paths(patch), fingerprint(patch), binary_fingerprint(patch)
        cfp = context_fingerprint(patch)
        blobs = binary_blobs(patch) if bfp else None
    except DiffError as exc:
        d.problem = f"the patch can't be read: {exc}"
        return d
    if not paths:
        d.problem = "the patch changes no files"
        return d
    d.paths, d.fingerprint, d.context_fingerprint = paths, fp, cfp
    subj = " ".join((title or "").strip().splitlines()[:1]).strip()
    msg = f"{subj or 'fix'}\n\n{message.strip()}" if message.strip() else title
    d.claimed_packs = list(dict.fromkeys(trailers.pack_ids(msg)))
    d.claimed_agents = list(dict.fromkeys(trailers.agents(msg)))
    if bfp and not blobs:
        d.problem = "the patch changes a binary file without full index blob SHAs, so no run can be matched to it"
        return d
    runs = matching(output_dir, repo, fp, cfp, bfp, blobs)
    if not runs:
        d.problem = ("no validate_patch run resolved a pack on this exact diff (its fingerprint or surrounding "
                     "context lines match no resolving run; validate the exact diff against current dev)")
        return d
    classes: dict[str, set[str]] = {}
    for run in runs:
        for p in run.get("packs") or []:
            if isinstance(p, dict) and p.get("id"):
                classes.setdefault(str(p["id"]), set()).add(str(p.get("class") or ""))
    d.packs = list(classes)
    d.classes = sorted({c for got in classes.values() for c in (got - {""} or got)})
    d.validated_at = max((str(r.get("at") or "") for r in runs), default="")
    d.agent, problem = credited_agent(runs)
    if not d.agent:
        d.problem = problem
    return d


def credited_agent(runs: list[dict[str, Any]]) -> tuple[str, str]:
    """``(agent, problem)`` for the validate_patch runs on one diff: the one agent whose token made them, else ""
    and why. A run with no agent (the shared token) vouches for nobody, so it can't cancel a run an agent's token
    made on the same diff (#503): re-validating with an agent token must be enough. Two different agents still
    cancel. Ids are compared canonically (``trailers.parse_agent``)."""
    from auditor.trailers import parse_agent

    agents = {parse_agent(str(r.get("agent") or "")) for r in runs} - {""}
    if len(agents) == 1:
        return agents.pop(), ""
    if agents:
        return "", f"the validate_patch runs on this diff were made by {len(agents)} different agents"
    return "", SHARED_TOKEN_ONLY


SHARED_TOKEN_ONLY = ("validated only without an agent token (the shared token), so no agent is credited: "
                     "re-run validate_patch on this exact diff with your own AI_AUDIT_AGENT_TOKEN")
