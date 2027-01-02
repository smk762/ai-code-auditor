"""Class packs (#54): one guard task per recurring finding class, not N separate fixes.

"Eliminate a class of mistake instead of reviewing it forever." When a guardable class (#53) has
at least ``MIN_INSTANCES`` open packs, or open packs in ``MIN_REPOS`` repos, one ``class_guard``
pack ``pack-class-<class>`` is emitted. Its deliverable is the guard: a ruff or semgrep rule, or a
shared helper plus a rule that steers code to it. The open instance packs become its children
(``governance.class_parent``).

A guard is per repo. Whoever lands it records it on the class pack (``record_guard``: repo,
commit, proof test, fixtures). The nightly step then proves it and closes children:

1. **Merged:** the commit is on the mirror's ``origin/dev``.
2. **Proven:** the proof test (with its fixtures) passes on ``dev`` and does *not* pass when
   copied onto the tree just before the guard commit. It must show the guard firing on a positive
   fixture and staying quiet on a negative one, and the second run shows the test isn't vacuous.
   It's the evidence bar's repro rule (#58), applied to the guard.
3. **Attributed:** the guard closes only what its own rule covers. A guard recorded with a static
   rule (``rule="ruff:B905,S110,S112"``, or argus-ci's: ``"suite:data-path-join"``) is run on the
   child's file as it was just before the guard commit. A hit counts toward the child when the code around it names the finding's identifiers
   (``rule_attributed``): two shared names, one of them distinctive, or one when the hit's text
   also sits in the child's cited snippet. Line numbers alone never attribute: a diff_audit child
   cites the start of its unit (a ``def``, a module docstring), not the bad line.
4. **Gone:** every attributed hit is gone from ``dev``, checked with noqa disabled, so a line the
   guard waived with a ``noqa`` still counts as there. Where the nightly scanner reads the file, a
   scan since the guard merged must also not report the child.

A child that passes all of these closes as ``resolved`` (note ``class_guard (…): rule …``). If an
attributed hit is still on ``dev``, or the scan still reports the child, it's marked
``governance.class_exception`` and stays open as ordinary work. A child the rule never fired on is
``unattributed``: it stays open, untouched, and needs its own fix. So does every child of a guard
with no static rule (a helper plus a test): the test proves the guard, but it can't say which
findings the guard removed. Semantic fixes go through ``validate_patch`` and never count here.

**When a class pack is done (#771).** A guard is per repo, and so is the class: a guard in one repo, or a
``validate_patch`` pass on the class pack, is progress, never the end. The pack resolves only when every repo with
open findings in its class is *covered*: a proven guard recorded for it, or an exemption recorded with its reason
(``record_exemption``). :func:`coverage` says which repos are covered and which remain; it is stored on the pack
(``governance.class_coverage``) and shown in its brief. A helper-type class whose shared reference helper exists
(``governance.reference_helper``, unset until one does) also needs each guarded repo to import it
(``helper_import`` on the repo's guard record). With no open findings left anywhere, one proven guard or
exemption is enough, as before. :func:`recheck_resolved` reopens class packs resolved under the old rule
(one repo's guard) while repos are still uncovered; a person's override is left alone.
"""
from __future__ import annotations

import builtins
import io
import json
import keyword
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tokenize import COMMENT, NAME, TokenError, generate_tokens
from typing import Any

from auditor import limits, person_close
from auditor.class_coverage import (
    _bad_guard_record,
    _stored_affected,
    coverage,
    coverage_line,
    refresh_coverage,
)
from auditor.finding_class import taxonomy

logger = logging.getLogger(__name__)

KIND = "class_guard"
ACTIVE = ("open", "claimed", "in_progress", "unverified")
REPORT_NAME = "class_packs.json"
_SEV_ORDER = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1, "INFO": 0}

GUARD_PLANS = {
    "ruff": ("Enable a ruff rule that flags this pattern (a built-in rule, a banned-api entry, or a plugin). "
             "Baseline the existing hits (fix them, or mark each with a reasoned per-line noqa), then fail CI "
             "on any new one."),
    "semgrep": ("Write a semgrep rule that matches this pattern and run it in CI (the argus-ci reusable "
                "workflow for argus-* repos, #55). Baseline the existing hits, then fail CI on any new one."),
    "helper": ("Add one shared helper that does this safely (argus-cortex for argus-* repos, #56), migrate the "
               "call sites, and add a rule (semgrep, or ruff banned-api) that flags the unsafe call, so new code "
               "has to use the helper."),
    "check": ("Add a check to the repo's CI (a lint rule, or a test that reads the code) that flags this pattern. No "
              "shared helper is needed. Baseline the existing hits, then fail CI on any new one."),
}


def enabled() -> bool:
    return os.getenv("AI_AUDIT_CLASS_PACKS", "1").strip().lower() not in {"0", "false", "no", "off"}


def class_pack_id(cls: str) -> str:
    return f"pack-class-{cls.replace('_', '-')}"


def child_class(data: dict[str, Any]) -> str:
    return str(((data.get("governance") or {}).get("finding_class") or {}).get("id") or "")


def _affected(out: Path, children: list[str]) -> dict[str, int]:
    """Repo -> open (active) child findings. A child file that exists but can't be read counts under no repo,
    so it is never covered: unread is never done."""
    affected: Counter[str] = Counter()
    for cid in children:
        k = _child_pack(out, cid)
        if k is None or (k.get("status") or "open") not in ACTIVE:
            continue
        repo = str((k.get("repo") or {}).get("name") or "")
        if repo or not k:  # a readable child with no repo has nowhere for a guard to go: not a repo
            affected[repo] += 1
    return dict(affected)


def qualifies(children: list[dict[str, Any]], *, min_instances: int, min_repos: int) -> bool:
    repos = {n for c in children if (n := str((c.get("repo") or {}).get("name") or ""))}  # unattributed: no repo
    return len(children) >= min_instances or len(repos) >= min_repos


# ── building the class pack ──────────────────────────────────────────────────

def _instance_line(c: dict[str, Any]) -> str:
    loc, nar = c.get("location") or {}, c.get("narrative") or {}
    sev = (c.get("priority") or {}).get("severity", "MEDIUM")
    from auditor.ui_runs import _display_path

    repo = str((c.get("repo") or {}).get("name") or "")
    path = _display_path(repo, str(loc.get("file_path") or ""))
    return f"- `{c['work_item_id']}` {sev} {repo}:{path}:{loc.get('line', 0)}: {nar.get('title', '')}"


def _is_code(c: dict[str, Any]) -> bool:
    from auditor.pack_gc import nightly_covers

    repo = c.get("repo") or {}
    return nightly_covers(
        str((c.get("location") or {}).get("file_path") or ""),
        repo_root=str(repo.get("path") or "") or None,
        repo=str(repo.get("name") or ""),
    )


def build(cls: str, children: list[dict[str, Any]], prev: dict[str, Any] | None = None, *,
          public_base_url: str = "") -> Any:
    from auditor.agent_pack import AgentCodingPack

    c = taxonomy().get(cls)
    assert c is not None and c.guard in GUARD_PLANS, cls
    pid = class_pack_id(cls)
    # A missing repo name is not a repo: "" must not count, print, or become the pack's name.
    with_repo = Counter(n for x in children if (n := str((x.get("repo") or {}).get("name") or "")))
    # Code findings first: a docs page is a poor example of the pattern a guard has to match.
    ranked = sorted(children, key=lambda x: (not _is_code(x), -_SEV_ORDER.get(str((x.get("priority") or {}).get("severity", "")).upper(), 2),
                                             -float((x.get("priority") or {}).get("score") or 0), x["work_item_id"]))
    # The pack's severity is its worst child's, code or not; the code-first order is only for examples.
    worst = max(children, key=lambda x: _SEV_ORDER.get(str((x.get("priority") or {}).get("severity", "")).upper(), 2),
                default=None)
    top_sev = str((worst.get("priority") or {}).get("severity") or "MEDIUM") if worst else "MEDIUM"
    prev_gov = (prev or {}).get("governance") or {}
    guards = dict(prev_gov.get("class_guard") or {})
    exemptions = dict(prev_gov.get("class_exemptions") or {})
    base = public_base_url.rstrip("/")
    title = f"Eliminate {cls}: one {c.guard} guard for {len(children)} open findings in {len(with_repo)} repos"
    scope = (f"**Scope of the guard.** {c.guard_scope} The rest of the class stays as ordinary findings. A repo whose "
             "open findings are all outside this scope needs no guard: record an exemption that says so "
             f"(`ai-audit packs --exempt --id {pid} --repo <repo> --note <reason>`).")
    desc = "\n".join([
        f"**Class:** `{cls}`: {c.description}",
        f"**Guard type:** {c.guard}" + (f" (CWE-{c.cwe})" if c.cwe else ""),
        "",
        "**Proposed guard.** " + GUARD_PLANS[c.guard],
        "",
        *([scope, ""] if c.guard_scope else []),
        "**Open instances by repo:** " + ", ".join(f"{r} {n}" for r, n in with_repo.most_common()),
        "",
        "**Representative instances:**",
        *[_instance_line(x) for x in ranked[:5]],
        "",
        ("**Rollout:** one repo at a time, starting with the repo with the most instances. In each repo: land the "
         "guard with the existing hits baselined, then ratchet (no new hits, and the baseline only shrinks)."),
        "",
        ("**Recording a guard.** After it merges to `dev` in a repo, record it so the nightly run can prove it "
         f"and close that repo's children: `POST {base}/audit/packs/{pid}/guard` "
         '`{"repo", "commit", "proof_test", "fixtures": [...]}` (mutating auth), or '
         f"`ai-audit packs --guard --id {pid} --repo <repo> --commit <sha> --proof-test <path> --fixture <path>`."),
        "",
        ("The proof test must assert that the guard fires on the positive fixture and is silent on the negative "
         "one. It has to pass on `dev` and must not pass on the tree just before the guard commit."),
    ])
    criteria = [
        "Guard merged to dev, and proven, in every repo with open findings in the class (or an exemption "
        "recorded with its reason), with the existing hits baselined: one repo's guard is progress, not done",
        "Proof test + positive/negative fixtures merged with it, and recorded on this pack",
        "Instances the guard can't express are left open and marked as exceptions",
    ]
    return AgentCodingPack(
        work_item_id=pid, kind=KIND,
        priority={"severity": top_sev, "score": min(1.0, 0.5 + 0.05 * len(children))},
        repo={"name": with_repo.most_common(1)[0][0] if with_repo else "ecosystem", "path": "", "base_branch": "dev"},
        location={"file_path": "", "line": 0, "symbol": cls, "code_snippet": "",
                  "evidence": json.dumps([x["work_item_id"] for x in ranked[:20]])},
        narrative={"title": title, "description": desc,
                   "recommendation": GUARD_PLANS[c.guard], "acceptance_criteria": criteria,
                   "finding_type": "class_guard"},
        impact={"directly_changed": [], "transitively_affected": [], "call_path": [],
                "impacted_repos": [r for r, _ in with_repo.most_common()]},
        governance={"architecture_rules_hit": [], "related_findings": [],
                    "class_id": cls, "guard_type": c.guard,
                    "children": sorted(x["work_item_id"] for x in children),
                    "children_by_repo": dict(with_repo.most_common()),
                    "class_guard": guards, "class_exemptions": exemptions,
                    "reference_helper": prev_gov.get("reference_helper") or None,
                    "class_coverage": coverage({"guard_type": c.guard, "class_guard": guards,
                                                "class_exemptions": exemptions,
                                                "reference_helper": prev_gov.get("reference_helper")},
                                               with_repo)},
        verification={"validate_endpoint": "/audit/packs/{id}/guard".replace("{id}", pid)},
        provenance={"source": "class_packs", "detected_at": datetime.now(UTC).isoformat()},
    )


def emit(output_dir: str | Path, *, min_instances: int | None = None, min_repos: int | None = None,
         public_base_url: str = "") -> dict[str, Any]:
    """Create or refresh class packs and link (or unlink) their children, in the files and the index. Idempotent.

    The scan of every pack takes seconds, so it runs unlocked and only decides what to write. Each write then
    loads its pack again under ``pack_lock``, so a claim, resolution or guard recorded since the scan stands."""
    from auditor.agent_pack import (
        AgentCodingPack,
        _read_pack_yaml,
        load_pack,
        pack_lock,
        packs_dir,
        upsert_index_entries,
        write_pack,
    )

    out = Path(output_dir)
    min_instances = min_instances if min_instances is not None else limits.count("class_packs.min_instances")
    min_repos = min_repos if min_repos is not None else limits.count("class_packs.min_repos")
    tax = taxonomy()
    packs = [d for p in sorted(packs_dir(out).glob("*.yaml")) if (d := _read_pack_yaml(p)) and d.get("work_item_id")]
    groups: dict[str, list[dict[str, Any]]] = {}
    for d in packs:
        cls = child_class(d)
        c = tax.get(cls) if cls else None
        if d.get("kind") != KIND and c and c.guard in GUARD_PLANS and d.get("status", "open") in ACTIVE:
            groups.setdefault(cls, []).append(d)
    emitted, written, linked, unlinked = [], [], 0, 0
    parents: dict[str, str] = {}
    for cls, children in sorted(groups.items()):
        pid = class_pack_id(cls)
        with pack_lock(out):
            prev = load_pack(out, pid)
            if not (qualifies(children, min_instances=min_instances, min_repos=min_repos) or prev):
                continue
            pack = build(cls, children, prev, public_base_url=public_base_url)
            if prev is None or _material(prev) != _material(pack.to_dict()):
                write_pack(pack, out, preserve_status=True)
                written.append(pid)
        emitted.append(pid)
        for ch in children:
            parents[ch["work_item_id"]] = pid
    for d in packs:
        if d.get("kind") == KIND:
            continue
        want = parents.get(d["work_item_id"], "")
        if not _needs_link(d, want):
            continue
        with pack_lock(out):
            fresh_child = load_pack(out, d["work_item_id"])
            if fresh_child is None or child_class(fresh_child) != child_class(d) or not _needs_link(fresh_child, want):
                continue  # closed, reclassified or removed since the scan: the next emit reads it as it is
            p = AgentCodingPack.from_dict(fresh_child)
            if want:
                p.governance["class_parent"] = want
                linked += 1
            else:
                p.governance.pop("class_parent", None)
                unlinked += 1
            write_pack(p, out, preserve_status=False)
            written.append(p.work_item_id)
    with pack_lock(out):  # from the files as they are now: a status may have changed since each write above
        fresh = [AgentCodingPack.from_dict(d, fallback_id=pid) for pid in written if (d := load_pack(out, pid))]
        upsert_index_entries(out, fresh, public_base_url=public_base_url)
    return {"class_packs": emitted, "linked": linked, "unlinked": unlinked}


def _needs_link(d: dict[str, Any], want: str) -> bool:
    """Whether pack *d*'s ``class_parent`` must change to *want* ("" for none). A closed child keeps its link as it
    is (history); an active one follows its current class."""
    have = str((d.get("governance") or {}).get("class_parent") or "")
    return want != have and d.get("status", "open") in ACTIVE


def _material(d: dict[str, Any]) -> Any:
    """What a re-emit compares, leaving out timestamps so an unchanged pack isn't rewritten."""
    nar, gov = d.get("narrative") or {}, d.get("governance") or {}
    return (nar.get("title"), nar.get("description"), gov.get("children"), (d.get("priority") or {}).get("severity"))


# ── recording and proving guards ─────────────────────────────────────────────

RULE_TOOLS = frozenset({"ruff", "suite"})
_RULE_CLOSURE = re.compile(r"class_guard \([^)]*\): rule ")
_RULE_CODE = re.compile(r"^[A-Z]+[0-9]+$")
_SUITE_RULE = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")


def parse_rule(spec: str) -> dict[str, Any] | None:
    """``"ruff:B905,S110"`` → ``{"tool": "ruff", "select": ["B905", "S110"]}``; empty → None. ``suite`` is
    argus-ci's shared catalogue, by rule id: ``"suite:data-path-join"`` (#771)."""
    spec = (spec or "").strip()
    if not spec:
        return None
    tool, sep, codes = spec.partition(":")
    tool = tool.strip().lower()
    shape = _SUITE_RULE if tool == "suite" else _RULE_CODE
    select = sorted({c.strip().lower() if tool == "suite" else c.strip().upper() for c in codes.split(",") if c.strip()})
    if not sep or tool not in RULE_TOOLS or not select or not all(shape.match(c) for c in select):
        raise ValueError("rule must be a tool and its rule codes, like 'ruff:B905,S110,S112' or 'suite:data-path-join'")
    return {"tool": tool, "select": select}


def record_guard(output_dir: str | Path, pack_id: str, *, repo: str, commit: str, proof_test: str,
                 fixtures: list[str], note: str = "", public_base_url: str = "", rule: str = "") -> dict[str, Any]:
    """Record a merged guard for one repo. Proof and closure happen in the nightly step.
    *rule* (``"ruff:B905,S110"``) is the static rule the guard enforces; without one, no child
    closure can be attributed to the guard."""
    from auditor.agent_pack import AgentCodingPack, load_pack, pack_lock, upsert_index_entries, write_pack

    for name, v in (("repo", repo), ("commit", commit), ("proof_test", proof_test)):
        if not v or not str(v).strip():
            raise ValueError(f"{name} is required")
    # Store what was validated: a padded repo would key a guard no mirror lookup ever finds
    repo, commit, proof_test = str(repo).strip(), str(commit).strip().lower(), str(proof_test).strip()
    fixtures = [str(f).strip() for f in fixtures]
    if any(not f for f in fixtures):
        raise ValueError("fixtures must not contain blank paths")
    paths = [proof_test, *fixtures]
    if any(p.startswith("/") or ".." in Path(p).parts for p in paths):
        raise ValueError("proof_test and fixtures must be paths inside the repo")
    # The full sha, not a prefix: the mirror may not have the commit yet, so a mistyped prefix
    # would wait as "pending" forever, indistinguishable from a mirror that hasn't synced.
    if len(commit) != 40 or not all(ch in "0123456789abcdef" for ch in commit.lower()):
        raise ValueError("commit must be the full 40-char hex sha (git rev-parse <commit>)")
    parsed_rule = parse_rule(rule)
    with pack_lock(output_dir):  # load → change → write as one step, so a concurrent status change survives
        data = load_pack(output_dir, pack_id)
        if data is None or data.get("kind") != KIND:
            raise LookupError(f"no class pack {pack_id}")
        pack = AgentCodingPack.from_dict(data, fallback_id=pack_id)
        guards = _record(pack, repo, commit, proof_test, fixtures, note, parsed_rule)
        write_pack(pack, output_dir, preserve_status=False)
        upsert_index_entries(output_dir, [pack], public_base_url=public_base_url)
    return guards[repo]


MIN_EXEMPTION_CHARS = 20


def record_exemption(output_dir: str | Path, pack_id: str, *, repo: str, reason: str,
                     public_base_url: str = "") -> dict[str, Any]:
    """Record that *repo* won't carry the class's guard, and why (#771): it then counts as covered. Only a repo
    with open findings in the class can be exempted, so a mistyped name can't stand in for one. Returns the
    pack's coverage."""
    from auditor.agent_pack import AgentCodingPack, load_pack, pack_lock, upsert_index_entries, write_pack

    repo, reason = str(repo or "").strip(), " ".join(str(reason or "").split())
    if not repo:
        raise ValueError("repo is required")
    if len(reason) < MIN_EXEMPTION_CHARS:
        raise ValueError(f"an exemption needs a reason of at least {MIN_EXEMPTION_CHARS} characters")
    with pack_lock(output_dir):
        data = load_pack(output_dir, pack_id)
        if data is None or data.get("kind") != KIND:
            raise LookupError(f"no class pack {pack_id}")
        pack = AgentCodingPack.from_dict(data, fallback_id=pack_id)
        if repo not in _stored_affected(pack.governance):
            raise ValueError(f"{repo} has no open findings in this class; nothing to exempt")
        exempt = dict(pack.governance.get("class_exemptions") or {})
        exempt[repo] = {"reason": reason[:1000], "at": datetime.now(UTC).isoformat()}
        pack.governance["class_exemptions"] = exempt
        cov = refresh_coverage(pack)
        write_pack(pack, output_dir, preserve_status=False)
        upsert_index_entries(output_dir, [pack], public_base_url=public_base_url)
    return cov


def _record(pack: Any, repo: str, commit: str, proof_test: str, fixtures: list[str], note: str,
            rule: dict[str, Any] | None = None) -> dict[str, Any]:
    guards = dict(pack.governance.get("class_guard") or {})
    guards[repo] = {"commit": commit.lower(), "proof_test": proof_test, "fixtures": list(fixtures),
                    "note": note[:500], "recorded_at": datetime.now(UTC).isoformat(),
                    "proof": {"status": "pending", "note": "recorded; proven on the next nightly run"}}
    if rule:
        guards[repo]["rule"] = rule
    pack.governance["class_guard"] = guards
    refresh_coverage(pack)
    if pack.status == "open":
        pack.apply_status("in_progress", f"guard recorded for {repo} at {commit[:12]}")
    return guards


def _git(mirror: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=mirror, capture_output=True, text=True, timeout=120, check=False)


def _export(mirror: Path, rev: str, dest: Path) -> bool:
    """Export *rev* of *mirror* into *dest* as its own git checkout, the way validate_patch exports its base
    (``validate_base.export_tree``); False (never an exception) when that fails.

    A guard test may read git: ``tests/repo_files.repo_files()`` lists the tree with ``git ls-files``, and a
    bare ``git archive`` export made it exit 128, so a working guard was recorded as failed (#771). *dest* gets a
    local repository with ``HEAD`` at *rev*, no remote, borrowing the mirror's objects read-only through
    ``objects/info/alternates``: nothing is copied into or written to the mirror. An export that ends up without
    that repository is a failure, not a git-less tree a proof would misread."""
    from auditor.validate_base import BaseRef, export_tree

    try:
        top = _git(mirror, "rev-parse", "--absolute-git-dir")
        sha = _git(mirror, "rev-parse", "-q", "--verify", f"{rev}^{{commit}}")
        if top.returncode != 0 or sha.returncode != 0:
            return False
        if dest.exists():  # a second base() call: start from a clean export, never on top of a used one
            shutil.rmtree(dest)
        export_tree(BaseRef(git_dir=Path(top.stdout.strip()), ref=rev, sha=sha.stdout.strip()), mirror, dest)
    except (subprocess.TimeoutExpired, OSError, RuntimeError, tarfile.TarError) as exc:
        logger.warning("class guard: could not export %s at %s: %s", mirror, rev, exc)
        return False
    if not (dest / ".git").is_dir():
        logger.warning("class guard: the export of %s at %s has no git checkout", mirror, rev)
        return False
    return True


ProofRunner = Callable[[Path, Callable[[], Path | None], list[str]], Any]


def default_runner(output_dir: Path) -> ProofRunner:
    """``evidence.run_repro`` confined as validate_patch runs it: under a tripwire and a repo scope. Without the
    first a confined test keeps the real HOME, which the sandbox won't let it read: every ``git`` call in it died on
    ``~/.gitconfig``, so a working guard was recorded as failed (#771). Without the second a guard in a monorepo's
    ``scripts/`` can't read the code it checks. The scope names no repo, so no network allowance applies. A run that
    prints a decoy has no results: it proves nothing."""
    from auditor import netns, tripwire
    from auditor.evidence import ReproResult, run_repro

    venv = Path(os.getenv("AI_AUDIT_VALIDATE_VENV_DIR") or output_dir / "_validate_venvs")
    node = Path(os.getenv("AI_AUDIT_VALIDATE_NODE_DIR") or output_dir / "_validate_node")

    def run(tree: Path, base: Callable[[], Path | None], tests: list[str]) -> ReproResult:
        with (tempfile.TemporaryDirectory(prefix="class-guard-home-") as tmp,
              tripwire.armed(Path(tmp) / "home") as wire, netns.repo_scope("", tree.parent)):
            res = run_repro(tree, base, tests, venv_cache=venv, node_cache=node)
            return ReproResult(tool=res.tool, notes=[wire.reason()]) if wire.tripped else res

    return run


def prove(rec: dict[str, Any], mirror: Path | None, runner: ProofRunner) -> dict[str, Any]:
    """Merged and proven? Returns the new ``proof`` dict for the guard record."""
    from auditor.pack_gc import Mirror

    now = datetime.now(UTC).isoformat()
    m = Mirror(mirror)
    if not m.ok or m.path is None:
        return {"status": "pending", "note": "no mirror for this repo", "at": now}
    sha = rec["commit"]
    # the record is re-read from a pack file: a ref name (HEAD, dev, HEAD~3) would resolve in
    # cat-file / merge-base / show and be proven against whatever that name points at now
    if not isinstance(sha, str) or re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", sha) is None:
        return {"status": "failed", "note": "commit is not a full object id", "at": now}
    if _git(m.path, "cat-file", "-e", f"{sha}^{{commit}}").returncode != 0:
        return {"status": "pending", "note": "the mirror doesn't have this commit yet", "at": now}
    if _git(m.path, "merge-base", "--is-ancestor", sha, m.ref).returncode != 0:
        return {"status": "pending", "note": f"not merged to {m.ref} yet", "at": now}
    dev_sha = _git(m.path, "rev-parse", m.ref).stdout.strip()
    merged_at = _git(m.path, "show", "-s", "--format=%cI", sha).stdout.strip()
    tests = [rec["proof_test"], *rec.get("fixtures", [])]
    with tempfile.TemporaryDirectory(prefix="class-guard-") as tmp:
        tree, before = Path(tmp) / "dev", Path(tmp) / "before"
        if not _export(m.path, dev_sha, tree):
            return {"status": "pending", "note": "could not export dev", "at": now}
        # the record is re-read from a pack file, so check containment again: an absolute or ``..`` path
        # would test (and run) a host file instead of one in the exported dev tree
        root = tree.resolve()
        escaping = [t for t in tests if Path(t).is_absolute() or not (tree / t).resolve().is_relative_to(root)]
        if escaping:
            return {"status": "failed", "note": f"outside the repo: {', '.join(escaping)}", "at": now,
                    "dev_sha": dev_sha}
        missing = [t for t in tests if not (tree / t).is_file()]
        if missing:
            return {"status": "failed", "note": f"not on dev: {', '.join(missing)}", "at": now, "dev_sha": dev_sha}

        def base() -> Path | None:
            return before if _export(m.path, f"{sha}^", before) else None

        res = runner(tree, base, tests)
    patched = getattr(res, "patched", {}) or {}
    # only a test that passed on dev shows the guard working: a skipped one proves nothing, even when
    # the runner lists it as a repro
    proof_passed = [t for t, s in patched.items()
                    if s == "passed" and t.split("::", 1)[0] == rec["proof_test"]]
    # ... and only the proof test's own: a fixture that flips while the proof test passes either way proves
    # nothing about the guard
    repro = [t for t in getattr(res, "repro", []) or [] if t in proof_passed]
    failing = sorted(t for t, s in patched.items() if s != "passed" and s != "skipped")
    proof = {"at": now, "dev_sha": dev_sha, "merged_at": merged_at, "tests": sorted(patched),
             "repro": repro, "notes": list(getattr(res, "notes", []) or [])[:5]}
    if not patched:
        return {**proof, "status": "failed", "note": "the proof test produced no results on dev"}
    if failing:
        return {**proof, "status": "failed", "note": f"failing on dev: {', '.join(failing[:5])}"}
    if not proof_passed:
        return {**proof, "status": "failed", "note": "no test of the proof test passed on dev (all skipped)"}
    if not repro:
        return {**proof, "status": "failed",
                "note": "the proof test also passes without the guard, so it doesn't show the guard working"}
    return {**proof, "status": "proven", "note": f"{len(repro)} test(s) pass with the guard and fail without it"}


# ── closing children ─────────────────────────────────────────────────────────

def _ts(s: str) -> datetime | None:
    try:
        t = datetime.fromisoformat(s)
        return t if t.tzinfo else t.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class RuleHit:
    line: int
    code: str
    text: str  # the source line, as written


RuleRunner = Callable[[str, str, dict[str, Any]], "list[RuleHit] | None"]


def _source_rows(source: str) -> list[str]:
    rows = re.split(r"\r\n|\r|\n", source)
    if source.endswith(("\n", "\r")):  # a trailing break ends the last line; it is not another row
        rows.pop()
    return rows


def rule_hits(source: str, path: str, rule: dict[str, Any]) -> list[RuleHit] | None:
    """The guard rule's hits in *source* (as file *path*), noqa disabled: a waived line is still the
    pattern. None when the rule can't run (no ruff, no catalogue, a crash), which must never read as "no hits"."""
    if rule.get("tool") == "suite":
        from auditor import suite_rules

        found = suite_rules.source_hits(source, path, rule["select"])
        text = _source_rows(source)
        return None if found is None else [RuleHit(n, r, text[n - 1]) for r, n in found if 0 < n <= len(text)]
    exe = shutil.which("ruff") or str(Path(sys.executable).with_name("ruff"))
    if rule.get("tool") != "ruff" or not Path(exe).is_file():
        return None
    try:
        r = subprocess.run([exe, "check", "--isolated", "--no-cache", "--ignore-noqa", "--output-format", "json",
                            "--select", ",".join(rule["select"]), "--stdin-filename", path, "-"],
                           check=False, input=source, capture_output=True, text=True, timeout=120)
        data = json.loads(r.stdout or "null")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if r.returncode not in (0, 1) or not isinstance(data, list):
        return None
    # A file ruff couldn't parse was never checked: its diagnostic has no rule code (null, E999, or
    # "invalid-syntax" depending on the version), and dropping it would read as "no hits".
    if any(not isinstance(h, dict) or not _RULE_CODE.match(str(h.get("code") or "")) or h.get("code") == "E999"
           for h in data):
        return None
    # Ruff numbers rows only by \n, \r\n and \r. str.splitlines() also breaks on \v, \f,
    # \x1c-\x1e, \x85, U+2028 and U+2029, so every later row would be the wrong text.
    lines = _source_rows(source)
    out = []
    for h in data:
        row = int((h.get("location") or {}).get("row") or 0)
        if _selected(h["code"], rule["select"]) and 0 < row <= len(lines):
            out.append(RuleHit(row, h["code"], lines[row - 1]))
    return out


# Selectors that name a group of linters, not one linter's code prefix.
_RUFF_GROUPS = {"PL": ("PLC", "PLE", "PLR", "PLW")}


def _covers(sel: str, code: str) -> bool:
    if sel in ("ALL", code):
        return True
    if sel in _RUFF_GROUPS:
        return any(_covers(g, code) for g in _RUFF_GROUPS[sel])
    # Like ruff, a selector is a linter prefix or a linter prefix and the start of the number ("B9" selects
    # B901 to B905). A bare letter match isn't enough: "E" must not select EM101, nor "PT" PTH100.
    return code.startswith(sel) and (sel[-1].isdigit() or code[len(sel):len(sel) + 1].isdigit())


def _selected(code: str, select: list[str]) -> bool:
    """Whether ruff's ``--select`` entries cover *code*, by ruff's selector rules; "ALL" is every rule."""
    return any(_covers(s, code) for s in select)


_STOP_NAMES = frozenset(keyword.kwlist) | frozenset(dir(builtins)) | {"self", "cls"}
_TEXT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


def _code_names(lines: list[str]) -> set[str]:
    """Identifiers in *lines* of code (comments and strings skipped), lowercased."""
    out: set[str] = set()
    try:
        for tok in generate_tokens(io.StringIO("\n".join(x.strip() for x in lines) + "\n").readline):
            if tok.type == NAME and len(tok.string) >= 3 and tok.string not in _STOP_NAMES:
                out.add(tok.string.lower())
    except (TokenError, SyntaxError):  # a partial statement: keep what was read
        pass
    return out


def _distinctive(name: str) -> bool:
    return "_" in name.strip("_") or any(c.isdigit() for c in name) or len(name) >= 6


def _norm_code(line: str) -> str:
    """Whitespace-collapsed *line* with a trailing comment removed. A ``#`` inside a string literal
    is not a comment: ``color = "#fff"`` and ``color = "#000"`` must not compare equal."""
    cut: int | None = None
    try:
        # One physical line, plus the break tokenize needs to finish it. A COMMENT token's column is
        # an index into that line; ``#`` inside a string (or an unclosed one) is not a COMMENT.
        for tok in generate_tokens(io.StringIO(line + "\n").readline):
            if tok.type == COMMENT and tok.start[0] == 1:
                cut = tok.start[1]
                break
    except (TokenError, SyntaxError):  # unclosed string or paren: keep '#' we could not prove is a comment
        pass
    return " ".join((line if cut is None else line[:cut]).split())


def rule_attributed(hit: RuleHit, lines: list[str], finding_text: str, snippet: str = "") -> set[str]:
    """The identifiers that tie *hit* to a finding, or an empty set. The hit's line is used; for an
    ``except`` line, which names nothing of its own, so is the ``try`` body up to three lines above
    it. Two shared names with one distinctive attribute it; one distinctive name is enough when the
    hit's code also sits in the finding's cited snippet."""
    window = [lines[hit.line - 1]]
    if _norm_code(window[0]).startswith("except"):
        above = [x for x in lines[max(0, hit.line - 4):hit.line - 1] if x.strip()]
        window = above + window
    text = {t.lower() for t in _TEXT_NAME.findall(finding_text)}
    shared = _code_names(window) & text
    if not any(_distinctive(n) for n in shared):
        return set()
    in_snippet = bool(_norm_code(hit.text)) and _norm_code(hit.text) in {
        _norm_code(x.split("|", 1)[1]) for x in snippet.splitlines() if "|" in x}
    return shared if len(shared) >= 2 or in_snippet else set()


def judge_child(child: Any, proof: dict[str, Any], scans: list[Any], mirror: Any, rec: dict[str, Any] | None = None,
                finding_text: str = "", runner: RuleRunner | None = None) -> tuple[str, str]:
    """``("close" | "exception" | "wait" | "unattributed", reason)`` for one active child in a repo
    with a proven guard. *child* is a ``trust_metrics.PackView``; *scans* are that repo's scans,
    oldest first; *finding_text* is the child's title, description and recommendation."""
    from auditor.pack_gc import _reported, nightly_covers

    rule = (rec or {}).get("rule")
    if not rule:
        return "unattributed", "the guard has no static rule, so no closure can be attributed to it"
    if mirror is None or not mirror.ok or mirror.path is None:
        return "wait", "no mirror to read the code before the guard"
    runner = runner or rule_hits
    # The mirror may not have fetched the guard yet (or is shallow): that's no proof the file was absent.
    if _git(mirror.path, "cat-file", "-e", f"{rec['commit']}^1^{{commit}}").returncode != 0:
        return "wait", "the mirror doesn't have the commit before the guard"
    before = _git(mirror.path, "show", f"{rec['commit']}^1:{child.path}")
    if before.returncode != 0:
        return "unattributed", "the file wasn't there before the guard"
    pre = runner(before.stdout, child.path, rule)
    if pre is None:
        return "wait", f"couldn't run the guard rule ({rule.get('tool')})"
    lines = before.stdout.splitlines()
    tied = [(h, names) for h in pre if (names := rule_attributed(h, lines, finding_text, child.snippet or ""))]
    if not tied:
        return "unattributed", "the guard's rule didn't fire on this finding's code before the guard"
    files = mirror.files()
    if files is None:
        return "wait", "can't list the files on dev"
    now = mirror.lines(child.path) if child.path in files else []
    if now is None:
        return "wait", "can't read the file on dev"
    dev = runner("\n".join(now) + "\n", child.path, rule) if now else []
    if dev is None:
        return "wait", f"couldn't run the guard rule ({rule.get('tool')}) on dev"
    on_dev = {(h.code, _norm_code(h.text)) for h in dev}
    where = ", ".join(f"{h.code} at {child.path}:{h.line} ({'/'.join(sorted(n)[:3])})" for h, n in tied[:3])
    still = [h for h, _ in tied if (h.code, _norm_code(h.text)) in on_dev]
    if still:
        return "exception", f"rule {still[0].code} still fires on dev (or is waived by a noqa): {where}"
    merged = _ts(proof.get("merged_at") or "")
    reopened = person_close.reopened_at(child.history)  # what was so before a person reopened it closes nothing
    after = [s for s in scans if merged and s.at > max(merged, reopened or merged)]
    clause = ""
    if nightly_covers(child.path, repo_root=mirror.path, repo=child.repo):
        if not after:
            return "wait", "no nightly scan since the guard merged" + (" and a person reopened it" if reopened else "")
        if _reported(child, after[-1]):
            return "exception", f"still reported by scan {after[-1].run_id} after the guard merged"
        clause = f"; scan {after[-1].run_id} doesn't report it"
    elif reopened and not ((changed := mirror.last_change(child.path)) and changed > reopened):
        return "wait", "a person reopened it, and its file hasn't changed since"
    return "close", f"rule {where} fired before the guard and not on dev{clause}"


def _without_proof(rec: dict[str, Any]) -> dict[str, Any]:
    return {k: val for k, val in rec.items() if k != "proof"}


def _guard_matches(out: Path, pack_id: str, repo: str, rec: dict[str, Any]) -> bool:
    """Whether *pack_id*'s current guard record on disk for *repo* is still the one *rec* was proved for."""
    from auditor.agent_pack import load_pack

    pdata = load_pack(out, pack_id) or {}
    frec = ((pdata.get("governance") or {}).get("class_guard") or {}).get(repo)
    return isinstance(frec, dict) and _without_proof(frec) == _without_proof(rec)


def run(output_dir: str | Path | None = None, *, session=None, mirrors_path: str | Path | None = None,
        runner: ProofRunner | None = None, dry_run: bool = False, public_base_url: str = "") -> dict[str, Any]:
    """Emit class packs, prove recorded guards, close children whose guard holds."""
    from auditor.agent_pack import (
        AgentCodingPack,
        load_pack,
        pack_lock,
        rebuild_index,
        refresh_pack_rag,
        write_pack,
    )
    from auditor.pack_gc import Mirror, mirror_paths
    from auditor.trust_metrics import load_packs, load_scans

    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    rep: dict[str, Any] = {"at": datetime.now(UTC).isoformat(), "dry_run": dry_run}
    if not dry_run:
        rep["emit"] = emit(out, public_base_url=public_base_url)
    mpaths = mirror_paths(mirrors_path)
    runner = runner or default_runner(out)
    views = {v.id: v for v in load_packs(out)}
    scans_by_repo: dict[str, list[Any]] | None = None
    proofs, closed, exceptions, waiting, unattributed = [], [], [], [], []
    changed = False
    for v in [x for x in views.values() if x.kind == KIND]:
        data = load_pack(out, v.id) or {}
        gov = data.get("governance") or {}
        guards = dict(gov.get("class_guard") or {})
        touched = False
        new_proofs: dict[str, dict[str, Any]] = {}
        for repo, rec in guards.items():
            bad = _bad_guard_record(rec)
            if bad:  # one malformed record is reported and skipped, never a crash mid-run
                proofs.append({"pack": v.id, "repo": repo, "status": "invalid", "note": bad})
                continue
            proof = rec.get("proof") or {}
            dev_now = ""
            if mpaths.get(repo) and Mirror(mpaths[repo]).ok:
                mm = Mirror(mpaths[repo])
                dev_now = _git(mm.path, "rev-parse", mm.ref).stdout.strip() if mm.path else ""
            if proof.get("status") != "proven" and not (proof.get("status") == "failed" and proof.get("dev_sha") == dev_now):
                proof = prove(rec, mpaths.get(repo), runner)
                rec["proof"] = proof
                new_proofs[repo] = proof
                touched = True
                proofs.append({"pack": v.id, "repo": repo, "status": proof["status"], "note": proof.get("note", "")})
            if proof.get("status") != "proven":
                continue
            if not _guard_matches(out, v.id, repo, rec):
                continue
            if scans_by_repo is None:
                scans_by_repo = _scans_by_repo(session, load_scans)
            mirror = Mirror(mpaths.get(repo)) if mpaths.get(repo) else None
            for cid in gov.get("children") or []:
                ch = views.get(cid)
                if ch is None or ch.repo != repo or ch.status not in ACTIVE:
                    continue
                narrative = (load_pack(out, cid) or {}).get("narrative") or {}
                text = " ".join(str(narrative.get(k) or "") for k in ("title", "description", "recommendation"))
                verdict, why = judge_child(ch, proof, scans_by_repo.get(repo, []), mirror, rec, text)
                item = {"pack": cid, "parent": v.id, "repo": repo, "reason": why}
                if verdict in ("wait", "unattributed"):
                    (waiting if verdict == "wait" else unattributed).append(item)
                    continue
                if dry_run:
                    (closed if verdict == "close" else exceptions).append(item)
                    continue
                # Locked fresh load → write: a status, exception, or guard change recorded since `views` was read stands.
                resolved = None
                stale_guard = False
                with pack_lock(out):
                    if not _guard_matches(out, v.id, repo, rec):
                        stale_guard = True
                    else:
                        cdata = load_pack(out, cid)
                        if not cdata or cdata.get("status") not in ACTIVE:
                            continue  # moved meanwhile: not closed or excepted by this run, so not reported as such
                        cp = AgentCodingPack.from_dict(cdata, fallback_id=cid)
                        if verdict == "close":
                            cp.apply_status("resolved", f"class_guard ({v.id}): {why}"[:2000])
                            cp.verification["evidence"] = {"kind": "class_guard", "parent": v.id, "repo": repo,
                                                           "guard_commit": rec.get("commit"),
                                                           "proof": proof.get("repro", []),
                                                           "rule": rec.get("rule"), "reason": why}
                            write_pack(cp, out, preserve_status=False)
                            resolved = cp.to_dict()
                        elif (cp.governance.get("class_exception") or {}).get("reason") != why:
                            cp.governance["class_exception"] = {"parent": v.id, "reason": why,
                                                                "at": datetime.now(UTC).isoformat()}
                            write_pack(cp, out, preserve_status=False)
                        changed = True
                if stale_guard:
                    break
                (closed if verdict == "close" else exceptions).append(item)
                if resolved is not None:  # a network call, outside the lock
                    refresh_pack_rag(out, resolved)
        if dry_run:
            continue
        # Locked load → write, so a guard, exemption or status recorded meanwhile isn't overwritten by a stale copy.
        with pack_lock(out):
            fresh = load_pack(out, v.id) or {}
            if not fresh:
                continue
            if touched:  # merge only the new proofs, onto the guard each was run for, into the fresh copy
                fguards = dict((fresh.get("governance") or {}).get("class_guard") or {})
                merged = False
                for repo, proof in new_proofs.items():
                    frec = fguards.get(repo)
                    # The same record the proof ran for: a guard re-recorded meanwhile (even at the same commit,
                    # with another proof test or rule) waits for its own proof.
                    if isinstance(frec, dict) and _without_proof(frec) == _without_proof(guards[repo]):
                        fguards[repo] = {**frec, "proof": proof}
                        merged = True
                if merged:
                    pack = AgentCodingPack.from_dict(fresh, fallback_id=v.id)
                    pack.governance["class_guard"] = fguards
                    write_pack(pack, out, preserve_status=False)
                    fresh = pack.to_dict()
                    changed = True
            # Done when every repo with open findings in the class is covered (#771): one repo's guard is progress.
            fgov = fresh.get("governance") or {}
            cov = coverage(fgov, _affected(out, fgov.get("children") or []))
            resolve = fresh.get("status") in ACTIVE and cov["done"] and not person_close.reopened_after(
                fresh.get("status_history"), _covered_at(fgov))
            if resolve or fgov.get("class_coverage") != cov:
                pack = AgentCodingPack.from_dict(fresh, fallback_id=v.id)
                pack.governance["class_coverage"] = cov
                if resolve:
                    pack.apply_status("resolved", f"class coverage complete: {coverage_line(cov)}")
                write_pack(pack, out, preserve_status=False)
                changed = True
    if changed:
        rebuild_index(out, public_base_url=public_base_url)
    rep.update({"proofs": proofs, "closed": closed, "exceptions": exceptions, "waiting": len(waiting),
                "unattributed": len(unattributed), "waiting_reasons": dict(Counter(w["reason"] for w in waiting))})
    if not dry_run:
        (out / REPORT_NAME).write_text(json.dumps(rep, indent=1))
    return rep


def recheck_resolved(output_dir: str | Path | None = None, *, dry_run: bool = False,
                     public_base_url: str = "") -> dict[str, Any]:
    """Re-evaluate every resolved class pack under the coverage rule (#771) and, unless *dry_run*, reopen each one
    with a repo still uncovered (one with no open findings left has nothing to reopen for). A pack a person resolved by override is listed, never reopened: that was a
    decision. Each reopen is compare-and-set on ``resolved``, so a pack that moved meanwhile is left alone."""
    from auditor.agent_pack import (
        OVERRIDE_PREFIX,
        PackStatusConflict,
        _read_pack_yaml,
        packs_dir,
        update_pack_status,
    )

    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    reopen, kept_override, covered = [], [], []
    for f in sorted(packs_dir(out).glob(f"{class_pack_id('')}*.yaml")):
        data = _read_pack_yaml(f)
        if not data or data.get("kind") != KIND or data.get("status") != "resolved":
            continue
        gov = data.get("governance") or {}
        cov = coverage(gov, _affected(out, gov.get("children") or []))
        item = {"pack": data["work_item_id"], "covered": cov["n_covered"], "total": cov["n_total"],
                "remaining": cov["remaining"], "open_findings": sum(cov["repos"][r]["open"] for r in cov["affected"])}
        if not cov["remaining"]:  # done, or no open findings left: nothing uncovered to reopen for
            covered.append(item)
        elif str(data.get("status_note") or "").startswith(OVERRIDE_PREFIX):
            kept_override.append(item)
        else:
            reopen.append(item)
    reopened = 0
    if not dry_run:
        for item in reopen:
            try:
                update_pack_status(out, item["pack"], "open",
                                   f"class coverage incomplete: {item['covered']} of {item['total']} repos with open "
                                   f"findings covered; remaining: {', '.join(r or '(unreadable child)' for r in item['remaining'])[:400]}",
                                   public_base_url=public_base_url, expect=frozenset({"resolved"}))
                reopened += 1
            except PackStatusConflict:
                item["skipped"] = "its status changed since the check"
    return {"dry_run": dry_run, "reopen": reopen, "reopened": reopened, "kept_override": kept_override,
            "covered": covered}


def _child_pack(out: Path, cid: str) -> dict[str, Any] | None:
    """A child pack's data; None only when the child pack is gone (no file). A file that exists but
    can't be read stays in the way as an open child: unread is never closed."""
    from auditor.agent_pack import load_pack, pack_file_path

    data = load_pack(out, cid)
    if data is not None:
        return data
    return {} if pack_file_path(out, cid).exists() else None


def _covered_at(gov: dict[str, Any]) -> datetime | None:
    """When the class last got more coverage: its newest proof or exemption."""
    times = [_ts((g.get("proof") or {}).get("at") or "") for g in (gov.get("class_guard") or {}).values() if isinstance(g, dict)]
    times += [_ts(e.get("at") or "") for e in (gov.get("class_exemptions") or {}).values() if isinstance(e, dict)]
    return max((t for t in times if t), default=None)


def _scans_by_repo(session, load_scans) -> dict[str, list[Any]]:
    if session is None:
        from auditor import ui

        with ui._db_session() as s:
            scans = load_scans(s)
    else:
        scans = load_scans(session)
    out: dict[str, list[Any]] = {}
    for s in scans:
        out.setdefault(s.repo, []).append(s)
    return out


def run_quietly(output_dir: str | Path | None = None, **kw: Any) -> dict[str, Any]:
    """Nightly step: never fails the run."""
    if not enabled():
        return {"skipped": "AI_AUDIT_CLASS_PACKS=0"}
    try:
        from conductor.publish import public_base_url

        r = run(output_dir, public_base_url=public_base_url(), **kw)
        return {"emit": r.get("emit"), "proofs": len(r["proofs"]), "closed": len(r["closed"]),
                "exceptions": len(r["exceptions"]), "waiting": r["waiting"],
                "unattributed": r.get("unattributed", 0)}
    except Exception as exc:  # a housekeeping failure must not fail the audit
        logger.exception("class packs failed")
        return {"error": str(exc)[:300]}


# ── the gate ─────────────────────────────────────────────────────────────────

def lifecycle_metric(output_dir: str | Path) -> dict[str, Any]:
    """For the ``class_packs.lifecycle`` gate: of the children a class guard closed by its own rule,
    the share that stayed closed (never reopened, never recurred as a new pack). A closure counts
    only when it was rule-attributed (note ``class_guard (…): rule …``); an older closure that rested
    on the scan's silence alone doesn't."""
    from auditor.trust_metrics import load_packs

    views = load_packs(output_dir)
    recurred = {v.recurrence_of for v in views if v.recurrence_of}
    closed = held = 0
    for v in views:
        hist = v.history
        idx = [i for i, h in enumerate(hist) if h.get("status") == "resolved"
               and _RULE_CLOSURE.match(str(h.get("note") or ""))]
        if not idx:
            continue
        closed += 1
        later = hist[idx[0] + 1:]
        if v.id not in recurred and not any(h.get("status") in ACTIVE for h in later):
            held += 1
    return {"n": closed, "held": held, "rate": round(held / closed, 4) if closed else None}
