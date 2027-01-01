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
   ``landed``), stale-commit status, and landed-commit history.
4. **Per-commit trust record**: each landed submission writes one line to ``reports/landed_commits.jsonl``, which
   ``trust_metrics`` and ``autonomy`` read strictly alongside merged PRs so any revert or harmful fix-forward breaks
   the agent's harm run and demotes it back to ``pr``.

This file is merge policy (``protected_paths.MERGE_POLICY``).
"""
from __future__ import annotations

import fcntl
import hashlib
import html
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from auditor import autonomy, fsutil, landing_entries, merge_trust, profile, repo_readiness, trailers
from auditor.diff_parser import split_lines
from auditor.textio import read_text_lenient

SUBMISSIONS_NAME = "landing_submissions.json"
SUBMISSIONS_LOCK = "landing_submissions.lock"
LANDED_COMMITS_NAME = "landed_commits.jsonl"
TrialArm = Literal["direct_land", "control_pr"]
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


@dataclass(frozen=True)
class FilePatch:
    path: str
    is_new: bool
    is_delete: bool
    hunks: tuple[tuple[int, int, int, int, tuple[str, ...]], ...]


def parse_text_patch(diff: str) -> list[FilePatch]:
    """Parse a plain text unified *diff* into exact line hunks. Refuses binary, rename, copy, or mode diffs."""
    lines = split_lines(diff or "")
    sections: list[list[str]] = []
    for ln in lines:
        if ln.startswith("diff --git "):
            sections.append([ln])
        elif sections:
            sections[-1].append(ln)
        elif ln.strip():
            sections.append([ln])
    if not sections:
        raise ValueError("patch has no file sections")

    out: list[FilePatch] = []
    seen_paths: set[str] = set()
    for sec in sections:
        old_path = ""
        new_path = ""
        is_new = False
        is_delete = False
        hunks: list[tuple[int, int, int, int, tuple[str, ...]]] = []
        i = 0
        while i < len(sec):
            ln = sec[i]
            if any(ln.startswith(m) for m in _UNSUPPORTED_MARKERS):
                raise ValueError(f"direct landing supports plain text edits only (got {ln.split()[0]!r})")
            if ln.startswith("new file mode "):
                if ln.strip() != "new file mode 100644":
                    raise ValueError(f"direct landing supports 100644 files only (got {ln.strip()!r})")
                is_new = True
                i += 1
                continue
            if ln.startswith("deleted file mode "):
                is_delete = True
                i += 1
                continue
            if ln.startswith("--- "):
                raw_old = merge_trust._path_field(ln[4:])
                if raw_old == "/dev/null":
                    is_new = True
                else:
                    old_path = raw_old[2:] if raw_old.startswith("a/") else raw_old
                i += 1
                continue
            if ln.startswith("+++ "):
                raw_new = merge_trust._path_field(ln[4:])
                if raw_new == "/dev/null":
                    is_delete = True
                else:
                    new_path = raw_new[2:] if raw_new.startswith("b/") else raw_new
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
        target = new_path or old_path
        if not target or (old_path and new_path and old_path != new_path):
            raise ValueError("direct landing does not support file renames")
        if target in seen_paths:
            raise ValueError(f"duplicate file section for {target!r}")
        if not hunks and not (is_new or is_delete):
            raise ValueError(f"section for {target!r} has no hunks")
        seen_paths.add(target)
        out.append(FilePatch(path=target, is_new=is_new, is_delete=is_delete, hunks=tuple(hunks)))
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


def apply_file_patch(base_content: str | None, fp: FilePatch) -> str | None:
    """Apply *fp* byte-accurately to *base_content* (``None`` if missing). Returns new text or ``None`` if deleted."""
    if fp.is_new and base_content is not None:
        raise PatchConflict(f"{fp.path} already exists")
    if not fp.is_new and base_content is None:
        raise PatchConflict(f"{fp.path} does not exist on target tree")

    old_lines, had_trailing_nl = _split_keep_lines(base_content or "")
    out_lines: list[str] = []
    cursor = 0
    trailing_nl = True if (fp.is_new and not fp.hunks) else had_trailing_nl
    last_added_or_ctx_no_nl = False

    for old_start, old_count, _new_start, _new_count, body in fp.hunks:
        idx = 0 if old_start == 0 and old_count == 0 else old_start - 1
        if idx < cursor or idx > len(old_lines):
            raise PatchConflict(f"{fp.path}: hunk at {old_start} out of range")
        out_lines.extend(old_lines[cursor:idx])
        pos = idx
        prev_tag = ""
        for bln in body:
            tag = bln[:1]
            text = bln[1:]
            if tag == "\\":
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


def _build_commit_message(title: str, body: str, packs: Sequence[str], evidence_kind: str, agent: str, sub_id: str) -> str:
    subj = " ".join((title or "").strip().splitlines()[:1]).strip().replace("[", "(").replace("]", ")")
    lines = [subj]
    clean_body = (body or "").strip()
    if clean_body:
        lines += ["", clean_body]
    existing_packs = set(trailers.pack_ids(clean_body))
    trailer_lines: list[str] = []
    for pid in packs:
        if pid not in existing_packs:
            trailer_lines.append(f"Pack: {pid}")
    if "Evidence:" not in clean_body:
        trailer_lines.append(f"Evidence: {evidence_kind or 'repro'}")
    if "Agent:" not in clean_body:
        trailer_lines.append(f"Agent: {agent}")
    trailer_lines.append(f"Landing-Submission: {sub_id}")
    if trailer_lines:
        lines += ["", *trailer_lines]
    return "\n".join(lines) + "\n"


def _owned(codeowners: str, path: str) -> bool:
    return landing_entries.owned(codeowners, path)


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
    codeowners: str = "",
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
    if not cfg.enabled or not cfg.direct_enabled or repo not in cfg.repos:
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

    claimed_packs = trailers.pack_ids(message) if message.strip() else list(decision.packs)
    if claimed_packs and set(claimed_packs) != set(decision.packs):
        codes.append("pack_trailer_mismatch")
        reasons.append(
            f"message Pack: trailers {sorted(set(claimed_packs))} do not match validated packs {sorted(decision.packs)}"
        )

    if codeowners and decision.paths:
        owned_hits = sorted(p for p in decision.paths if _owned(codeowners, p))
        if owned_hits:
            codes.append("code_owned")
            reasons.append(f"changes {owned_hits[0]}, which has a CODEOWNERS entry and requires a PR")

    sig = repo_readiness.ci_merge_signal(repo, output_dir=out)
    if not sig.ok:
        codes.append("no_merge_signal")
        reasons.append(f"CI merge signal not green for {repo}: {sig.reason}")

    if why_left := landing_entries.turned_away(repo, decision.fingerprint, output_dir=out):
        codes.append("left_queue")
        reasons.append(f"this patch already left the landing queue: {why_left}")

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
        existing = subs.get(sub_id)
        if existing and existing.get("state") in ("queued", "testing", "held", "landed"):
            return {
                "accepted": existing["state"] != "held",
                "route": "direct_land",
                "trial_arm": arm,
                "submission": decorate_submission(existing, subs),
            }
        # Supersede any older unlanded submission by this agent covering the exact same pack set.
        pack_set = sorted(decision.packs)
        for old_id, old in subs.items():
            if (
                old_id != sub_id
                and old.get("repo") == repo
                and old.get("agent") == agent
                and sorted(old.get("packs") or []) == pack_set
                and old.get("state") in ("queued", "held")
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
            "superseded_by": "",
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
    *,
    dev_tip: str = "",
) -> dict[str, Any]:
    """Public JSON view of a submission (omitting raw patch text unless needed, and flagging stale base commits)."""
    out = {k: v for k, v in rec.items() if k != "patch"}
    stale_reasons: list[str] = []
    if rec.get("state") == "superseded":
        stale_reasons.append(f"superseded by {rec.get('superseded_by')}")
    elif rec.get("state") not in ("landed", "left"):
        if dev_tip and rec.get("base_sha") and str(rec.get("base_sha")) != dev_tip.lower():
            stale_reasons.append(f"validated on older dev commit {str(rec['base_sha'])[:12]} (current dev is {dev_tip[:12]})")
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
    dev_tip: str = "",
) -> dict[str, Any] | None:
    if not _SUB_ID_RE.fullmatch(submission_id or ""):
        return None
    out = landing_entries.out_dir(output_dir)
    subs = _store_raw(out)["submissions"]
    rec = subs.get(submission_id)
    return decorate_submission(rec, subs, dev_tip=dev_tip) if rec is not None else None


def list_submissions(
    *,
    repo: str = "",
    output_dir: str | Path | None = None,
    dev_tips: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    out = landing_entries.out_dir(output_dir)
    subs = _store_raw(out)["submissions"]
    tips = dev_tips or {}
    rows = [
        decorate_submission(rec, subs, dev_tip=tips.get(str(rec.get("repo") or ""), ""))
        for rec in subs.values()
        if not repo or rec.get("repo") == repo
    ]
    rows.sort(key=lambda r: str((r.get("stages") or {}).get("submitted") or ""), reverse=True)
    landed: list[dict[str, Any]] = []
    for ln in read_text_lenient(out / LANDED_COMMITS_NAME, default="").splitlines():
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
    sig = repo_readiness.ci_merge_signal(repo, output_dir=out)
    if not sig.ok:
        return False, "no_merge_signal", sig.reason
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
) -> None:
    out = landing_entries.out_dir(output_dir)
    fp = ""
    repo = ""
    with _editing(out) as subs:
        rec = subs.get(submission_id)
        if rec is None:
            return
        repo = str(rec.get("repo") or "")
        fp = str(rec.get("fingerprint") or "")
        rec["state"] = "left"
        rec["left_code"] = code
        rec["left_reason"] = why
    if for_good and repo and fp:
        landing_entries.drop(repo, 0, fp, output_dir=out, now=now, for_good=why)


def mark_landed(
    submission_id: str,
    *,
    slug: str,
    commit_sha: str,
    batch_id: str,
    output_dir: str | Path | None = None,
    now: datetime,
) -> dict[str, Any]:
    """Record a landed 1-commit PR-free fix in ``landing_submissions.json`` and ``landed_commits.jsonl``."""
    out = landing_entries.out_dir(output_dir)
    stamp = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = f"https://github.com/{slug}/commit/{commit_sha}"
    with _editing(out) as subs:
        rec = subs.get(submission_id)
        if rec is None:
            raise KeyError(f"no submission {submission_id!r}")
        rec["state"] = "landed"
        rec["held"] = False
        rec["batch_id"] = batch_id
        rec["commit_sha"] = commit_sha
        rec["commit_url"] = url
        stages = rec.setdefault("stages", {})
        if not stages.get("tested"):
            stages["tested"] = stamp
        stages["landed"] = stamp
        landed_row = {
            "id": submission_id,
            "repo": str(rec.get("repo") or ""),
            "slug": slug,
            "commit_sha": commit_sha,
            "url": url,
            "title": str(rec.get("title") or ""),
            "landed_at": stamp,
            "pack_ids": list(rec.get("packs") or []),
            "claimed_agents": [str(rec.get("agent") or "")],
            "batch_id": batch_id,
        }
        view = decorate_submission(rec, subs)
    fsutil.append_line(out / LANDED_COMMITS_NAME, json.dumps(landed_row, sort_keys=True))
    return view


def render_submission_html(sub: Mapping[str, Any], landed: Sequence[Mapping[str, Any]] = ()) -> str:
    """Server-rendered per-change page (#2660): agent, packs, evidence, stage times, stale badge, hold controls."""
    e = html.escape
    sid = e(str(sub.get("id") or ""))
    state = e(str(sub.get("state") or ""))
    stale = bool(sub.get("stale"))
    stale_reason = e(str(sub.get("stale_reason") or ""))
    raw_stages = sub.get("stages")
    stages: Mapping[str, Any] = raw_stages if isinstance(raw_stages, Mapping) else {}
    stage_rows = "".join(
        f"<tr><th>{e(label)}</th><td><code>{e(str(stages.get(key) or '—'))}</code></td></tr>"
        for key, label in (
            ("submitted", "1. Submitted"),
            ("validated", "2. Validated"),
            ("queued", "3. Queued"),
            ("tested", "4. Batch tested"),
            ("landed", "5. Landed"),
        )
    )
    ev_items = "".join(
        f"<li><code>{e(str(ev.get('pack') or ''))}</code> — <strong>{e(str(ev.get('kind') or 'unverified'))}</strong> "
        f"({e(str(ev.get('tool') or ''))}): {e(str(ev.get('reason') or ''))}</li>"
        for ev in (sub.get("evidence") or [])
        if isinstance(ev, Mapping)
    )
    paths_html = ", ".join(f"<code>{e(str(p))}</code>" for p in (sub.get("paths") or []))
    stale_banner = (
        f'<div class="stale-banner" style="background:#fef3c7;border:1px solid #d97706;padding:10px 14px;'
        f'border-radius:6px;margin:12px 0;"><strong>Older / Stale Commit:</strong> {stale_reason}</div>'
        if stale
        else ""
    )
    can_hold = sub.get("state") in ("queued", "testing", "held")
    is_held = bool(sub.get("held"))
    controls = ""
    if can_hold:
        next_hold = "false" if is_held else "true"
        btn_label = "Lift Hold & Resume Queuing" if is_held else "Hold Before Landing"
        controls = (
            f'<form method="post" action="/audit/landing/hold" id="hold-form" style="margin:14px 0;">'
            f'<input type="hidden" name="id" value="{sid}"/>'
            f'<input type="hidden" name="hold" value="{next_hold}"/>'
            f'<input type="text" name="reason" placeholder="Hold reason (required to hold)" '
            f'style="padding:6px 10px;width:280px;margin-right:8px;"/>'
            f'<button type="submit" style="padding:6px 14px;cursor:pointer;">{e(btn_label)}</button>'
            f"</form>"
        )
    commit_html = (
        f'<a href="{e(str(sub.get("commit_url")))}"><code>{e(str(sub.get("commit_sha")))}</code></a>'
        if sub.get("commit_sha")
        else "<code>not landed</code>"
    )
    landed_rows = "".join(
        f"<tr><td><code>{e(str(r.get('id') or ''))}</code></td>"
        f"<td><code>{e(str(r.get('commit_sha') or '')[:12])}</code></td>"
        f"<td>{e(', '.join(str(x) for x in (r.get('pack_ids') or [])))}</td>"
        f"<td><code>{e(', '.join(str(x) for x in (r.get('claimed_agents') or [])))}</code></td>"
        f"<td><code>{e(str(r.get('landed_at') or ''))}</code></td></tr>"
        for r in landed[:20]
    )
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'/>"
        f"<title>Landing Submission {sid}</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:920px;margin:28px auto;padding:0 16px;color:#111}"
        "table{border-collapse:collapse;width:100%;margin:12px 0}th,td{border:1px solid #ddd;padding:8px;text-align:left}"
        "th{background:#f8fafc;width:180px}code{background:#f1f5f9;padding:2px 5px;border-radius:4px}</style></head><body>"
        f"<h1>Stage 2 Landing Change <code>{sid}</code></h1>"
        f"{stale_banner}"
        f"<p><strong>Title:</strong> {e(str(sub.get('title') or ''))}<br/>"
        f"<strong>Repo:</strong> <code>{e(str(sub.get('repo') or ''))}</code> &middot; "
        f"<strong>Agent:</strong> <code>{e(str(sub.get('agent') or ''))}</code> &middot; "
        f"<strong>State:</strong> <code>{state}</code> &middot; "
        f"<strong>Added lines:</strong> {int(sub.get('added_lines') or 0)} &middot; "
        f"<strong>Base commit:</strong> <code>{e(str(sub.get('base_sha') or ''))}</code> &middot; "
        f"<strong>Landed commit:</strong> {commit_html}</p>"
        f"<p><strong>Changed files:</strong> {paths_html or '—'}</p>"
        + (
            f"<p><strong>Active hold:</strong> {e(str(sub.get('hold_reason') or ''))} "
            f"(by <code>{e(str(sub.get('held_by') or ''))}</code> at <code>{e(str(sub.get('held_at') or ''))}</code>)</p>"
            if is_held
            else ""
        )
        + controls
        + "<h2>Stage Timestamps</h2>"
        + f"<table><tbody>{stage_rows}</tbody></table>"
        + "<h2>Pack Evidence (validate_patch)</h2>"
        + f"<ul>{ev_items or '<li>none</li>'}</ul>"
        + "<h2>Recent PR-Free Landed Commits</h2>"
        + (
            "<table><thead><tr><th>Submission</th><th>Commit</th><th>Packs</th><th>Agent</th><th>Landed at</th></tr></thead>"
            f"<tbody>{landed_rows}</tbody></table>"
            if landed_rows
            else "<p>No PR-free commits landed yet.</p>"
        )
        + "</body></html>"
    )
