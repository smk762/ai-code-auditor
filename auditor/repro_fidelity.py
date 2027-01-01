"""Do repro tests exercise the bug their pack describes? (#251)

A ``repro`` resolution proves that *a* test fails on ``dev`` and passes with the fix. It does not prove the
test exercises the finding: the agent wrote both the fix and the test from its own reading of the finding, so
a misread finding yields a passing proof of the wrong property (https://formalverification.fail/: HACL*
BLAKE2, QBFT and OCB2 each proved a spec that didn't match intent).

This module measures that by hand labels, the way ``outcome_causes`` (#165) measures its rules:

=====================  =================================================================================
Label                  Meaning
=====================  =================================================================================
``exercises_the_bug``  The test drives the cited code into the state the finding describes, and checks it.
``adjacent``           Right code, wrong property: it tests something near the finding, not the finding.
``unrelated``          The test would fail on ``dev`` for a reason that has nothing to do with the finding.
``unclear``            Can't tell from what is shown (a skip: never counted).
=====================  =================================================================================

The nightly trust refresh writes the queue (``reports/repro_fidelity.json``, gitignored like every
``reports/*.json``, because it quotes findings). Each item is a recently resolved ``repro`` pack: the finding,
its repro test ids, and the source of up to ``SOURCE_TESTS`` of those tests: from the
evidence itself when the decision kept it (``repro_sources``, #261: the test files as patched, as the bar
ran them), else read with ``git show`` from the fix commit its ``Pack:`` trailer names, else from the mirror's
``origin/dev`` (said so on the item; ``source`` names which). Resolutions from before #261 kept no source, so for them the commit is the
closest record of what was proven; nothing is re-run. Labels go to ``AI_AUDIT_EVAL_DIR/repro_fidelity_labels.json``, outside git.

This is a report. Nothing here changes a pack's status, a gate or the headline, and nothing that resolves,
closes or measures packs reads the labels. Below ``MIN_LABELS`` counted labels the share is ``insufficient``.
"""
from __future__ import annotations

import ast
import hashlib
import json
import logging
import re
import subprocess
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

LABELS = ("exercises_the_bug", "adjacent", "unrelated")
UNCLEAR = "unclear"
LABEL_CHOICES = (*LABELS, UNCLEAR)
CHOICE_TEXT = {
    "exercises_the_bug": "Exercises the bug the finding describes",
    "adjacent": "Adjacent: right code, wrong property",
    "unrelated": "Unrelated to the finding",
    UNCLEAR: "Can't tell (skip)",
}
MIN_LABELS = 50
QUEUE_NAME = "repro_fidelity.json"
LABELS_NAME = "repro_fidelity_labels.json"
QUEUE_LIMIT = 300      # newest repro resolutions in the queue
SOURCE_TESTS = 3       # tests per item whose source is shown
SOURCE_LIMIT = 4000    # chars of one test's source
TEXT_LIMIT = 2000
TEST_IDS_SHOWN = 10


def is_repro(p: Any) -> bool:
    from auditor.evidence import proves_a_bug

    return p.status == "resolved" and proves_a_bug(p.evidence)


# ── report (trust.json) ──────────────────────────────────────────────────────

def report(packs: Iterable[Any], *, labels: dict[str, str] | None = None) -> dict[str, Any]:
    """Labelled shares over the packs still resolved on ``repro``. *packs* are ``trust_metrics.PackView``s.
    A label for a pack no longer in scope (reopened, rescanned) is ignored, and so is ``unclear``."""
    repro = {p.id: p for p in packs if is_repro(p)}
    labels = labels or {}
    got = {pid: lab for pid, lab in labels.items() if pid in repro and lab in LABEL_CHOICES}
    counts = Counter(got.values())
    counted = {pid: lab for pid, lab in got.items() if lab in LABELS}
    out: dict[str, Any] = {
        "informational": True, "repro_resolved": len(repro),
        "labels": {lab: counts[lab] for lab in LABEL_CHOICES}, "n": len(counted), "min_sample": MIN_LABELS,
    }
    if len(counted) < MIN_LABELS:
        return {**out, "status": "insufficient"}
    by_repo: dict[str, Counter[str]] = defaultdict(Counter)
    for pid, lab in counted.items():
        by_repo[repro[pid].repo][lab] += 1
    return {**out, "status": "measured",
            "exercises_rate": round(counts["exercises_the_bug"] / len(counted), 4),
            "by_repo": {r: dict(c) for r, c in sorted(by_repo.items())}}


def labels_path() -> Path:
    from auditor.finding_class import eval_dir

    return eval_dir() / LABELS_NAME


def load_labels(path: Path | None = None) -> dict[str, str]:
    """Hand labels, or {} when there are none or the file can't be read (the report says insufficient)."""
    try:
        data = json.loads((path or labels_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    labels = data.get("labels") if isinstance(data, dict) else None
    return {str(k): str(v) for k, v in labels.items()} if isinstance(labels, dict) else {}


# ── the queue (built by the nightly trust refresh) ───────────────────────────

def fix_commits(commits_by_repo: dict[str, list[dict[str, Any]]]) -> dict[str, dict[str, str]]:
    """Pack id -> the first non-revert commit whose ``Pack:`` trailer names it: ``{repo, sha}``."""
    from auditor.trailers import pack_ids

    out: dict[str, dict[str, str]] = {}
    every = [(repo, c) for repo, commits in commits_by_repo.items() for c in commits]
    for repo, c in sorted(every, key=lambda rc: _when(rc[1].get("date"))):
        msg = str(c.get("message") or "")
        if msg.lstrip().lower().startswith("revert"):
            continue
        for pid in pack_ids(msg):
            out.setdefault(pid, {"repo": repo, "sha": str(c["sha"])})
    return out


def _when(date: Any) -> datetime:
    """A commit's date as a time, so dates with different UTC offsets sort by when they were. Last when unreadable."""
    try:
        got = datetime.fromisoformat(str(date or ""))
    except ValueError:
        return datetime.max.replace(tzinfo=UTC)
    return got if got.tzinfo else got.replace(tzinfo=UTC)


def _git_show(mirror: Path, ref: str, path: str) -> str | None:
    """A file at *ref* in *mirror*, read-only (``git show`` writes nothing), or None."""
    if not re.fullmatch(r"[0-9a-f]{7,40}|origin/dev", ref) or path.startswith(("-", "/")) or ".." in path.split("/"):
        return None
    try:
        r = subprocess.run(["git", "--no-optional-locks", "show", f"{ref}:{path}"], cwd=mirror,
                           capture_output=True, encoding="utf-8", errors="replace", timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("git show %s:%s in %s failed: %s", ref, path, mirror, exc)
        return None
    return r.stdout if r.returncode == 0 else None


def source_of_test(text: str, test_id: str) -> str | None:
    """One pytest test's source (its class::function path, parameters dropped), or None."""
    names = [n.split("[", 1)[0] for n in test_id.split("::")[1:]]
    if not names:
        return None
    try:
        body: list[ast.stmt] = ast.parse(text).body
    except (SyntaxError, ValueError):
        return None
    node: ast.AST | None = None
    for name in names:
        # the last definition: a redefined name is bound to it, and that is the one pytest runs
        node = next((n for n in reversed(body) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                     and n.name == name), None)
        if node is None:
            return None
        body = node.body
    seg = ast.get_source_segment(text, node) if node is not None else None
    return seg[:SOURCE_LIMIT] if seg else None


def _sources(test_ids: list[str], mirror: Path | None, ref: str) -> tuple[list[dict[str, str]], str]:
    if mirror is None or not ref:
        return [], "no mirror to read the tests from: test ids only"
    files: dict[str, str | None] = {}
    out = []
    for tid in test_ids:
        if len(out) >= SOURCE_TESTS:
            break
        f = tid.split("::", 1)[0]
        if not f.endswith(".py"):
            continue
        if f not in files:
            files[f] = _git_show(mirror, ref, f)
        src = source_of_test(files[f], tid) if files[f] else None
        if src:
            out.append({"id": tid, "source": src})
    note = "" if out else "test source not found at that commit: test ids only"
    return out, note


def _stored_sources(test_ids: list[str], stored: list[dict[str, Any]]) -> list[dict[str, str]]:
    """The tests' source from what the evidence kept at validate_patch time (#261): a pytest test cut to its
    function, a TS/JS test file shown whole (cut to ``SOURCE_LIMIT``), each file once."""
    out: list[dict[str, str]] = []
    shown: set[str] = set()
    for tid in test_ids:
        if len(out) >= SOURCE_TESTS:
            break
        f = tid.split("::", 1)[0]
        entry = next((e for e in stored if isinstance(e, dict) and isinstance(e.get("source"), str)
                      and (e.get("path") == f or str(e.get("path", "")).endswith("/" + f))), None)
        if entry is None:
            continue
        if f.endswith(".py"):
            src = source_of_test(entry["source"], tid)
            if src:
                out.append({"id": tid, "source": src})
        elif entry["path"] not in shown:
            shown.add(entry["path"])
            out.append({"id": tid, "source": entry["source"][:SOURCE_LIMIT]})
    return out


def _order_key(pack_id: str) -> str:
    return hashlib.sha256(f"repro-fidelity\0{pack_id}".encode()).hexdigest()


def queue_items(packs: Iterable[Any], *, mirrors: dict[str, Path], commits: dict[str, dict[str, str]],
                limit: int = QUEUE_LIMIT) -> list[dict[str, Any]]:
    """The newest *limit* repro resolutions, each with what a labeller reads, ordered to take repos in turn so
    the first labels cover many repos (within a repo, by a hash of the pack id: a fixed order)."""
    newest = sorted((p for p in packs if is_repro(p)), key=lambda p: str(p.evidence.get("at") or ""),
                    reverse=True)[:limit]
    by_repo: dict[str, list[Any]] = defaultdict(list)
    for p in newest:
        by_repo[p.repo].append(p)
    lanes = [sorted(g, key=lambda p: _order_key(p.id)) for _, g in sorted(by_repo.items())]
    ordered = [lane[i] for i in range(max(map(len, lanes), default=0)) for lane in lanes if i < len(lane)]
    items = []
    for p in ordered:
        ev = p.evidence
        ids = [str(t) for t in (ev.get("repro") or {}).get("repro") or []]
        fix = commits.get(p.id)
        mirror = mirrors.get(p.repo)
        if mirror is not None and not (mirror / ".git").exists():
            mirror = None
        stored = ev.get("repro_sources")
        tests = _stored_sources(ids, stored) if isinstance(stored, list) else []
        if tests:
            source, ref_note, src_note = "evidence", "", ""
        else:
            no_trailer = "no Pack: trailer found: tests as on dev now, which may have changed since the fix"
            ref, ref_note = (fix["sha"], "") if fix else ("origin/dev", no_trailer)
            tests, src_note = _sources(ids, mirror, ref)
            source = ("fix_commit" if fix else "origin/dev") if tests else "none"
        items.append({
            "pack_id": p.id, "repo": p.repo, "title": p.title, "finding_type": str(ev.get("finding_type") or ""),
            "path": p.path, "line": p.line, "snippet": p.snippet[:TEXT_LIMIT], "description": p.description[:TEXT_LIMIT],
            "resolved_at": str(ev.get("at") or ""), "base_sha": str(ev.get("base_sha") or ""),
            "changed": ev.get("changed") or {}, "repro_tests": ids[:TEST_IDS_SHOWN], "repro_count": len(ids),
            "fix_sha": fix["sha"] if fix else "", "tests": tests, "source": source,
            "note": "; ".join(n for n in (ref_note, src_note) if n),
        })
    return items


def write_queue(output_dir: str | Path, items: list[dict[str, Any]], *, at: str) -> None:
    from auditor.fsutil import atomic_write_text

    atomic_write_text(Path(output_dir) / QUEUE_NAME, json.dumps({"generated_at": at, "items": items}, indent=1))


def queue(output_dir: str | Path, labels: dict[str, str]) -> dict[str, Any] | None:
    """What the labelling page shows, or None when no trust refresh has written the queue yet."""
    try:
        data = json.loads((Path(output_dir) / QUEUE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    items = [{**it, "label": labels.get(str(it.get("pack_id")), "")} for it in data.get("items") or []]
    return {"generated_at": data.get("generated_at"), "items": items,
            "choices": [{"id": c, "label": CHOICE_TEXT[c]} for c in LABEL_CHOICES],
            "labelled": sum(1 for it in items if it["label"] in LABELS), "min_sample": MIN_LABELS}


def save_label(pack_id: str, label: str, *, output_dir: str | Path, path: Path | None = None) -> dict[str, Any]:
    """Record one hand label. The pack must be in the queue and the label one of ``LABEL_CHOICES`` (``""``
    removes it). Read, change and write happen under a lock, so two tabs can't drop each other's."""
    import fcntl

    from argus_cortex.fs import safe_join

    from auditor.fsutil import atomic_write_text

    if label and label not in LABEL_CHOICES:
        raise ValueError(f"unknown label {label!r}")
    q = queue(output_dir, {})
    if q is None or pack_id not in {it.get("pack_id") for it in q["items"]}:
        raise KeyError(pack_id)
    target = path or labels_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = safe_join(target.parent, f".{target.name}.lock", label="labels lock")
    with lock_path.open("w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        # an unreadable file raises here rather than being replaced by one holding only this label
        if not isinstance(data, dict):
            raise ValueError(f"{target} is not a labels file ({{\"labels\": {{pack id: label}}}}): fix it by hand")
        raw_labels = data.get("labels")
        if raw_labels is not None and not isinstance(raw_labels, dict):
            raise ValueError(f"{target} is not a labels file ({{\"labels\": {{pack id: label}}}}): fix it by hand")
        labels = dict(raw_labels or {})
        if label:
            labels[pack_id] = label
        else:
            labels.pop(pack_id, None)
        atomic_write_text(target, json.dumps({**data, "labels": labels}, indent=1, sort_keys=True))
    return {"pack_id": pack_id, "label": label, "labelled": sum(1 for v in labels.values() if v in LABELS)}
