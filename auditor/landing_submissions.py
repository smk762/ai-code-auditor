"""Stage 2 PR-free submissions, holds, and per-change views (#2660).

When ``direct_enabled`` is true in ``config/landing_queue.yaml`` (shipped ``false`` until Stage 1 clears its bar), an
agent with earned ``merge`` rank in ``LOW`` (or a live low-risk grant) submits a validated ``<= 100``-line ``LOW`` pack
fix to ``POST /audit/landing/submit`` instead of opening a GitHub PR:

1. **Gate** (``autonomy.decide_direct``): server-verified ``validate_patch`` run by the caller's own agent token on the
   exact diff, every pack ``LOW`` with real test evidence (no waiver, no lint-only), ``<= direct_max_added_lines`` added
   lines, zero sensitive / policy / workflow / code-owned paths, ``Pack:`` trailers matching the verified packs, and
   plain text unified diff hunks (binary, rename, and mode changes stay on the PR route).
2. **Hash-split trial** (:func:`trial_arm`): eligible fixes are split deterministically by
   ``sha256("<salt>:<sorted_packs>")`` between ``direct_land`` (treatment: queued here without per-change CI, tested
   once in a ``landing/<id>`` batch, and landed as one standalone commit on ``dev``) and ``control_pr`` (control:
   refused with ``route="pr"`` so the agent opens a normal Stage 1 PR).
3. **Hold & inspection**: a person can hold or release any unlanded submission (``POST /audit/landing/hold``) and view
   each submission's agent, packs, evidence, stage timestamps (``submitted``, ``validated``, ``queued``, ``tested``,
   ``landed``), whether a newer submission replaced it, and landed-commit history.
4. **No repeated validation.** Evidence is for the change and the lines around it, not for one ``dev`` commit, so a
   queued fix isn't validated again because ``dev`` moved: its batch's CI tests it on the ``dev`` it lands on. Lines that
   only shifted still apply (:func:`_places`). A fix that conflicts with ``dev`` leaves, and is taken again once after a
   newer ``validate_patch`` run (:data:`CONFLICT_TRIES`); after that it needs a PR. Fixes still queued when this is switched off go to PRs too (:func:`send_to_prs`).
5. **Per-commit trust record**: each landed submission writes one line to ``reports/landed_commits.jsonl``, which
   ``trust_metrics`` and ``autonomy`` read strictly alongside merged PRs so any revert or harmful fix-forward breaks
   the agent's harm run and demotes it back to ``pr``.

This file is merge policy (``protected_paths.MERGE_POLICY``).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import re
import subprocess
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from auditor import autonomy, fsutil, landing_entries, merge_trust, profile, repo_paths, server_merge, trailers
from auditor.diff_parser import split_lines
from auditor.textio import read_text_lenient

SUBMISSIONS_NAME = "landing_submissions.json"
SUBMISSIONS_LOCK = "landing_submissions.lock"
LANDED_COMMITS_NAME = "landed_commits.jsonl"
TrialArm = Literal["direct_land", "control_pr"]
CONFLICT_TRIES = 2  # times one fix may conflict with dev before it needs a PR
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SUB_ID_RE = re.compile(r"^sub-[0-9a-f]{12}$")
_HUNK_RE = re.compile(r"^@@ -([0-9]+)(?:,([0-9]+))? \+([0-9]+)(?:,([0-9]+))? @@")
_UNSUPPORTED_MARKERS = (
    "old mode ",
    "new mode ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "Binary files ",
    "GIT binary patch",
)


class PatchConflict(Exception):
    """The unified diff does not apply cleanly byte-for-byte to the target tree."""


class NeedsPr(PatchConflict):
    """Direct landing can't edit the target file, whatever the diff: validating it again won't help."""


@dataclass(frozen=True)
class FilePatch:
    path: str
    is_new: bool
    is_delete: bool
    hunks: tuple[tuple[int, int, int, int, tuple[str, ...]], ...]


def _is_safe_repo_path(path: str) -> bool:
    """True only for normalized repo-relative POSIX paths outside ``.git``."""
    if not path or path.startswith("/") or path.endswith("/") or any(c in path for c in ("\0", "\r", "\n", "\\")):
        return False
    parts = path.split("/")
    return all(part and part not in (".", "..", ".git") for part in parts)


def parse_text_patch(diff: str) -> list[FilePatch]:
    """Parse a plain text unified *diff* into exact line hunks. Refuses binary, rename, copy, CRLF, or non-100644 diffs."""
    if "\r" in (diff or ""):
        raise ValueError("direct landing requires LF unified diffs (CR/CRLF is not supported)")
    lines = split_lines(diff or "")
    sections: list[list[str]] = []
    for ln in lines:
        if ln.startswith("diff --git "):
            sections.append([ln])
        elif sections:
            sections[-1].append(ln)
        elif ln.strip():
            raise ValueError("patch lines before the first 'diff --git' header are not supported")
    if not sections:
        raise ValueError("patch has no file sections")

    out: list[FilePatch] = []
    seen_paths: set[str] = set()
    for sec in sections:
        hdr_paths = merge_trust._header_paths(sec[0])
        if len(hdr_paths) != 2 or hdr_paths[0] != hdr_paths[1] or not _is_safe_repo_path(hdr_paths[0]):
            raise ValueError(f"direct landing requires a safe single-path 'diff --git a/<p> b/<p>' header (got {sec[0][:80]!r})")
        hdr_path = hdr_paths[0]
        saw_new_mode = False
        saw_delete_mode = False
        saw_old_hdr = False
        saw_new_hdr = False
        old_is_null = False
        new_is_null = False
        hunks: list[tuple[int, int, int, int, tuple[str, ...]]] = []
        i = 1
        while i < len(sec):
            ln = sec[i]
            if any(ln.startswith(m) for m in _UNSUPPORTED_MARKERS):
                raise ValueError(f"direct landing supports plain text edits only (got {ln.split()[0]!r})")
            if ln.startswith("index "):
                parts = ln.strip().split()
                if len(parts) >= 3 and parts[2] != "100644":
                    raise ValueError(f"direct landing supports 100644 files only (got index mode {parts[2]!r})")
                i += 1
                continue
            if ln.startswith("new file mode "):
                if ln.strip() != "new file mode 100644":
                    raise ValueError(f"direct landing supports 100644 files only (got {ln.strip()!r})")
                saw_new_mode = True
                i += 1
                continue
            if ln.startswith("deleted file mode "):
                if ln.strip() != "deleted file mode 100644":
                    raise ValueError(f"direct landing supports 100644 files only (got {ln.strip()!r})")
                saw_delete_mode = True
                i += 1
                continue
            if ln.startswith("--- "):
                saw_old_hdr = True
                raw_old = merge_trust._path_field(ln[4:])
                if raw_old == "/dev/null":
                    old_is_null = True
                elif raw_old == f"a/{hdr_path}":
                    old_is_null = False
                else:
                    raise ValueError(f"'--- ' header {raw_old!r} does not match 'a/{hdr_path}'")
                i += 1
                continue
            if ln.startswith("+++ "):
                saw_new_hdr = True
                raw_new = merge_trust._path_field(ln[4:])
                if raw_new == "/dev/null":
                    new_is_null = True
                elif raw_new == f"b/{hdr_path}":
                    new_is_null = False
                else:
                    raise ValueError(f"'+++ ' header {raw_new!r} does not match 'b/{hdr_path}'")
                i += 1
                continue
            if m := _HUNK_RE.match(ln):
                old_start = int(m.group(1))
                old_count = int(m.group(2)) if m.group(2) is not None else 1
                new_start = int(m.group(3))
                new_count = int(m.group(4)) if m.group(4) is not None else 1
                i += 1
                rem_old, rem_new = old_count, new_count
                body: list[str] = []
                while i < len(sec) and (rem_old > 0 or rem_new > 0 or (i < len(sec) and sec[i].startswith("\\"))):
                    bln = sec[i]
                    tag = bln[:1]
                    if tag == "\\":
                        body.append(bln)
                        i += 1
                        continue
                    if tag == " ":
                        rem_old -= 1
                        rem_new -= 1
                    elif tag == "-":
                        rem_old -= 1
                    elif tag == "+":
                        rem_new -= 1
                    else:
                        raise ValueError(f"unexpected line inside hunk: {bln[:60]!r}")
                    body.append(bln)
                    i += 1
                if rem_old != 0 or rem_new != 0:
                    raise ValueError("truncated hunk in patch")
                hunks.append((old_start, old_count, new_start, new_count, tuple(body)))
                continue
            i += 1
        if saw_new_mode and saw_delete_mode:
            raise ValueError(f"conflicting new/deleted file mode headers for {hdr_path!r}")
        if saw_new_mode or saw_delete_mode:
            if saw_old_hdr and old_is_null != saw_new_mode:
                raise ValueError(f"new file header mismatch for {hdr_path!r}")
            if saw_new_hdr and new_is_null != saw_delete_mode:
                raise ValueError(f"deleted file header mismatch for {hdr_path!r}")
            if hunks and not (saw_old_hdr and saw_new_hdr):
                raise ValueError(f"missing '--- '/'+++ ' headers for {hdr_path!r}")
        else:
            if not (saw_old_hdr and saw_new_hdr) or old_is_null or new_is_null:
                raise ValueError(f"new/deleted '/dev/null' header requires an explicit 100644 file mode line for {hdr_path!r}")
        if hdr_path in seen_paths:
            raise ValueError(f"duplicate file section for {hdr_path!r}")
        if not hunks and not (saw_new_mode or saw_delete_mode):
            raise ValueError(f"section for {hdr_path!r} has no hunks")
        seen_paths.add(hdr_path)
        out.append(FilePatch(path=hdr_path, is_new=saw_new_mode, is_delete=saw_delete_mode, hunks=tuple(hunks)))

    try:
        derived_paths = merge_trust.diff_paths(diff)
    except merge_trust.DiffError as exc:
        raise ValueError(f"patch cannot be parsed by merge_trust: {exc}") from exc
    if [fp.path for fp in out] != derived_paths:
        raise ValueError("patch section paths do not match merge_trust.diff_paths")
    return out


def _split_keep_lines(content: str) -> tuple[list[str], bool]:
    """``(lines_without_newline, ended_with_newline)`` for exact unified-diff patching."""
    if not content:
        return [], False
    ended = content.endswith("\n")
    raw = content.split("\n")
    if ended:
        raw.pop()
    return [ln[:-1] if ln.endswith("\r") else ln for ln in raw], ended


def _places(old_lines: Sequence[str], fp: FilePatch) -> list[int]:
    """Where each hunk of *fp* starts in *old_lines*. The stated line numbers, when every hunk matches there (as
    ``git apply`` does, even if the same lines are elsewhere too). Else ``dev`` shifted the lines: each hunk must then
    match whole, its context included, in exactly one place. One that matches nowhere or in several is a conflict."""
    stated = [0 if start == 0 and count == 0 else start - 1 for start, count, *_ in fp.hunks]
    blocks = [[ln[1:] for ln in body if ln[:1] in (" ", "-")] for *_, body in fp.hunks]
    if all(old_lines[at:at + len(block)] == block for at, block in zip(stated, blocks, strict=True)):
        return stated
    places = []
    for (start, *_, body), block in zip(fp.hunks, blocks, strict=True):
        if not block:
            raise PatchConflict(f"{fp.path}: hunk at {start} has no lines to find it by")
        found = [i for i in range(len(old_lines) - len(block) + 1) if old_lines[i:i + len(block)] == block]
        if len(found) != 1:
            raise PatchConflict(f"{fp.path}: dev moved or changed its lines, and the hunk at line {start} matches "
                                f"{len(found) or 'no'} place{'s' if len(found) > 1 else ''}")
        if any(ln.startswith("\\") for ln in body) and found[0] + len(block) != len(old_lines):
            raise PatchConflict(f"{fp.path}: hunk at {start} ends the file, which has grown since")
        places.append(found[0])
    return places


def apply_file_patch(base_content: str | None, fp: FilePatch) -> str | None:
    """Apply *fp* byte-accurately to *base_content* (``None`` if missing), also where ``dev`` only shifted its lines
    (:func:`_places`). Returns new text or ``None`` if deleted."""
    if fp.is_new and base_content is not None:
        raise PatchConflict(f"{fp.path} already exists")
    if not fp.is_new and base_content is None:
        raise PatchConflict(f"{fp.path} does not exist on target tree")
    if base_content is not None and "\r" in base_content:
        raise NeedsPr(f"{fp.path} uses CR/CRLF line endings and requires a standard PR")

    old_lines, had_trailing_nl = _split_keep_lines(base_content or "")
    out_lines: list[str] = []
    cursor = 0
    trailing_nl = True if (fp.is_new and not fp.hunks) else had_trailing_nl
    last_added_or_ctx_no_nl = False

    places = _places(old_lines, fp)
    for h_idx, (old_start, old_count, _new_start, _new_count, body) in enumerate(fp.hunks):
        idx = places[h_idx]
        if idx < cursor or idx > len(old_lines):
            raise PatchConflict(f"{fp.path}: hunk at {old_start} out of range")
        if h_idx > 0 and idx == cursor:
            raise PatchConflict(f"{fp.path}: adjacent hunks touch and would merge under git diff -U3")
        non_bs = [b for b in body if not b.startswith("\\")]
        change_positions = [k for k, b in enumerate(non_bs) if b[:1] in ("+", "-")]
        if change_positions:
            lead_ctx = change_positions[0]
            trail_ctx = len(non_bs) - 1 - change_positions[-1]
            if h_idx == 0 and lead_ctx < 3 and idx != 0:
                raise PatchConflict(f"{fp.path}: hunk has {lead_ctx} < 3 leading context lines away from start of file")
            if h_idx > 0 and lead_ctx < 3:
                raise PatchConflict(f"{fp.path}: non-first hunk has {lead_ctx} < 3 leading context lines")
            if h_idx < len(fp.hunks) - 1 and trail_ctx < 3:
                raise PatchConflict(f"{fp.path}: non-final hunk has {trail_ctx} < 3 trailing context lines")
        else:
            trail_ctx = 3
        out_lines.extend(old_lines[cursor:idx])
        pos = idx
        prev_tag = ""
        old_no_nl = False  # the patch says the old file ends here, without a newline
        for bln in body:
            tag = bln[:1]
            text = bln[1:]
            if tag == "\\":
                old_no_nl = old_no_nl or prev_tag in (" ", "-")
                if prev_tag in ("+", " ") and pos == len(old_lines):
                    last_added_or_ctx_no_nl = True
                continue
            last_added_or_ctx_no_nl = False
            if tag in (" ", "-"):
                if pos >= len(old_lines) or old_lines[pos] != text:
                    raise PatchConflict(f"{fp.path}: context mismatch at line {pos + 1}")
                if tag == " ":
                    out_lines.append(text)
                pos += 1
            elif tag == "+":
                out_lines.append(text)
            prev_tag = tag
        if pos - idx != old_count:
            raise PatchConflict(f"{fp.path}: consumed {pos - idx} lines, expected {old_count}")
        if old_count and old_no_nl != (pos == len(old_lines) and not had_trailing_nl):
            raise PatchConflict(f"{fp.path}: dev changed whether the file ends with a newline")
        if change_positions and h_idx == len(fp.hunks) - 1 and trail_ctx < 3 and pos != len(old_lines):
            raise PatchConflict(
                f"{fp.path}: target file grew within 3 lines of hunk EOF ({trail_ctx} trailing context lines)"
            )
        cursor = pos
        if cursor == len(old_lines):
            trailing_nl = not last_added_or_ctx_no_nl

    out_lines.extend(old_lines[cursor:])
    if fp.is_delete:
        if out_lines:
            raise PatchConflict(f"{fp.path}: delete patch left {len(out_lines)} remaining lines")
        return None
    if not out_lines:
        return ""
    return "\n".join(out_lines) + ("\n" if trailing_nl else "")


def trial_arm(salt: str, packs: Sequence[str], share: float = 0.5) -> TrialArm:
    """Deterministic Stage 2 hash split (#2660): compares ``direct_land`` against ``control_pr`` on the same agents."""
    if share <= 0.0:
        return "control_pr"
    if share >= 1.0:
        return "direct_land"
    canonical = ",".join(sorted({str(p).strip() for p in packs if str(p).strip()}))
    digest = hashlib.sha256(f"{salt}:{canonical}".encode("utf-8")).digest()
    bucket = int.from_bytes(digest[:8], "big") / float(1 << 64)
    return "direct_land" if bucket < share else "control_pr"


def _store_raw(out: Path) -> dict[str, Any]:
    try:
        data = json.loads((out / SUBMISSIONS_NAME).read_bytes())
    except FileNotFoundError:
        return {"submissions": {}}
    if not isinstance(data, dict) or not isinstance(data.get("submissions"), dict):
        raise ValueError(f"{out / SUBMISSIONS_NAME} is not a valid submissions store")
    return data


@contextmanager
def _editing(output_dir: str | Path | None) -> Iterator[dict[str, dict[str, Any]]]:
    out = landing_entries.out_dir(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    with (out / SUBMISSIONS_LOCK).open("w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        whole = _store_raw(out)
        before = json.dumps(whole, sort_keys=True)
        subs: dict[str, dict[str, Any]] = whole["submissions"]
        yield subs
        if json.dumps(whole, sort_keys=True) != before:
            fsutil.atomic_write_text(out / SUBMISSIONS_NAME, json.dumps(whole, indent=1, sort_keys=True))


def _submission_id(repo: str, agent: str, fingerprint: str, base_sha: str) -> str:
    h = hashlib.sha256(f"{repo}|{agent}|{fingerprint}|{base_sha}".encode("utf-8")).hexdigest()[:12]
    return f"sub-{h}"


def _pack_evidence_summary(out: Path, packs: Sequence[str]) -> list[dict[str, Any]]:
    from auditor.agent_pack import load_pack

    rows: list[dict[str, Any]] = []
    for pid in packs:
        try:
            pk = load_pack(out, pid) or {}
        except (OSError, ValueError):
            pk = {}
        ver = pk.get("verification") if isinstance(pk, dict) else {}
        ev = ver.get("evidence") if isinstance(ver, dict) else {}
        if not isinstance(ev, dict):
            ev = {}
        rows.append({
            "pack": pid,
            "kind": str(ev.get("kind") or ""),
            "tool": str(ev.get("tool") or ""),
            "reason": str(ev.get("reason") or "")[:240],
            "at": str(ev.get("at") or ""),
        })
    return rows


def _pack_reopened_since(out: Path, pids: Iterable[str], landed_at: str) -> bool:
    """True only when an overlapping pack recorded a non-``resolved`` lifecycle event strictly after *landed_at*."""
    from auditor.agent_pack import load_pack

    if not landed_at:
        return False
    try:
        cut = landing_entries.when(landed_at)
    except ValueError:
        return False
    for pid in pids:
        try:
            pk = load_pack(out, pid) or {}
        except (OSError, ValueError):
            continue
        for h in (pk.get("status_history") or []) if isinstance(pk, dict) else ():
            if not isinstance(h, dict) or str(h.get("status") or "") == "resolved":
                continue
            try:
                if h.get("at") and landing_entries.when(h["at"]) > cut:
                    return True
            except ValueError:
                continue
    return False


def _mirror_codeowners(repo: str) -> str:
    """Read ``.github/CODEOWNERS`` (or ``CODEOWNERS`` / ``docs/CODEOWNERS``) from *repo*'s local mirror on ``dev``."""
    mirror = repo_paths.mirror_paths().get(repo)
    if mirror is None or not mirror.is_dir():
        return ""
    for ref in ("origin/dev", "dev", "HEAD"):
        for rel in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"):
            res = subprocess.run(
                ["git", "-C", str(mirror), "show", f"{ref}:{rel}"],
                capture_output=True,
                timeout=5,
                check=False,
            )
            if res.returncode == 0:
                return res.stdout.decode("utf-8", errors="replace")
    return ""


def _build_commit_message(title: str, body: str, packs: Sequence[str], evidence_kind: str, agent: str, sub_id: str) -> str:
    subj = " ".join((title or "").strip().splitlines()[:1]).strip().replace("[", "(").replace("]", ")")
    raw_lines = [
        ln
        for ln in (body or "").strip().splitlines()
        if not re.match(r"^\s*(?:Landing-Submission|Agent|Evidence)\s*:", ln, re.IGNORECASE)
    ]
    clean_body = "\n".join(raw_lines).strip()
    probe = f"{subj}\n\n{clean_body}" if clean_body else subj
    parsed_trailers = trailers.parse(probe)
    existing_packs = set(trailers.pack_ids(probe))
    trailer_lines: list[str] = []
    for pid in packs:
        if pid not in existing_packs:
            trailer_lines.append(f"Pack: {pid}")
    trailer_lines.append(f"Evidence: {evidence_kind or 'repro'}")  # what the server verified, never the body's word
    trailer_lines.append(f"Agent: {agent}")
    trailer_lines.append(f"Landing-Submission: {sub_id}")
    if clean_body:
        if parsed_trailers:
            lines = [subj, "", clean_body, *trailer_lines]
        else:
            lines = [subj, "", clean_body, *(["", *trailer_lines] if trailer_lines else [])]
    else:
        lines = [subj, *(["", *trailer_lines] if trailer_lines else [])]
    return "\n".join(lines) + "\n"


def _owned(codeowners: str, path: str) -> bool:
    return landing_entries.owned(codeowners, path)


def _conflicts(subs: Mapping[str, Mapping[str, Any]], repo: str, fingerprint: str,
               packs: Iterable[str]) -> tuple[int, str]:
    """``(times, when last)`` this fix left the queue because it conflicted with ``dev``: the same change, or any for the
    same packs, whoever sent it, since one updated to ``dev`` often has another fingerprint. Only since a fix for them
    last landed through the queue. One that landed by a PR doesn't end the count: the next fix then needs a PR too."""
    wanted = set(packs)
    same = [s for s in subs.values() if s.get("repo") == repo and (
        s.get("fingerprint") == fingerprint or wanted & set(s.get("packs") or []))]
    landed = max((at for s in same if (at := str((s.get("stages") or {}).get("landed") or ""))), default="")
    same = [s for s in same if not landed or _after(str((s.get("stages") or {}).get("submitted") or ""), landed)]
    return (max((int(s.get("conflicts") or 0) for s in same), default=0),
            max((str(s.get("conflicted_at") or "") for s in same), default=""))


def _after(at: str, then: str) -> bool:
    """Whether *at* is later than *then*. False when either can't be read."""
    try:
        return landing_entries.when(at) > landing_entries.when(then)
    except ValueError:
        return False


def _takes(cfg: landing_entries.Config, repo: str) -> bool:
    """Whether fixes for *repo* may land without a PR now."""
    return cfg.enabled and cfg.direct_enabled and repo in cfg.repos


def submit(
    repo: str,
    *,
    patch: str,
    base_sha: str,
    title: str,
    message: str = "",
    agent: str,
    output_dir: str | Path | None = None,
    cfg: landing_entries.Config | None = None,
    autonomy_cfg: autonomy.Config | None = None,
    codeowners: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Submit a single-commit PR-free fix for Stage 2 batch landing (#2660)."""
    profile.refuse("Stage 2 direct landing (merges suite commits on GitHub)")
    out = landing_entries.out_dir(output_dir)
    cfg = cfg or landing_entries.load_config()
    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    stamp = now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    codes: list[str] = []
    reasons: list[str] = []
    if not agent:
        return {
            "accepted": False,
            "route": "pr",
            "codes": ["no_agent_token"],
            "reasons": ["submit requires a work-scoped per-agent token"],
        }
    if not _takes(cfg, repo):
        why = (
            "Stage 2 PR-free direct landing is off in config/landing_queue.yaml (open a PR instead)"
            if not cfg.direct_enabled
            else f"the landing queue does not take direct submissions for {repo!r} (open a PR instead)"
        )
        return {
            "accepted": False,
            "route": "pr",
            "codes": ["direct_disabled"],
            "reasons": [why],
        }
    base_clean = (base_sha or "").strip().lower()
    if not _SHA_RE.fullmatch(base_clean):
        codes.append("invalid_base_sha")
        reasons.append("base_sha must be the full 40-character hex commit SHA the patch was validated on")
    subj = " ".join((title or "").strip().splitlines()[:1]).strip()
    if len(subj) < 5:
        codes.append("invalid_title")
        reasons.append("title must be a non-empty commit subject (from pr-summary)")
    try:
        parse_text_patch(patch)
    except ValueError as exc:
        codes.append("unsupported_patch_op")
        reasons.append(str(exc))

    decision = autonomy.decide_direct(
        repo,
        patch,
        title=subj,
        message=message,
        max_added_lines=cfg.direct_max_added_lines,
        output_dir=out,
        cfg=autonomy_cfg,
        now=now_dt,
    )
    if decision.agent and decision.agent != agent:
        codes.append("agent_mismatch")
        reasons.append(f"caller {agent!r} does not match the agent whose token validated this diff ({decision.agent!r})")
    codes.extend(c for c in decision.codes if c not in codes)
    reasons.extend(r for r in decision.reasons if r not in reasons)

    claimed_packs = (
        trailers.pack_ids(f"{subj or 'fix'}\n\n{message.strip()}") if message.strip() else list(decision.packs)
    )
    if claimed_packs and set(claimed_packs) != set(decision.packs):
        codes.append("pack_trailer_mismatch")
        reasons.append(
            f"message Pack: trailers {sorted(set(claimed_packs))} do not match validated packs {sorted(decision.packs)}"
        )

    try:
        owners_text = _mirror_codeowners(repo) if codeowners is None else codeowners
    except (OSError, subprocess.SubprocessError) as exc:  # unread isn't "no owners": refuse
        owners_text = ""
        codes.append("codeowners_unreadable")
        reasons.append(f"CODEOWNERS couldn't be read from the local mirror ({type(exc).__name__}): submit again, or open a PR")
    if owners_text and decision.paths:
        owned_hits = sorted(p for p in decision.paths if _owned(owners_text, p))
        if owned_hits:
            codes.append("code_owned")
            reasons.append(f"changes {owned_hits[0]}, which has a CODEOWNERS entry and requires a PR")

    sig_ok, sig_reason = server_merge.merge_signal(repo, out, now=now_dt)
    if not sig_ok:
        codes.append("no_merge_signal")
        reasons.append(f"CI merge signal not green for {repo}: {sig_reason}")

    conflicts, conflicted_at = _conflicts(_store_raw(out)["submissions"], repo, decision.fingerprint,
                                          decision.packs)
    if why_left := landing_entries.turned_away(repo, decision.fingerprint, output_dir=out):
        codes.append("left_queue")  # alone: out for good, so another validation would be wasted
        reasons.append(f"this patch already left the landing queue: {why_left}")
    elif conflicts >= CONFLICT_TRIES:
        codes.append("left_queue")
        reasons.append(f"this fix conflicted with dev {conflicts} times: open a PR for it")
    elif conflicted_at and not _after(decision.validated_at, conflicted_at):
        codes.append("needs_revalidation")
        reasons.append("this patch conflicted with dev: update it to current dev, run validate_patch on it once, then submit it again")

    if codes:
        return {
            "accepted": False,
            "route": "pr",
            "codes": codes,
            "reasons": reasons,
            "decision": decision.as_dict(),
        }

    arm = trial_arm(cfg.direct_trial_salt, decision.packs, cfg.direct_trial_share)
    if arm == "control_pr":
        return {
            "accepted": False,
            "route": "pr",
            "trial_arm": arm,
            "codes": ["trial_control_pr"],
            "reasons": ["assigned to the Stage 2 PR control arm by deterministic pack hash; open a standard PR"],
            "decision": decision.as_dict(),
        }

    sub_id = _submission_id(repo, agent, decision.fingerprint, base_clean)
    ev_rows = _pack_evidence_summary(out, decision.packs)
    ev_kind = ev_rows[0]["kind"] if ev_rows and ev_rows[0]["kind"] else "repro"
    commit_msg = _build_commit_message(subj, message, decision.packs, ev_kind, agent, sub_id)

    with _editing(out) as subs:
        pack_set_lookup = set(decision.packs)
        for old_id, old in subs.items():
            if old.get("repo") != repo or old.get("state") not in ("queued", "testing", "held", "landed"):
                continue
            overlaps = (
                old_id == sub_id
                or old.get("fingerprint") == decision.fingerprint
                or bool(set(old.get("packs") or []) & pack_set_lookup)
            )
            if not overlaps:
                continue
            if old.get("state") == "landed" and (
                old_id == sub_id or old.get("fingerprint") == decision.fingerprint
            ):
                return {
                    "accepted": True,
                    "route": "direct_land",
                    "trial_arm": arm,
                    "submission": decorate_submission(old, subs),
                }
            if old.get("state") == "landed":
                landed_at = str((old.get("stages") or {}).get("landed") or "")
                reopened = False
                if landed_at and decision.validated_at:
                    try:
                        reopened = (
                            landing_entries.when(decision.validated_at) > landing_entries.when(landed_at)
                            and _pack_reopened_since(out, set(old.get("packs") or []) & pack_set_lookup, landed_at)
                        )
                    except ValueError:
                        reopened = False
                if reopened:
                    continue
                return {
                    "accepted": False,
                    "route": "pr",
                    "codes": ["already_landed"],
                    "reasons": [
                        f"submission {old_id} already landed for overlapping packs at {old.get('commit_sha') or landed_at}"
                    ],
                    "decision": decision.as_dict(),
                    "submission": decorate_submission(old, subs),
                }
            if old.get("held") or old.get("state") == "held":
                hold_why = str(old.get("hold_reason") or "held by a person")
                return {
                    "accepted": False,
                    "route": "pr",
                    "codes": ["submission_held"],
                    "reasons": [f"submission {old_id} covering these packs is held by a person ({hold_why})"],
                    "decision": decision.as_dict(),
                    "submission": decorate_submission(old, subs),
                }
            if old.get("state") == "testing" and old_id != sub_id:
                return {
                    "accepted": False,
                    "route": "pr",
                    "codes": ["submission_testing"],
                    "reasons": [f"submission {old_id} covering these packs is currently in an active landing batch"],
                    "decision": decision.as_dict(),
                }
            if old.get("state") == "queued" and old.get("agent") != agent and old_id != sub_id:
                return {
                    "accepted": False,
                    "route": "pr",
                    "codes": ["submission_queued"],
                    "reasons": [
                        f"submission {old_id} by {old.get('agent')} is already queued for overlapping packs"
                    ],
                    "decision": decision.as_dict(),
                }
        existing = subs.get(sub_id)
        if existing and existing.get("state") in ("queued", "testing", "landed"):
            return {
                "accepted": True,
                "route": "direct_land",
                "trial_arm": arm,
                "submission": decorate_submission(existing, subs),
            }
        # Supersede any older queued (never held or testing) submission by this agent covering overlapping packs.
        for old_id, old in subs.items():
            if (
                old_id != sub_id
                and old.get("repo") == repo
                and old.get("agent") == agent
                and bool(set(old.get("packs") or []) & pack_set_lookup)
                and old.get("state") == "queued"
            ):
                old["state"] = "superseded"
                old["superseded_by"] = sub_id
                old["superseded_at"] = stamp
        rec: dict[str, Any] = {
            "id": sub_id,
            "repo": repo,
            "agent": agent,
            "unit": decision.unit,
            "grant": decision.grant,
            "title": subj,
            "commit_message": commit_msg,
            "patch": patch,
            "base_sha": base_clean,
            "fingerprint": decision.fingerprint,
            "context_fingerprint": decision.context_fingerprint,
            "packs": list(decision.packs),
            "classes": list(decision.classes),
            "paths": list(decision.paths),
            "added_lines": decision.added_lines,
            "evidence": ev_rows,
            "trial_arm": arm,
            "state": "queued",
            "held": False,
            "hold_reason": "",
            "held_by": "",
            "held_at": "",
            "batch_id": "",
            "tested_sha": "",
            "commit_sha": "",
            "commit_url": "",
            "left_code": "",
            "left_reason": "",
            "left_at": "",
            "conflicts": conflicts,
            "conflicted_at": conflicted_at,  # kept when the same base is submitted again, which replaces the record
            "pr": 0,
            "superseded_by": "",
            "superseded_at": "",
            "stages": {
                "submitted": stamp,
                "validated": decision.validated_at or stamp,
                "queued": stamp,
                "tested": "",
                "landed": "",
            },
        }
        subs[sub_id] = rec
        view = decorate_submission(rec, subs)
    return {"accepted": True, "route": "direct_land", "trial_arm": arm, "submission": view}


def set_hold(
    submission_id: str,
    *,
    hold: bool,
    by: str,
    reason: str = "",
    output_dir: str | Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Place or lift a person's hold on an unlanded Stage 2 submission (#2660)."""
    if not _SUB_ID_RE.fullmatch(submission_id or ""):
        raise KeyError(f"unknown submission id {submission_id!r}")
    who = (by or "").strip() or "person"
    if re.match(r"agent(?:[^a-z0-9]|$)", who.casefold()):
        raise PermissionError("only a person may hold or release a landing submission")
    clean_reason = (reason or "").strip()[:300]
    if hold and len(clean_reason) < 3:
        raise ValueError("a hold needs a short reason (at least 3 characters)")
    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    stamp = now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    out = landing_entries.out_dir(output_dir)
    with _editing(out) as subs:
        rec = subs.get(submission_id)
        if rec is None:
            raise KeyError(f"no submission {submission_id!r}")
        if rec.get("state") == "landed":
            raise ValueError(f"{submission_id} already landed at {rec.get('commit_sha')}: revert its commit instead")
        if rec.get("state") in ("left", "superseded"):
            raise ValueError(f"{submission_id} is {rec.get('state')} and will not land")
        rec["held"] = bool(hold)
        if hold:
            rec["state"] = "held"
            rec["hold_reason"] = clean_reason
            rec["held_by"] = who
            rec["held_at"] = stamp
        else:
            rec["state"] = "queued"
            rec["hold_reason"] = ""
            rec["held_by"] = who
            rec["held_at"] = stamp
        return decorate_submission(rec, subs)


def decorate_submission(
    rec: Mapping[str, Any],
    all_subs: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Public JSON view of a submission, without its raw patch. ``stale`` means a newer submission replaces it, never
    that ``dev`` moved: its batch tests it on current ``dev``, so that asks nobody to validate it again."""
    out = {k: v for k, v in rec.items() if k not in ("patch", "conflicted_at")}
    stale_reasons: list[str] = []
    if rec.get("state") == "superseded":
        stale_reasons.append(f"superseded by {rec.get('superseded_by')}")
    elif rec.get("state") not in ("landed", "left"):
        if all_subs:
            my_sub = str((rec.get("stages") or {}).get("submitted") or "")
            my_packs = set(rec.get("packs") or [])
            newer = [
                s["id"]
                for sid, s in all_subs.items()
                if sid != rec.get("id")
                and s.get("repo") == rec.get("repo")
                and bool(my_packs & set(s.get("packs") or []))
                and str((s.get("stages") or {}).get("submitted") or "") > my_sub
            ]
            if newer:
                stale_reasons.append(f"older than newer submission {', '.join(sorted(newer)[:2])}")
    out["stale"] = bool(stale_reasons)
    out["stale_reason"] = "; ".join(stale_reasons)
    return out


def get_submission(
    submission_id: str,
    *,
    output_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    if not _SUB_ID_RE.fullmatch(submission_id or ""):
        return None
    out = landing_entries.out_dir(output_dir)
    subs = _store_raw(out)["submissions"]
    rec = subs.get(submission_id)
    if rec is None:
        return None
    return decorate_submission(rec, subs)


def list_submissions(
    *,
    repo: str = "",
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    out = landing_entries.out_dir(output_dir)
    subs = _store_raw(out)["submissions"]
    rows = [
        decorate_submission(rec, subs)
        for rec in subs.values()
        if not repo or rec.get("repo") == repo
    ]
    rows.sort(key=lambda r: str((r.get("stages") or {}).get("submitted") or ""), reverse=True)
    landed: list[dict[str, Any]] = []
    for ln in read_text_lenient(out / LANDED_COMMITS_NAME, default="").split("\n"):
        if not ln.strip():
            continue
        try:
            item = json.loads(ln)
        except ValueError:
            continue
        if isinstance(item, dict) and (not repo or item.get("repo") == repo):
            landed.append(item)
    landed.sort(key=lambda r: str(r.get("landed_at") or ""), reverse=True)
    return {"submissions": rows, "landed": landed[:100]}


def send_to_prs(cfg: landing_entries.Config, *, output_dir: str | Path | None, now: datetime) -> list[dict[str, Any]]:
    """Once landing without a PR is switched off, for a repo or for all, its queued fixes leave for a PR each (owner,
    2027-01-02), and :func:`unlanded` tells their agents. A held one stays held until a person lifts the hold. They may
    be submitted again if it is switched on."""
    out = landing_entries.out_dir(output_dir)
    why = "landing without a PR was switched off. Open a PR for it"
    return [rec for rec in _store_raw(out)["submissions"].values()
            if rec.get("state") in ("queued", "testing") and not _takes(cfg, str(rec.get("repo") or ""))
            and mark_left(str(rec["id"]), code="direct_off", why=why, output_dir=out, now=now)]


def unlanded(repo: str, agent: str, *, output_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """*agent*'s fixes for *repo* that left the queue and that nothing has taken up since: no newer submission for their
    packs, no registered PR (:func:`moved_to_pr`), and the pack still counted as resolved, so nobody else is offered it."""
    from auditor.agent_pack import load_pack

    out = landing_entries.out_dir(output_dir)
    newest: dict[str, dict[str, Any]] = {}
    for rec in sorted(_store_raw(out)["submissions"].values(),
                      key=lambda r: str((r.get("stages") or {}).get("submitted") or "")):
        if rec.get("repo") == repo:
            newest.update({str(pid): rec for pid in rec.get("packs") or []})
    found: dict[str, dict[str, Any]] = {}
    for pid, rec in newest.items():
        if rec.get("state") != "left" or rec.get("agent") != agent or rec.get("pr"):
            continue
        if (load_pack(out, pid) or {}).get("status") == "resolved":
            found[str(rec["id"])] = rec
    return sorted(found.values(), key=lambda r: str(r.get("left_at") or ""))


def unlanded_first(repo: str, agent: str, base_url: str, *, output_dir: str | Path | None = None) -> dict[str, Any] | None:
    """What ``GET /audit/work/next`` tells *agent* about its :func:`unlanded` fixes, or None. Ids and codes only: a
    reason can quote the repo."""
    rows = unlanded(repo, agent, output_dir=output_dir) if agent else []
    if not rows:
        return None
    lines = [f"Finish these first: {len(rows)} of your fixes in {repo} left the landing queue, so they are not on dev, "
             "though their packs count as resolved."]
    for r in rows:
        again = r.get("left_code") == "conflict" and int(r.get("conflicts") or 0) < CONFLICT_TRIES
        lines.append(f"- {r['id']} ({', '.join(r['packs'])}), {r['left_code']}: " + (
            "update it to current dev, run validate_patch on it once, then submit it again." if again else
            "open a PR for it and register that PR."))
    lines.append(f"Why each one left: GET {base_url.rstrip('/')}/audit/landing/submissions/<id> (`left_reason`). If your "
                 "branch is gone, fix the pack again from its brief. If dev already has the fix, leave it and go on.")
    return {"ids": [str(r["id"]) for r in rows], "prompt": "\n".join(lines)}


def moved_to_pr(repo: str, packs: Iterable[str], pr: int, *, output_dir: str | Path | None = None) -> None:
    """PR *pr* carries fixes for *packs*: their submissions that left the queue are taken care of."""
    named, out = set(packs), landing_entries.out_dir(output_dir)
    if not named or not (out / SUBMISSIONS_NAME).exists():
        return
    with _editing(out) as subs:
        for rec in subs.values():
            if rec.get("repo") == repo and rec.get("state") == "left" and named & set(rec.get("packs") or []):
                rec["pr"] = pr


def queued_raw(repo: str, *, output_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Unheld submissions ready or currently in a batch for *repo*, oldest queued first (includes ``patch``)."""
    out = landing_entries.out_dir(output_dir)
    subs = _store_raw(out)["submissions"]
    found = [
        dict(rec)
        for rec in subs.values()
        if rec.get("repo") == repo and not rec.get("held") and rec.get("state") in ("queued", "testing")
    ]
    found.sort(key=lambda r: (str((r.get("stages") or {}).get("queued") or ""), str(r.get("id") or "")))
    return found


def recheck_submission(
    rec: Mapping[str, Any],
    *,
    owners: str,
    output_dir: str | Path | None,
    cfg: landing_entries.Config,
    now: datetime,
) -> tuple[bool, str, str]:
    """Re-verify every Stage 2 condition on *rec* before building a batch and again right before landing."""
    out = landing_entries.out_dir(output_dir)
    latest = _store_raw(out)["submissions"].get(str(rec.get("id") or ""))
    if latest is None:
        return False, "missing", "submission record no longer exists"
    if latest.get("held") or latest.get("state") == "held":
        return False, "held", f"held by {latest.get('held_by') or 'a person'}: {latest.get('hold_reason') or 'on hold'}"
    if latest.get("state") not in ("queued", "testing"):
        return False, str(latest.get("state") or "closed"), f"submission is {latest.get('state')}"
    repo = str(latest.get("repo") or "")
    d = autonomy.decide_direct(
        repo,
        str(latest.get("patch") or ""),
        title=str(latest.get("title") or ""),
        max_added_lines=cfg.direct_max_added_lines,
        output_dir=out,
        now=now,
    )
    if not d.eligible:
        code = d.codes[0] if d.codes else "decide_refused"
        return False, code, "; ".join(d.reasons) or "decide_direct refused"
    if d.agent != str(latest.get("agent") or ""):
        return False, "agent_mismatch", "credited agent changed"
    if owners:
        if hit := next((p for p in d.paths if _owned(owners, p)), ""):
            return False, "code_owned", f"changes {hit}, which has a code owner"
    sig_ok, sig_reason = server_merge.merge_signal(repo, out, now=now)
    if not sig_ok:
        return False, "no_merge_signal", sig_reason
    return True, "", ""


def mark_testing(
    submission_id: str,
    *,
    batch_id: str,
    tested_sha: str,
    output_dir: str | Path | None = None,
) -> None:
    with _editing(output_dir) as subs:
        rec = subs.get(submission_id)
        if rec and not rec.get("held") and rec.get("state") in ("queued", "testing"):
            rec["state"] = "testing"
            rec["batch_id"] = batch_id
            rec["tested_sha"] = tested_sha


def reset_queued(submission_id: str, *, output_dir: str | Path | None = None) -> None:
    with _editing(output_dir) as subs:
        rec = subs.get(submission_id)
        if rec and rec.get("state") == "testing" and not rec.get("held"):
            rec["state"] = "queued"
            rec["batch_id"] = ""


def mark_tested(submission_id: str, *, output_dir: str | Path | None = None, now: datetime) -> None:
    stamp = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _editing(output_dir) as subs:
        rec = subs.get(submission_id)
        if rec and isinstance(rec.get("stages"), dict):
            rec["stages"]["tested"] = stamp


def mark_left(
    submission_id: str,
    *,
    code: str,
    why: str,
    for_good: bool = False,
    output_dir: str | Path | None = None,
    now: datetime,
) -> bool:
    """Take a submission out of the queue. False when it isn't in it any more: one a person held meanwhile stays held,
    so its agent can't queue it again past the hold. *for_good* shuts its change out, except a fix that conflicted with ``dev``
    fewer than :data:`CONFLICT_TRIES` times: :func:`submit` takes that again after a newer validation."""
    out = landing_entries.out_dir(output_dir)
    fp = ""
    repo = ""
    with _editing(out) as subs:
        rec = subs.get(submission_id)
        if rec is None or rec.get("held") or rec.get("state") not in ("queued", "testing"):
            return False
        repo = str(rec.get("repo") or "")
        fp = str(rec.get("fingerprint") or "")
        if code == "conflict":
            rec["conflicts"] = int(rec.get("conflicts") or 0) + 1
            for_good = for_good and rec["conflicts"] >= CONFLICT_TRIES
            why += (". Open a PR for it" if for_good
                    else ". Update it to current dev, run validate_patch on it once, then submit it again")
        rec["state"] = "left"
        rec["left_at"] = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        if code == "conflict":
            rec["conflicted_at"] = rec["left_at"]
        rec["left_code"] = code
        rec["left_reason"] = why
    if for_good and repo and fp:
        landing_entries.drop(repo, 0, fp, output_dir=out, now=now, for_good=why)
    return True


def mark_landed(
    submission_id: str,
    *,
    slug: str,
    commit_sha: str,
    batch_id: str,
    output_dir: str | Path | None = None,
    now: datetime,
) -> dict[str, Any]:
    """Record a landed 1-commit PR-free fix in ``landing_submissions.json`` and ``landed_commits.jsonl``. Calling it again
    for the same commit changes nothing and adds no second row."""
    out = landing_entries.out_dir(output_dir)
    stamp = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = f"https://github.com/{slug}/commit/{commit_sha}"
    with _editing(out) as subs:
        rec = subs.get(submission_id)
        if rec is None:
            raise KeyError(f"no submission {submission_id!r}")
        if rec.get("state") != "landed" or rec.get("commit_sha") != commit_sha:
            rec["state"] = "landed"
            rec["held"] = False
            rec["batch_id"] = batch_id
            rec["commit_sha"] = commit_sha
            rec["commit_url"] = url
            stages = rec.setdefault("stages", {})
            if not stages.get("tested"):
                stages["tested"] = stamp
            stages["landed"] = stamp
        view = decorate_submission(rec, subs)
    record_landed(output_dir=out)
    return view


def record_landed(*, output_dir: str | Path | None = None) -> None:
    """Write the ``landed_commits.jsonl`` row of every landed submission that has none. The store is saved first, so a
    row whose write failed is still owed: each landing queue pass calls this, and trust never loses a landed commit."""
    out = landing_entries.out_dir(output_dir)
    if not (out / SUBMISSIONS_NAME).exists():
        return
    with _editing(out) as subs:
        rows = []
        for ln in read_text_lenient(out / LANDED_COMMITS_NAME, default="").split("\n"):
            try:
                rows.append(json.loads(ln))
            except ValueError:
                continue
        written = {(r.get("id"), r.get("commit_sha")) for r in rows if isinstance(r, dict)}
        for rec in subs.values():
            if rec.get("state") != "landed" or (rec["id"], rec["commit_sha"]) in written:
                continue
            url = str(rec["commit_url"])
            fsutil.append_line(out / LANDED_COMMITS_NAME, json.dumps({
                "id": rec["id"],
                "repo": str(rec.get("repo") or ""),
                "slug": url.removeprefix("https://github.com/").partition("/commit/")[0],
                "commit_sha": rec["commit_sha"],
                "url": url,
                "title": str(rec.get("title") or ""),
                "landed_at": rec["stages"]["landed"],
                "pack_ids": list(rec.get("packs") or []),
                "claimed_agents": [str(rec.get("agent") or "")],
                "batch_id": str(rec.get("batch_id") or ""),
            }, sort_keys=True))
