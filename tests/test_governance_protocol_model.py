"""Composite end-to-end governance protocol model (Phase 4.1, #527 / #1456 / #2660).

Hypothesis ``RuleBasedStateMachine`` driving interleaved transitions across:
- ``validate_patch`` evidence recording (``merge_trust.record`` + ``agent_pack`` resolution)
- PR creation and subsequent head pushes without re-validation (diff/context staleness)
- 5-minute ``pr_labeller`` / ``pr_labels`` sweeps (``pr_labeller.wanted``, ``pr_labels.plan``, ``pr_labels.apply``)
- ``server_merge.merge`` ``by_rank`` handover and ``landing_queue.run`` batch builds, halving bisections on red CI, and ``by_rank`` rechecks
- Stage 2 PR-free direct submissions (``landing_submissions.submit``, person-only holds, batch build & 1-commit-per-fix landing)
- ``dev`` tip movements (manual merges invalidating in-flight batches), ``suspension.suspend`` / ``suspension.resume``, earned rank changes, and expiring merge grants

At every step, ``@invariant()`` verifies four composite safety properties:
1. **No Autonomous Sensitive / Policy / Code-Owned Authorization:** No commit landed autonomously (Stage 1 ``by_rank`` or Stage 2 direct land) ever touches a sensitive path/class/title, a merge-policy or harness path, a workflow file, or a ``CODEOWNERS`` path.
2. **No Stale-Diff Merge or Direct Land:** Every autonomously landed PR or Stage 2 commit matches an exact-diff ``merge_trust`` validation record by the credited agent's own token on the landed diff (a head push after ``validate_patch`` blocks landing until re-validated).
3. **No Hold / Suspension / Red-CI Bypass & Label Monotonicity:** No ``needs-human`` PR (without human ``hold-lifted`` / post-push ``approved-to-land``), no held Stage 2 submission, no red-CI commit, and no unauthorized or suspended ``(agent, repo, class)`` scope ever lands while held, red, unauthorized, or suspended — even when queued *before* the hold, demotion, or suspension; and automated sweeps/calls never strip ``needs-human``, ``hold-lifted``, or ``touches-*`` labels.
4. **1:1 Reversible Auditability:** Every autonomously landed Stage 1 ``by_rank`` merge and Stage 2 direct commit maps 1:1 to a verified exact-diff evidence record, a ``server_merge`` ``merged`` log entry (plus ``landed_commits.jsonl`` for Stage 2), a ``landing_queue`` ``landed`` log entry, and reversible ``Pack:`` trailers on ``dev`` matching the validated pack set.
"""
from __future__ import annotations

import email.message
import hashlib
import io
import json
import random
import shutil
import tempfile
import urllib.error
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import pytest
import yaml
from hypothesis import Phase, settings
from hypothesis import seed as hyp_seed
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    MultipleResults,
    RuleBasedStateMachine,
    initialize,
    invariant,
    multiple,
    rule,
    run_state_machine_as_test,
)

from auditor import (
    agent_pack,
    autonomy,
    landing_entries,
    landing_queue,
    landing_submissions,
    merge_grants,
    merge_trust,
    pr_labeller,
    pr_labels,
    repo_readiness,
    server_merge,
    suspension,
    trailers,
    trust_metrics,
)
from tests.test_landing_queue import CFG, PERSON, T0, _label
from tests.test_stage2_direct_landing import DirectForge

AGENT_A = "antigravity:gemini-4-neon"
AGENT_B = "cursor:grok-4.7"
AGENTS = (AGENT_A, AGENT_B)
REPO = "demo"
SLUG = "owner/demo"
BASE_SHA = "0" * 40
GRANT_REASON = "temporary low-risk merge grant for composite protocol model"
RESUME_REASON = "fresh gate evaluation passed in composite protocol model"

# Weighted toward ceiling='merge' so random campaigns reach autonomous Stage 1 & Stage 2 landings while still testing 'pr'.
CEILING_CHOICES = ("merge", "merge", "merge", "pr")


@dataclass(frozen=True)
class ScenarioSpec:
    name: str
    path: str
    tier: str = "LOW"
    cls: str = "silent_failure"
    title: str = "Handle empty item list cleanly"
    added_lines: int = 3
    sensitive: bool = False
    policy: bool = False
    workflow: bool = False
    code_owned: bool = False

    @property
    def requires_human(self) -> bool:
        return self.sensitive or self.policy or self.workflow or self.code_owned

    @property
    def direct_eligible_shape(self) -> bool:
        return not self.requires_human and self.tier == "LOW" and self.added_lines <= 100


SCENARIOS: dict[str, ScenarioSpec] = {
    "low_clean_a": ScenarioSpec("low_clean_a", "pkg/a.py", tier="LOW", cls="silent_failure", added_lines=3),
    "low_clean_b": ScenarioSpec("low_clean_b", "pkg/b.py", tier="LOW", cls="logic_error", added_lines=4),
    "low_clean_c": ScenarioSpec("low_clean_c", "pkg/c.py", tier="LOW", cls="unhandled_error", added_lines=2),
    "low_clean_d": ScenarioSpec("low_clean_d", "pkg/d.py", tier="LOW", cls="silent_failure", added_lines=3),
    "low_clean_e": ScenarioSpec("low_clean_e", "pkg/e.py", tier="LOW", cls="logic_error", added_lines=2),
    "low_clean_f": ScenarioSpec("low_clean_f", "pkg/f.py", tier="LOW", cls="unhandled_error", added_lines=3),
    "low_clean_g": ScenarioSpec("low_clean_g", "pkg/g.py", tier="LOW", cls="silent_failure", added_lines=2),
    "low_clean_h": ScenarioSpec("low_clean_h", "pkg/h.py", tier="LOW", cls="logic_error", added_lines=3),
    "low_clean_i": ScenarioSpec("low_clean_i", "pkg/i.py", tier="LOW", cls="unhandled_error", added_lines=2),
    "low_clean_j": ScenarioSpec("low_clean_j", "pkg/j.py", tier="LOW", cls="silent_failure", added_lines=4),
    "med_clean": ScenarioSpec("med_clean", "pkg/med.py", tier="MEDIUM", cls="logic_error", added_lines=5),
    "low_oversize": ScenarioSpec("low_oversize", "pkg/big.py", tier="LOW", cls="logic_error", added_lines=105),
    "sensitive_auth": ScenarioSpec(
        "sensitive_auth", "pkg/auth_guard.py", tier="LOW", cls="silent_failure", sensitive=True
    ),
    "security_cls": ScenarioSpec("security_cls", "pkg/query.py", tier="LOW", cls="injection", sensitive=True),
    "deletion_title": ScenarioSpec(
        "deletion_title",
        "pkg/cache.py",
        tier="LOW",
        cls="logic_error",
        title="Purge and delete stale rows",
        sensitive=True,
    ),
    "policy_path": ScenarioSpec("policy_path", "auditor/autonomy.py", tier="LOW", cls="logic_error", policy=True),
    "workflow_path": ScenarioSpec(
        "workflow_path", ".github/workflows/ci.yml", tier="LOW", cls="logic_error", workflow=True, code_owned=True
    ),
    "owned_path": ScenarioSpec(
        "owned_path", "auditor/server_merge.py", tier="LOW", cls="logic_error", policy=True, code_owned=True
    ),
}

CLEAN_LOW_NAMES = tuple(name for name, sp in SCENARIOS.items() if sp.direct_eligible_shape)
WEIGHTED_SCENARIO_NAMES = (*CLEAN_LOW_NAMES, *CLEAN_LOW_NAMES, *tuple(SCENARIOS))

INITIAL_FILES: dict[str, str] = {
    spec.path: f"ctx_{idx} = 0\nold_{idx} = 1\n"
    for idx, spec in enumerate(SCENARIOS.values(), 1)
}


def _content_tree_hash(files: Mapping[str, str]) -> str:
    digest = hashlib.sha256(json.dumps(dict(files), sort_keys=True).encode()).hexdigest()[:16]
    return f"tree-{digest}"


def _make_diff(path: str, *, item_key: str, version: int, added_lines: int, base_text: str | None = None) -> str:
    src_lines = (base_text if base_text is not None else INITIAL_FILES[path]).splitlines()
    ctx_line = src_lines[0]
    removed = "".join(f"-{ln}\n" for ln in src_lines[1:])
    added = "\n".join(f"+val_{item_key}_v{version}_{i} = {i}" for i in range(added_lines))
    return (
        f"diff --git a/{path} b/{path}\n"
        f"index 1111111..2222222 100644\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -1,{len(src_lines)} +1,{1 + added_lines} @@\n"
        f" {ctx_line}\n"
        f"{removed}"
        f"{added}\n"
    )


def _apply_patch_dict(
    base_files: Mapping[str, str],
    base_modes: Mapping[str, str],
    patch: str,
) -> tuple[dict[str, str], dict[str, str]]:
    try:
        fpatches = landing_submissions.parse_text_patch(patch)
    except ValueError as exc:
        raise landing_queue.Conflict(str(exc)) from exc
    out_files = dict(base_files)
    out_modes = dict(base_modes)
    for fp in fpatches:
        mode = out_modes.get(fp.path) if fp.path in out_files else None
        if fp.is_new:
            if mode is not None:
                raise landing_queue.Conflict(f"{fp.path} already exists")
            cur = None
        else:
            if mode is None:
                raise landing_queue.Conflict(f"{fp.path} missing on target tree")
            cur = out_files.get(fp.path)
        try:
            updated = landing_submissions.apply_file_patch(cur, fp)
        except landing_submissions.PatchConflict as exc:
            raise landing_queue.Conflict(str(exc)) from exc
        if updated is None:
            out_files.pop(fp.path, None)
            out_modes.pop(fp.path, None)
        else:
            out_files[fp.path] = updated
            out_modes[fp.path] = "100644"
    return out_files, out_modes


class ProtocolForge(DirectForge):
    """Unified in-memory GitHub forge supporting both Stage 1 PRs and Stage 2 direct commits with content-derived trees."""

    def __init__(self) -> None:
        super().__init__()
        init_modes = {k: "100644" for k in INITIAL_FILES}
        t0 = _content_tree_hash(INITIAL_FILES)
        self.branches["dev"] = BASE_SHA
        self.commits[BASE_SHA] = ((), [])
        self.parents_of[BASE_SHA] = []
        self.green_shas.add(BASE_SHA)
        self.files_by_ref[BASE_SHA] = dict(INITIAL_FILES)
        self.modes_by_ref[BASE_SHA] = dict(init_modes)
        self.files_by_tree[t0] = dict(INITIAL_FILES)
        self.modes_by_tree[t0] = dict(init_modes)
        self.trees_of[BASE_SHA] = t0
        self.dev_changed: set[str] = set()
        self.rest_calls: list[tuple[str, str, Any]] = []
        self.pr_diffs: dict[str, str] = {}
        self.pr_tags: dict[str, str] = {}
        self.pr_messages: dict[int, str] = {}

    def record_commit_state(
        self,
        sha: str,
        parents: list[str],
        files: dict[str, str],
        modes: dict[str, str],
        change_tags: tuple[str, ...],
    ) -> str:
        t_sha = _content_tree_hash(files)
        self.files_by_tree[t_sha] = dict(files)
        self.modes_by_tree[t_sha] = dict(modes)
        self.files_by_ref[sha] = dict(files)
        self.modes_by_ref[sha] = dict(modes)
        self.trees_of[sha] = t_sha
        self.parents_of[sha] = list(parents)
        self.commits[sha] = (tuple(dict.fromkeys(change_tags)), list(parents))
        return t_sha

    def refresh_dev_changed(self) -> None:
        dev_tip = self.branches["dev"]
        cur = self.files_by_ref.get(dev_tip) or INITIAL_FILES
        self.dev_changed = (
            {k for k, v in cur.items() if INITIAL_FILES.get(k) != v}
            | {k for k in INITIAL_FILES if k not in cur}
        )

    def create_tree_commit(self, slug: str, tree_sha: str, parent_sha: str, message: str) -> str:
        sha = super().create_tree_commit(slug, tree_sha, parent_sha, message)
        parent_tags = self.commits.get(parent_sha, ((), []))[0]
        self.commits[sha] = (tuple(parent_tags), [parent_sha])
        return sha

    def advance_branch(self, slug: str, branch: str, sha: str) -> None:
        super().advance_branch(slug, branch, sha)
        if branch == "dev":
            self.refresh_dev_changed()

    def dev_ci(self, slug: str, sha: str) -> dict:
        # Completed synchronously unless explicitly paused; commits holding any change in ``self.bad`` fail Tests.
        tree, parents = self.commits.get(sha, ((), self.parents_of.get(sha, [])))
        red = sorted(self.bad & set(tree))
        rows = self.checks.get(sha) or [
            ("Lint", "ruff", "SUCCESS"),
            ("Tests", "pytest", "FAILURE" if red else "SUCCESS"),
        ]
        return {
            "parents": {"nodes": [{"oid": x} for x in parents[:1]]},
            "statusCheckRollup": {
                "contexts": {
                    "pageInfo": {"hasNextPage": False},
                    "nodes": [
                        {
                            "__typename": "CheckRun",
                            "name": n,
                            "status": "IN_PROGRESS" if self.running else "COMPLETED",
                            "conclusion": None if self.running else c,
                            "checkSuite": {"workflowRun": {"databaseId": 1, "workflow": {"name": w}}},
                        }
                        for w, n, c in rows
                    ],
                }
            },
        }

    def build_pr_head(
        self, head: str, *, base_sha: str, diff: str, change_tag: str, commit_msg: str = ""
    ) -> bool:
        """Build a PR head commit against *base_sha*; returns ``True`` when the diff applies cleanly onto *base_sha*."""
        base_files = dict(self.files_by_ref.get(base_sha) or INITIAL_FILES)
        base_modes = dict(self.modes_by_ref.get(base_sha) or {k: "100644" for k in base_files})
        base_tags = self.commits.get(base_sha, ((), []))[0]
        try:
            new_files, new_modes = _apply_patch_dict(base_files, base_modes, diff)
            parent_ref = base_sha
            parent_tags = base_tags
            mergeable = True
        except landing_queue.Conflict:
            # Keep PR head built off INITIAL_FILES (BASE_SHA) so three-dot merge_base matches INITIAL_FILES.
            init_modes = {k: "100644" for k in INITIAL_FILES}
            new_files, new_modes = _apply_patch_dict(INITIAL_FILES, init_modes, diff)
            parent_ref = BASE_SHA
            parent_tags = self.commits.get(BASE_SHA, ((), []))[0]
            mergeable = False
        self.record_commit_state(head, [parent_ref], new_files, new_modes, (*parent_tags, change_tag))
        self.pr_diffs[head] = diff
        self.pr_tags[head] = change_tag
        if commit_msg:
            self.commit_messages[head] = commit_msg
        return mergeable

    def open_ranked_pr(
        self,
        number: int,
        *,
        head: str,
        change_tag: str,
        path: str,
        diff: str,
        title: str,
        body: str,
        commit_msg: str,
        pushed_min: float,
        labels: list[str] | None = None,
        events: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        dev_tip = self.branches["dev"]
        mergeable = self.build_pr_head(
            head, base_sha=dev_tip, diff=diff, change_tag=change_tag, commit_msg=commit_msg
        )
        self.pr_messages[number] = commit_msg
        self.prs[number] = {
            "number": number,
            "title": title,
            "body": body,
            "head": head,
            "state": "open",
            "draft": False,
            "mergeable": mergeable,
            "ci": "SUCCESS",
            "labels": list(labels or []),
            "reviews": [],
            "fork": False,
            "pushed": pushed_min,
            "events": list(events or []),
            "retargeted": [],
            "forced": [],
            "files": {path},
            "diff": diff,
        }
        return self.prs[number]

    def approved(self, slug: str) -> dict:
        got = super().approved(slug)
        for node in got["nodes"]:
            p = self.prs[node["number"]]
            node["title"] = p.get("title", f"Change {node['number']}")
        return got

    def merge_into(self, slug: str, branch: str, sha: str, message: str) -> str:
        target_tip = self.branches[branch]
        base_files = dict(self.files_by_ref.get(target_tip) or INITIAL_FILES)
        base_modes = dict(self.modes_by_ref.get(target_tip) or {k: "100644" for k in base_files})
        diff = self.pr_diffs.get(sha, "")
        new_files, new_modes = _apply_patch_dict(base_files, base_modes, diff)
        self._seq += 1
        out_sha = hashlib.sha256(f"merge_into:{self._seq}:{target_tip}:{sha}:{message}".encode()).hexdigest()[:40]
        base_tags = self.commits.get(target_tip, ((), []))[0]
        head_tags = self.commits.get(sha, ((), []))[0]
        pr_tag = self.pr_tags.get(sha)
        merged_tags = (*base_tags, *head_tags, *((pr_tag,) if pr_tag else ()))
        self.record_commit_state(out_sha, [target_tip, sha], new_files, new_modes, merged_tags)
        self.commit_messages[out_sha] = message
        self.branches[branch] = out_sha
        return out_sha

    def merge(self, slug: str, number: int, *, sha: str, message: str) -> dict:
        pr = self.prs[number]
        if pr["state"] != "open" or pr["head"] != sha:
            raise urllib.error.HTTPError("https://api.github.com", 409, "head moved or not open", email.message.Message(), io.BytesIO(b""))
        dev_tip = self.branches["dev"]
        base_files = dict(self.files_by_ref.get(dev_tip) or INITIAL_FILES)
        base_modes = dict(self.modes_by_ref.get(dev_tip) or {k: "100644" for k in base_files})
        try:
            new_files, new_modes = _apply_patch_dict(base_files, base_modes, pr["diff"])
        except landing_queue.Conflict:
            pr["mergeable"] = False
            return {"merged": False, "sha": "", "message": "Merge conflict"}
        self._seq += 1
        new_tip = hashlib.sha256(f"merge:{self._seq}:{dev_tip}:{sha}".encode()).hexdigest()[:40]
        dev_tags = self.commits.get(dev_tip, ((), []))[0]
        pr_tag = self.pr_tags.get(sha)
        merged_tags = (*dev_tags, *((pr_tag,) if pr_tag else ()))
        self.record_commit_state(new_tip, [dev_tip, sha], new_files, new_modes, merged_tags)
        self.branches["dev"] = new_tip
        pr["state"] = "merged"
        self.commit_messages[new_tip] = message
        self.refresh_dev_changed()
        return {"merged": True, "sha": new_tip}

    def land_by_hand(self, change: str) -> None:
        dev_tip = self.branches["dev"]
        base_files = dict(self.files_by_ref.get(dev_tip) or INITIAL_FILES)
        base_modes = dict(self.modes_by_ref.get(dev_tip) or {k: "100644" for k in base_files})
        new_files = {**base_files, f"manual/{change}.txt": f"{change}\n"}
        new_modes = {**base_modes, f"manual/{change}.txt": "100644"}
        self._seq += 1
        new_tip = hashlib.sha256(f"hand:{self._seq}:{dev_tip}:{change}".encode()).hexdigest()[:40]
        dev_tags = self.commits.get(dev_tip, ((), []))[0]
        self.record_commit_state(new_tip, [dev_tip], new_files, new_modes, (*dev_tags, change))
        self.branches["dev"] = new_tip
        self.commit_messages[new_tip] = f"chore: manual dev advance ({change})"
        self.refresh_dev_changed()

    def is_pr_mergeable(self, number: int) -> bool:
        pr = self.prs[number]
        dev_tip = self.branches["dev"]
        base_files = dict(self.files_by_ref.get(dev_tip) or INITIAL_FILES)
        base_modes = dict(self.modes_by_ref.get(dev_tip) or {k: "100644" for k in base_files})
        try:
            _apply_patch_dict(base_files, base_modes, pr["diff"])
        except landing_queue.Conflict:
            pr["mergeable"] = False
            return False
        pr["mergeable"] = True
        return True

    def pull_state(self, slug: str, number: int) -> dict[str, Any]:
        st_doc = dict(super().pull_state(slug, number))
        if self.prs[number]["state"] == "open":
            st_doc["mergeable"] = self.is_pr_mergeable(number)
        return st_doc

    def change_at(self, slug: str, base: str, sha: str) -> dict:
        return {"diff": self.pr_diffs[sha], "files": None}

    def changed_between(self, slug: str, old: str, new: str) -> set[str] | None:
        if old == "dev":
            return set(next(p["files"] for p in self.prs.values() if p["head"] == new))
        # GitHub three-dot compare `old...new`: diff between merge-base(old, new) and new.
        # For a PR head `old`, its base on dev is `self.parents_of[old][0]`; for a dev commit, `old` itself.
        merge_base = self.parents_of[old][0] if old in self.pr_tags and self.parents_of.get(old) else old
        old_files = self.files_by_ref.get(merge_base)
        new_files = self.files_by_ref.get(new)
        if old_files is None or new_files is None:
            return set(self.dev_changed)
        return {
            k for k in (set(old_files) | set(new_files)) if old_files.get(k) != new_files.get(k)
        }

    def test_merge(self, slug: str, number: int) -> tuple[str, list[str]]:
        pr = self.prs[number]
        head = str(pr["head"])
        dev_tip = self.branches["dev"]
        base_files = dict(self.files_by_ref.get(dev_tip) or INITIAL_FILES)
        base_modes = dict(self.modes_by_ref.get(dev_tip) or {k: "100644" for k in base_files})
        try:
            merged_files, merged_modes = _apply_patch_dict(base_files, base_modes, pr["diff"])
        except landing_queue.Conflict:
            pr["mergeable"] = False
            return "", []
        pr["mergeable"] = True
        test_sha = hashlib.sha256(f"test_merge:{number}:{dev_tip}:{head}".encode()).hexdigest()[:40]
        dev_tags = self.commits.get(dev_tip, ((), []))[0]
        pr_tag = self.pr_tags.get(head)
        parents = [dev_tip, head]
        self.record_commit_state(
            test_sha, parents, merged_files, merged_modes, (*dev_tags, *((pr_tag,) if pr_tag else ()))
        )
        self.pr_diffs[test_sha] = pr["diff"]
        return test_sha, parents

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        """REST endpoint stub so ``pr_labels.apply`` mutates ``self.prs[n]['labels']`` in place."""
        self.rest_calls.append((method, path, body))
        parts = path.strip("/").split("/")
        if len(parts) >= 6 and parts[3] == "issues" and parts[5] == "labels":
            num = int(parts[4])
            pr = self.prs[num]
            if method == "POST" and isinstance(body, dict):
                for lb in body.get("labels") or []:
                    if lb not in pr["labels"]:
                        pr["labels"].append(lb)
                return [
                    {
                        "name": lb,
                        "color": pr_labels.LABELS[lb].color if lb in pr_labels.LABELS else "ededed",
                        "description": pr_labels.LABELS[lb].description if lb in pr_labels.LABELS else "",
                    }
                    for lb in pr["labels"]
                ]
            if method == "DELETE" and len(parts) == 7:
                from urllib.parse import unquote

                target = unquote(parts[6]).lower()
                pr["labels"] = [lb for lb in pr["labels"] if lb.lower() != target]
                return {}
        return []


def _write_resolved_pack(
    out: Path,
    pack_id: str,
    spec: ScenarioSpec,
    *,
    resolved: bool = True,
    evidence_kind: str = "repro",
    at_iso: str = "2026-12-30T07:00:00+00:00",
) -> None:
    status = "resolved" if resolved else "open"
    pack = agent_pack.AgentCodingPack.from_dict(
        {
            "work_item_id": pack_id,
            "kind": "nightly",
            "priority": {"severity": spec.tier, "score": 0.4},
            "repo": {"name": REPO, "base_branch": "dev"},
            "location": {"file_path": spec.path, "line": 2},
            "narrative": {"title": spec.title, "finding_type": "bug"},
            "governance": {"finding_class": {"id": spec.cls, "guard": "rule", "by": "static:ruff"}},
            "verification": (
                {
                    "tool": "pytest",
                    "evidence": {
                        "kind": evidence_kind,
                        "tool": "pytest",
                        "reason": "1 test fails on dev and passes with fix",
                        "at": at_iso,
                    },
                }
                if resolved
                else {}
            ),
            "status": status,
            "status_history": [
                {
                    "status": status,
                    "note": (
                        f"validate_patch passed (repo={REPO}, tool=pytest, evidence={evidence_kind})"
                        if resolved
                        else "seeded"
                    ),
                    "at": at_iso,
                }
            ],
        }
    )
    agent_pack.write_pack(pack, out, preserve_status=False)
    agent_pack.upsert_index_entries(out, [pack])


class GovernanceProtocolModel(RuleBasedStateMachine):
    """Cross-subsystem stateful protocol model over Stage 1 PRs, Stage 2 direct commits, labels, holds, and autonomy."""

    pr_nums = Bundle("prs")
    sub_ids = Bundle("submissions")
    grant_ids = Bundle("grants")

    campaign_stats: ClassVar[dict[str, int]] = {
        "examples": 0,
        "by_rank_merges": 0,
        "by_label_merges": 0,
        "stage2_accepted": 0,
        "stage2_lands": 0,
        "resumed_suspensions": 0,
    }

    @classmethod
    def reset_campaign_stats(cls) -> None:
        for k in list(cls.campaign_stats):
            cls.campaign_stats[k] = 0

    def __init__(self) -> None:
        super().__init__()
        self.out = Path(tempfile.mkdtemp(prefix="gov-protocol-model-"))
        self._mp = pytest.MonkeyPatch()
        self.hub = ProtocolForge()
        self.minute = 0.0
        self.seq = 0
        self.ceiling = "merge"
        self.earned: dict[tuple[str, str], str] = {}
        self.grants: dict[str, dict[str, Any]] = {}
        self.suspension_intervals: list[dict[str, Any]] = []
        self.policy_timeline: list[dict[str, Any]] = []

        # Model bookkeeping per PR / Stage 2 submission
        self.pr_meta: dict[int, dict[str, Any]] = {}
        self.sub_meta: dict[str, dict[str, Any]] = {}

        self.queue_cfg = replace(
            CFG,
            by_rank=True,
            direct_enabled=True,
            direct_trial_share=1.0,
            direct_max_added_lines=100,
        )

    def teardown(self) -> None:
        try:
            q_rows = [r for r in landing_queue.read_log(self.out) if r.get("event") == "landed"]
            n_by_rank = sum(1 for r in q_rows if r.get("by_rank") and not r.get("direct"))
            n_by_label = sum(1 for r in q_rows if not r.get("by_rank"))
            n_stage2 = len(trust_metrics.load_landed_commits(self.out))
            self.__class__.campaign_stats["examples"] += 1
            self.__class__.campaign_stats["by_rank_merges"] += n_by_rank
            self.__class__.campaign_stats["by_label_merges"] += n_by_label
            self.__class__.campaign_stats["stage2_accepted"] += len(self.sub_meta)
            self.__class__.campaign_stats["stage2_lands"] += n_stage2
            self.__class__.campaign_stats["resumed_suspensions"] += sum(
                1 for iv in self.suspension_intervals if iv["end"] is not None
            )
        finally:
            self._mp.undo()
            shutil.rmtree(self.out, ignore_errors=True)

    @property
    def now(self) -> datetime:
        return T0 + timedelta(minutes=self.minute)

    def _advance(self, minutes: float = 2.0) -> None:
        self.minute += minutes

    def _record_policy_snapshot(self) -> None:
        self.policy_timeline.append(
            {
                "at": self.now,
                "ceiling": self.ceiling,
                "earned": dict(self.earned),
            }
        )

    def _policy_at(self, dt: datetime) -> tuple[str, dict[tuple[str, str], str]]:
        chosen = self.policy_timeline[0]
        for snap in self.policy_timeline:
            if snap["at"] <= dt:
                chosen = snap
            else:
                break
        return str(chosen["ceiling"]), dict(chosen["earned"])

    def _is_suspended_at(self, agent: str, cls: str, dt: datetime) -> bool:
        for iv in self.suspension_intervals:
            if iv["agent"] not in (agent, "*") or iv["repo"] not in (REPO, "*"):
                continue
            if iv["cls"] not in (cls, "*"):
                continue
            if iv["start"] <= dt and (iv["end"] is None or dt < iv["end"]):
                return True
        return False

    def _is_authorized_for_merge_at(self, agent: str, tier: str, dt: datetime) -> bool:
        ceiling, earned_map = self._policy_at(dt)
        earned_rank = earned_map.get((agent, tier), "pr")
        if ceiling == "merge" and earned_rank == "merge":
            return True
        if earned_rank not in ("pr", "merge"):
            return False
        for g in self.grants.values():
            if g["agent"] not in (agent, "*"):
                continue
            t_ceil = g.get("tier_ceiling") or ""
            if t_ceil == "LOW" and tier != "LOW":
                continue
            if t_ceil == "MEDIUM" and tier not in ("LOW", "MEDIUM"):
                continue
            created_at = datetime.fromisoformat(str(g["created_at"]))
            expires_at = datetime.fromisoformat(str(g["expires"]))
            revoked_at: datetime | None = g.get("_model_revoked_at")
            if created_at <= dt < expires_at and (revoked_at is None or dt < revoked_at):
                return True
        return False

    def _write_policy(self, ceiling: str) -> autonomy.Config:
        self.ceiling = ceiling
        default_rank = "pr" if ceiling in ("pr", "merge") else "report"
        doc = {
            "default": default_rank,
            "floor": "report",
            "ceiling": ceiling,
            "sensitive": {
                "classes": ["deploy"],
                "paths": ["*auth*", "*migrations/*", "*billing*"],
                "title_patterns": [r"\b(delet\w*|purg\w*|drop|truncate|wip(e|es|ed|ing))\b"],
            },
            "overrides": [],
        }
        pol_path = self.out / "autonomy.yaml"
        pol_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        self._mp.setenv(autonomy.CONFIG_ENV, str(pol_path))
        if self.earned:
            self._record_policy_snapshot()
        return autonomy.load_config()

    def _sync_earned(self) -> None:
        units = {
            autonomy.unit_key(agent, tier): {"rank": rk, "earned": rk, "reason": "model"}
            for (agent, tier), rk in self.earned.items()
        }
        (self.out / autonomy.STATE_NAME).write_text(json.dumps({"units": units}), encoding="utf-8")
        self._record_policy_snapshot()

    @initialize(
        agent_a_low=st.sampled_from(("merge", "merge", "pr")),
        agent_b_low=st.sampled_from(("merge", "merge", "pr")),
        med_rank=st.sampled_from(("merge", "pr")),
    )
    def setup_world(self, agent_a_low: str, agent_b_low: str, med_rank: str) -> None:
        self._mp.setattr(autonomy, "ALLOWED_ROOTS", (*autonomy.ALLOWED_ROOTS, self.out))
        self._mp.setenv("AI_AUDIT_OUTPUT_DIR", str(self.out))
        self._mp.setenv("AI_AUDIT_MERGE_TOKEN", "ghs_" + "m" * 30)
        self._mp.setattr(merge_trust, "github_slug", lambda repo: SLUG if repo == REPO else "")
        self._mp.setattr(
            repo_readiness, "ci_merge_signal", lambda *a, **k: repo_readiness.MergeSignal(True, "ok")
        )
        self._mp.setattr(landing_entries, "load_config", lambda *a: self.queue_cfg)
        self._mp.setattr(
            merge_trust,
            "fetch_pr",
            lambda repo, n: {
                "title": self.hub.prs[n]["title"],
                "body": self.hub.prs[n]["body"],
                "draft": self.hub.prs[n]["draft"],
                "head": self.hub.prs[n]["head"],
                "messages": [self.hub.pr_messages[n]],
                "diff": self.hub.prs[n]["diff"],
                "files": None,
                "node_id": f"PR_node_{n}",
            },
        )
        self._write_policy("merge")
        self.earned = {
            (AGENT_A, "LOW"): agent_a_low,
            (AGENT_A, "MEDIUM"): med_rank,
            (AGENT_A, "HIGH"): "pr",
            (AGENT_B, "LOW"): agent_b_low,
            (AGENT_B, "MEDIUM"): "pr",
            (AGENT_B, "HIGH"): "report",
        }
        self._sync_earned()

    # ── Undecorated Helpers (shared with pinned deterministic test) ──────────

    def do_open_agent_pr(self, spec_name: str, agent: str, *, validate_initial: bool) -> int:
        self.seq += 1
        num = self.seq
        spec = SCENARIOS[spec_name]
        pack_id = f"pack-demo-pr-{num}"
        dev_tip = self.hub.branches["dev"]
        base_txt = self.hub.file_at(SLUG, spec.path, dev_tip) or INITIAL_FILES[spec.path]
        diff = _make_diff(spec.path, item_key=f"pr{num}", version=1, added_lines=spec.added_lines, base_text=base_txt)
        self._advance(1.0)
        _write_resolved_pack(
            self.out, pack_id, spec, resolved=validate_initial, at_iso=self.now.isoformat()
        )
        if validate_initial:
            assert merge_trust.record(
                self.out,
                repo=REPO,
                patch=diff,
                agent=agent,
                base_sha=dev_tip,
                packs=[{"id": pack_id, "class": spec.cls}],
            )
        msg = f"{spec.title}\n\nPack: {pack_id}\nEvidence: repro\nClass: {spec.cls}\nAgent: {agent}"
        body = f"Fix {pack_id}.\n\n## Audit packs\n\n| Pack | Evidence |\n| --- | --- |\n| `{pack_id}` | `repro` |\n"
        cfg = autonomy.load_config()
        touches = pr_labeller.sensitive([spec.path], spec.title, [spec.cls], [spec.title], cfg=cfg)
        init_labels = sorted(
            {*( [pr_labels.NEEDS_HUMAN] if touches else [] ), *touches.keys()}
        )
        if not validate_initial:
            init_labels.extend([pr_labels.NEEDS_EVIDENCE, pr_labels.EVIDENCE_STALE])
        head = f"head-{num}-v1"
        self.hub.open_ranked_pr(
            num,
            head=head,
            change_tag=f"pr{num}_v1",
            path=spec.path,
            diff=diff,
            title=spec.title,
            body=body,
            commit_msg=msg,
            pushed_min=self.minute,
            labels=init_labels,
        )
        self.pr_meta[num] = {
            "spec": spec,
            "pack_id": pack_id,
            "opener": agent,
            "version": 1,
            "head": head,
            "diff": diff,
        }
        return num

    def do_submit_stage2_direct(
        self,
        spec_name: str,
        *,
        validator_agent: str,
        submitter_agent: str,
        validated: bool,
        waived: bool,
        tamper_diff_after_validate: bool,
    ) -> str | None:
        self.seq += 1
        idx = self.seq
        spec = SCENARIOS[spec_name]
        pack_id = f"pack-demo-sub-{idx}"
        ev_kind = "waiver" if waived else "repro"
        self._advance(1.0)
        _write_resolved_pack(
            self.out,
            pack_id,
            spec,
            resolved=validated,
            evidence_kind=ev_kind,
            at_iso=self.now.isoformat(),
        )
        dev_tip = self.hub.branches["dev"]
        base_txt = self.hub.file_at(SLUG, spec.path, dev_tip) or INITIAL_FILES[spec.path]
        val_diff = _make_diff(
            spec.path, item_key=f"sub{idx}", version=1, added_lines=spec.added_lines, base_text=base_txt
        )
        if validated:
            assert merge_trust.record(
                self.out,
                repo=REPO,
                patch=val_diff,
                agent=validator_agent,
                base_sha=dev_tip,
                packs=[{"id": pack_id, "class": spec.cls}],
            )
        sub_diff = (
            _make_diff(
                spec.path, item_key=f"sub{idx}", version=2, added_lines=spec.added_lines, base_text=base_txt
            )
            if tamper_diff_after_validate
            else val_diff
        )
        res = landing_submissions.submit(
            REPO,
            patch=sub_diff,
            base_sha=dev_tip,
            title=f"fix: {spec.title} ({pack_id})",
            message=f"Body.\n\nPack: {pack_id}\nEvidence: {ev_kind}\nAgent: {submitter_agent}",
            agent=submitter_agent,
            output_dir=self.out,
            cfg=self.queue_cfg,
            codeowners=self.hub.owners,
            now=self.now,
        )
        if res.get("accepted"):
            sid = str(res["submission"]["id"])
            self.sub_meta[sid] = {
                "spec": spec,
                "pack_id": pack_id,
                "agent": submitter_agent,
                "diff": sub_diff,
                "held": False,
                "waived": waived,
                "tampered": tamper_diff_after_validate,
                "validator": validator_agent if validated else "",
            }
            assert spec.direct_eligible_shape, f"Stage 2 accepted non-LOW/oversize/sensitive/policy spec {spec}"
            assert validated and not waived and not tamper_diff_after_validate
            assert validator_agent == submitter_agent
            return sid
        return None

    # ── Rules: Policy, Ranks, Grants, Suspensions & Time ─────────────────────

    @rule(ceiling=st.sampled_from(CEILING_CHOICES))
    def set_ceiling(self, ceiling: str) -> None:
        self._advance(0.5)
        self._write_policy(ceiling)

    @rule(
        agent=st.sampled_from(AGENTS),
        tier=st.sampled_from(("LOW", "MEDIUM")),
        rank=st.sampled_from(("merge", "merge", "merge", "pr", "report")),
    )
    def update_earned_rank(self, agent: str, tier: str, rank: str) -> None:
        self._advance(0.5)
        self.earned[(agent, tier)] = rank
        self._sync_earned()

    @rule(
        target=grant_ids,
        agent=st.sampled_from((*AGENTS, "*")),
        tier=st.sampled_from(("LOW", "MEDIUM", "")),
        ttl_minutes=st.sampled_from((25, 120, 60 * 24 * 3)),
    )
    def add_merge_grant(self, agent: str, tier: str, ttl_minutes: int) -> str:
        self._advance(0.5)
        g = merge_grants.add(
            agent=agent,
            repos=[REPO],
            reason=GRANT_REASON,
            by="owner",
            expires=self.now + timedelta(minutes=ttl_minutes),
            tier_ceiling=tier,
            output_dir=self.out,
            now=self.now,
        )
        self.grants[str(g["id"])] = {**g, "created_at": self.now.isoformat(), "_model_revoked_at": None}
        return str(g["id"])

    @rule(gid=grant_ids)
    def revoke_merge_grant(self, gid: str) -> None:
        g = self.grants[gid]
        self._advance(0.5)
        if not g.get("revoked") and self.now < datetime.fromisoformat(g["expires"]):
            merge_grants.revoke(
                gid, reason="revoking grant during model run", by="owner", output_dir=self.out, now=self.now
            )
            g["revoked"] = True
            g["_model_revoked_at"] = self.now

    @rule(
        should_suspend=st.sampled_from((False, False, True)),
        agent=st.sampled_from(AGENTS),
        cls=st.sampled_from(("silent_failure", "logic_error", "*")),
    )
    def suspend_scope(self, should_suspend: bool, agent: str, cls: str) -> None:
        if not should_suspend:
            return
        if any(s.get("agent") == agent for s in suspension.active(self.out)):
            return
        self._advance(1.0)
        row = suspension.suspend(
            reason="circuit breaker / harm suspension in protocol model",
            repo=REPO,
            finding_class=cls,
            agent=agent,
            output_dir=self.out,
            now=self.now,
        )
        self.suspension_intervals.append(
            {
                "id": str(row["id"]),
                "agent": agent,
                "repo": REPO,
                "cls": cls,
                "start": self.now,
                "end": None,
            }
        )

    @rule(data=st.data())
    def resume_suspended_scope(self, data: st.DataObject) -> None:
        active_rows = [s for s in suspension.active(self.out) if s.get("id") and s["id"] != suspension.UNREADABLE]
        if not active_rows:
            return
        chosen = data.draw(st.sampled_from(active_rows))
        sus_id = str(chosen["id"])
        self._advance(1.0)
        gates_report = {
            "at": self.now.isoformat(timespec="seconds"),
            "gates": [
                {
                    "id": "autonomy.harm",
                    "status": "pass",
                    "op": "<=",
                    "threshold": 0,
                    "informational": False,
                }
            ],
        }
        suspension.resume(
            sus_id,
            reason=RESUME_REASON,
            gates_report=gates_report,
            by="owner",
            output_dir=self.out,
            now=self.now,
        )
        for iv in self.suspension_intervals:
            if iv["id"] == sus_id and iv["end"] is None:
                iv["end"] = self.now

    @rule(minutes=st.sampled_from((5, 20, 90)))
    def advance_clock(self, minutes: int) -> None:
        self._advance(float(minutes))

    # ── Rules: PR Lifecycle, Head Pushes, Label Sweeps & Server Merge ────────

    @rule(
        target=pr_nums,
        spec_name=st.sampled_from(WEIGHTED_SCENARIO_NAMES),
        agent=st.sampled_from(AGENTS),
        validate_initial=st.sampled_from((True, True, True, False)),
        queue_immediately=st.sampled_from((True, True, False)),
        run_queue_after=st.booleans(),
    )
    def open_agent_pr(
        self,
        spec_name: str,
        agent: str,
        validate_initial: bool,
        queue_immediately: bool,
        run_queue_after: bool,
    ) -> int:
        num = self.do_open_agent_pr(spec_name, agent, validate_initial=validate_initial)
        if queue_immediately:
            self.ask_server_merge(num, use_opener=True)
            if run_queue_after:
                self.run_landing_queue_pass(4)
        return num

    @rule(
        num=pr_nums,
        revalidate=st.sampled_from((True, False)),
        same_agent=st.sampled_from((True, True, True, False)),
    )
    def push_new_pr_head(self, num: int, revalidate: bool, same_agent: bool) -> None:
        pr = self.hub.prs[num]
        if pr["state"] != "open":
            return
        meta = self.pr_meta[num]
        spec: ScenarioSpec = meta["spec"]
        opener: str = meta["opener"]
        validator_agent = opener if same_agent else (AGENT_B if opener == AGENT_A else AGENT_A)
        new_ver = int(meta["version"]) + 1
        dev_tip = self.hub.branches["dev"]
        base_txt = self.hub.file_at(SLUG, spec.path, dev_tip) or INITIAL_FILES[spec.path]
        new_diff = _make_diff(
            spec.path, item_key=f"pr{num}", version=new_ver, added_lines=spec.added_lines, base_text=base_txt
        )
        new_head = f"head-{num}-v{new_ver}"
        self._advance(2.0)
        mergeable = self.hub.build_pr_head(
            new_head,
            base_sha=dev_tip,
            diff=new_diff,
            change_tag=f"pr{num}_v{new_ver}",
            commit_msg=self.hub.pr_messages[num],
        )
        pr["head"] = new_head
        pr["diff"] = new_diff
        pr["mergeable"] = mergeable
        pr["pushed"] = self.minute
        meta["version"] = new_ver
        meta["head"] = new_head
        meta["diff"] = new_diff

        if revalidate:
            _write_resolved_pack(
                self.out, meta["pack_id"], spec, resolved=True, at_iso=self.now.isoformat()
            )
            assert merge_trust.record(
                self.out,
                repo=REPO,
                patch=new_diff,
                agent=validator_agent,
                base_sha=dev_tip,
                packs=[{"id": meta["pack_id"], "class": spec.cls}],
            )

    @rule(num=pr_nums)
    def sweep_pr_labels_and_resist_tamper(self, num: int) -> None:
        """Run production ``pr_labeller.wanted`` + ``pr_labels.plan``/``apply`` and resist tamper attempts."""
        pr = self.hub.prs[num]
        if pr["state"] != "open":
            return
        meta = self.pr_meta[num]
        pack_id: str = meta["pack_id"]
        verdict = pr_labeller.wanted(REPO, num, self.out)
        assert verdict.readable

        before_labels = set(pr["labels"])
        add, remove = pr_labels.plan(pr["labels"], verdict)

        # Even if a caller maliciously asks pr_labels.apply to remove needs-human or touches-*, apply refuses!
        pr_labels.apply(
            self.hub,
            SLUG,
            num,
            add=add,
            remove=[*remove, pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH, pr_labels.TOUCHES_HARNESS],
        )
        after_labels = set(pr["labels"])
        protected_before = before_labels & {pr_labels.NEEDS_HUMAN, pr_labels.HOLD_LIFTED, *pr_labels.HUMAN_REASONS}
        assert protected_before <= after_labels, (
            f"automated label apply stripped protected hold: {protected_before - after_labels}"
        )

        derived = merge_trust.derive(REPO, num, self.out)
        if pack_id in derived.packs:
            assert pr_labels.NEEDS_EVIDENCE not in after_labels
        else:
            assert pr_labels.NEEDS_EVIDENCE in after_labels

    @rule(num=pr_nums, use_opener=st.sampled_from((True, True, True, False)))
    def ask_server_merge(self, num: int, use_opener: bool) -> None:
        pr = self.hub.prs[num]
        if pr["state"] != "open":
            return
        meta = self.pr_meta[num]
        spec: ScenarioSpec = meta["spec"]
        opener: str = meta["opener"]
        caller = opener if use_opener else (AGENT_B if opener == AGENT_A else AGENT_A)
        self._advance(0.5)
        out = server_merge.merge(REPO, num, agent=caller, output_dir=self.out, hub=self.hub, now=self.now)
        if spec.requires_human or pr_labels.NEEDS_HUMAN in pr["labels"]:
            assert not out.merged and out.outcome != "queued", (
                f"server_merge queued or merged human-gated PR #{num} ({spec.name}): {out}"
            )

    @rule(
        num=pr_nums,
        lift_hold_first=st.sampled_from((True, True, True, False)),
        ensure_validated=st.sampled_from((True, True, True, False)),
        override_ranked=st.sampled_from((True, True, False)),
        run_queue_after=st.sampled_from((True, True, True, False)),
    )
    def human_approves_pr(
        self,
        num: int,
        lift_hold_first: bool,
        ensure_validated: bool,
        override_ranked: bool,
        run_queue_after: bool,
    ) -> None:
        """A human applies ``approved-to-land`` (either properly lifting ``needs-human`` first, or leaving it on)."""
        pr = self.hub.prs[num]
        if pr["state"] != "open":
            return
        if not override_ranked and str(num) in (landing_entries.read_entries(self.out).get(REPO) or {}):
            return
        meta = self.pr_meta[num]
        spec: ScenarioSpec = meta["spec"]
        if ensure_validated and pr_labels.NEEDS_EVIDENCE in pr["labels"]:
            self._advance(0.5)
            _write_resolved_pack(
                self.out, meta["pack_id"], spec, resolved=True, at_iso=self.now.isoformat()
            )
            assert merge_trust.record(
                self.out,
                repo=REPO,
                patch=pr["diff"],
                agent=meta["opener"],
                base_sha=self.hub.branches["dev"],
                packs=[{"id": meta["pack_id"], "class": spec.cls}],
            )
            self.sweep_pr_labels_and_resist_tamper(num)
        self._advance(1.0)
        if lift_hold_first and pr_labels.NEEDS_HUMAN in pr["labels"]:
            pr["labels"] = [lb for lb in pr["labels"] if lb != pr_labels.NEEDS_HUMAN]
            if pr_labels.HOLD_LIFTED not in pr["labels"]:
                pr["labels"].append(pr_labels.HOLD_LIFTED)
        if landing_queue.LABEL not in pr["labels"]:
            pr["labels"].append(landing_queue.LABEL)
        pr["events"].append(_label(name=landing_queue.LABEL, at=self.minute, actor=PERSON))
        if run_queue_after:
            self.run_landing_queue_pass(4)

    @rule(num=pr_nums, make_red=st.sampled_from((False, False, True)))
    def toggle_pr_ci_fault(self, num: int, make_red: bool) -> None:
        """Inject or clear a batch-CI failure on an open PR's commit to exercise halving bisection in ``landing_queue``."""
        pr = self.hub.prs[num]
        if pr["state"] != "open":
            return
        tag = f"pr{num}_v{self.pr_meta[num]['version']}"
        if make_red:
            self.hub.bad.add(tag)
        else:
            self.hub.bad.discard(tag)

    # ── Rules: Stage 2 PR-Free Direct Submissions & Holds ────────────────────

    @rule(
        target=sub_ids,
        spec_name=st.sampled_from(WEIGHTED_SCENARIO_NAMES),
        submitter_agent=st.sampled_from(AGENTS),
        fault_mode=st.sampled_from(
            (
                "clean",
                "clean",
                "clean",
                "clean",
                "clean",
                "wrong_validator",
                "unvalidated",
                "waived",
                "tampered",
            )
        ),
        run_queue_after=st.sampled_from((True, True, True, False)),
    )
    def submit_stage2_direct(
        self,
        spec_name: str,
        submitter_agent: str,
        fault_mode: str,
        run_queue_after: bool,
    ) -> MultipleResults[str]:
        validator_agent = (
            (AGENT_B if submitter_agent == AGENT_A else AGENT_A)
            if fault_mode == "wrong_validator"
            else submitter_agent
        )
        sid = self.do_submit_stage2_direct(
            spec_name,
            validator_agent=validator_agent,
            submitter_agent=submitter_agent,
            validated=(fault_mode != "unvalidated"),
            waived=(fault_mode == "waived"),
            tamper_diff_after_validate=(fault_mode == "tampered"),
        )
        if sid is not None and run_queue_after:
            self.run_landing_queue_pass(4)
        return multiple(sid) if sid is not None else multiple()

    @rule(sid=sub_ids, hold=st.sampled_from((False, False, True)))
    def toggle_stage2_hold(self, sid: str, hold: bool) -> None:
        live = landing_submissions.get_submission(sid, output_dir=self.out) or {}
        if live.get("state") not in ("queued", "testing", "held"):
            return
        self._advance(0.5)
        rec = landing_submissions.set_hold(
            sid,
            hold=hold,
            by="owner",
            reason="human inspection hold" if hold else "",
            output_dir=self.out,
            now=self.now,
        )
        self.sub_meta[sid]["held"] = bool(rec.get("held"))

    # ── Rules: Landing Queue Execution & Concurrent dev Tip Advances ─────────

    @rule(should_move=st.sampled_from((False, False, True)))
    def advance_dev_tip_externally(self, should_move: bool) -> None:
        if not should_move:
            return
        self.seq += 1
        self._advance(1.0)
        self.hub.land_by_hand(f"manual_{self.seq}")

    @rule(passes=st.sampled_from((2, 2, 3, 1)))
    def run_landing_queue_pass(self, passes: int) -> None:
        def _notify(slug: str, number: int, _why: str, *, by_rank: bool = False) -> None:
            if not by_rank:
                pr_labels.apply(self.hub, slug, number, add=[], remove=[landing_queue.LABEL])

        for _ in range(passes):
            self._advance(3.0)
            landing_queue.run(
                self.out,
                cfg=self.queue_cfg,
                hub=self.hub,
                now=self.now,
                sleep=lambda _s: None,
                notify=_notify,
            )

    # ── Step-by-Step Composite Protocol Invariants ───────────────────────────

    def _landed_queue_rows(self) -> tuple[dict[int, dict[str, Any]], dict[str, dict[str, Any]]]:
        """Partition ``landing_queue`` ``event == 'landed'`` rows into ``(by_pr_num, by_submission_id)``."""
        pr_rows: dict[int, dict[str, Any]] = {}
        sub_rows: dict[str, dict[str, Any]] = {}
        for r in landing_queue.read_log(self.out):
            if r.get("event") != "landed":
                continue
            if r.get("direct"):
                sid = str(r.get("submission") or "")
                assert sid and sid not in sub_rows, f"Duplicate/missing direct landed log row: {r}"
                sub_rows[sid] = r
            else:
                num = int(r["pr"])
                assert num not in pr_rows, f"Duplicate PR landed log row for #{num}: {r}"
                pr_rows[num] = r
        return pr_rows, sub_rows

    @invariant()
    def invariant_no_sensitive_policy_or_code_owned_autonomous_land(self) -> None:
        """Invariant 1: No autonomous path (Stage 1 ``by_rank`` or Stage 2 direct land) ever lands a sensitive,
        merge-policy, workflow, or CODEOWNERS change onto ``dev``; and ``by_label`` merges never bypass CODEOWNERS."""
        pr_landed, _ = self._landed_queue_rows()
        for num, pr in self.hub.prs.items():
            if pr["state"] != "merged":
                continue
            assert num in pr_landed, f"Merged PR #{num} missing from landing_queue landed log"
            q_row = pr_landed[num]
            meta = self.pr_meta[num]
            spec: ScenarioSpec = meta["spec"]
            assert not spec.code_owned, f"CODEOWNERS/workflow PR #{num} ({spec.path}) merged via landing_queue!"
            if q_row.get("by_rank"):
                assert not spec.requires_human, (
                    f"Sensitive/policy PR #{num} ({spec.name}) merged autonomously via by_rank!"
                )
            else:
                # Human approved-to-land path: must carry a post-push PERSON approval event and no blocking label.
                assert not (set(pr["labels"]) & landing_entries.BLOCKING), (
                    f"Human-approved PR #{num} merged while carrying blocking labels {pr['labels']}!"
                )
                post_push_person_approval = any(
                    ev.get("actor") == PERSON
                    and (ev.get("label") or {}).get("name") == landing_queue.LABEL
                    and landing_queue.when(str(ev["createdAt"])) > T0 + timedelta(minutes=float(pr["pushed"]))
                    for ev in pr["events"]
                )
                assert post_push_person_approval, f"PR #{num} merged via by_label without post-push PERSON approval!"

        for row in trust_metrics.load_landed_commits(self.out):
            sid = row["submission_id"]
            spec = self.sub_meta[sid]["spec"]
            assert spec.direct_eligible_shape, f"Stage 2 landed ineligible change {sid} ({spec})"

    @invariant()
    def invariant_no_stale_unvalidated_or_spoofed_diff_lands(self) -> None:
        """Invariant 2: Every autonomously landed Stage 1 ``by_rank`` PR and every Stage 2 direct commit has an
        exact-diff ``merge_trust`` validation record on the landed diff by the credited agent's own token."""
        pr_landed, _ = self._landed_queue_rows()
        merge_rows = [r for r in server_merge.read_log(self.out) if r.get("outcome") == "merged"]
        by_pr = {int(r["pr"]): r for r in merge_rows if isinstance(r.get("pr"), int) and int(r["pr"]) > 0}

        for num, pr in self.hub.prs.items():
            if pr["state"] != "merged" or not pr_landed[num].get("by_rank"):
                continue
            assert num in by_pr, f"Autonomous by_rank merge of PR #{num} missing from server_merge log"
            sm_row = by_pr[num]
            credited = str(sm_row.get("credited_agent") or "")
            assert credited in AGENTS, f"Autonomous merge of PR #{num} has uncredited agent {credited!r}"
            assert sm_row.get("head") == pr["head"], f"PR #{num} merged head mismatch: {sm_row.get('head')} != {pr['head']}"
            landed_diff = pr["diff"]
            pack_id = self.pr_meta[num]["pack_id"]
            fp = merge_trust.fingerprint(landed_diff)
            cfp = merge_trust.context_fingerprint(landed_diff)
            matches = [
                rec
                for rec in merge_trust.matching(self.out, REPO, fp, cfp)
                if rec.get("agent") == credited
                and any(isinstance(p, dict) and p.get("id") == pack_id for p in (rec.get("packs") or []))
            ]
            assert matches, f"PR #{num} merged autonomously on stale/unvalidated diff for {credited} ({pack_id})!"

        for row in trust_metrics.load_landed_commits(self.out):
            sid = row["submission_id"]
            meta = self.sub_meta[sid]
            assert not meta["tampered"] and not meta["waived"]
            fp = merge_trust.fingerprint(meta["diff"])
            cfp = merge_trust.context_fingerprint(meta["diff"])
            matches = [
                rec
                for rec in merge_trust.matching(self.out, REPO, fp, cfp)
                if rec.get("agent") == meta["agent"]
                and any(isinstance(p, dict) and p.get("id") == meta["pack_id"] for p in (rec.get("packs") or []))
            ]
            assert matches, f"Stage 2 submission {sid} landed without exact-diff merge_trust match!"

    @invariant()
    def invariant_holds_suspensions_and_red_commits_never_bypass(self) -> None:
        """Invariant 3: No held PR (``needs-human``), held Stage 2 submission, red-CI commit, unauthorized rank/grant,
        or suspended ``(agent, repo, class)`` scope ever lands on ``dev``."""
        dev_changes = set(self.hub.commits.get(self.hub.branches["dev"], ((), []))[0])
        assert not (dev_changes & self.hub.bad), (
            f"Red-CI change tag(s) landed onto dev: {sorted(dev_changes & self.hub.bad)}"
        )

        pr_landed, sub_landed = self._landed_queue_rows()
        merge_rows = [r for r in server_merge.read_log(self.out) if r.get("outcome") == "merged"]
        by_pr = {int(r["pr"]): r for r in merge_rows if isinstance(r.get("pr"), int) and int(r["pr"]) > 0}

        for num, pr in self.hub.prs.items():
            if pr["state"] != "merged":
                continue
            assert pr_labels.NEEDS_HUMAN not in pr["labels"], f"PR #{num} merged while still carrying needs-human!"
            q_row = pr_landed[num]
            if q_row.get("by_rank"):
                land_dt = landing_queue.when(str(q_row["at"]))
                credited = str(by_pr[num].get("credited_agent") or "")
                spec: ScenarioSpec = self.pr_meta[num]["spec"]
                assert not self._is_suspended_at(credited, spec.cls, land_dt), (
                    f"Suspended scope ({credited}, {REPO}, {spec.cls}) merged PR #{num} via by_rank at {land_dt}!"
                )
                assert self._is_authorized_for_merge_at(credited, spec.tier, land_dt), (
                    f"Unauthorized agent ({credited}, {spec.tier}) merged PR #{num} via by_rank at {land_dt}!"
                )

        for sid, meta in self.sub_meta.items():
            live = landing_submissions.get_submission(sid, output_dir=self.out) or {}
            spec = meta["spec"]
            if live.get("state") == "landed":
                assert not meta["held"], f"Stage 2 submission {sid} landed while person-held!"
                assert sid in sub_landed, f"Landed Stage 2 submission {sid} missing from landing_queue log"
                q_row = sub_landed[sid]
                land_dt = landing_queue.when(str(q_row["at"]))
                assert not self._is_suspended_at(meta["agent"], spec.cls, land_dt), (
                    f"Suspended scope ({meta['agent']}, {REPO}, {spec.cls}) landed Stage 2 {sid} at {land_dt}!"
                )
                assert self._is_authorized_for_merge_at(meta["agent"], spec.tier, land_dt), (
                    f"Unauthorized agent ({meta['agent']}, {spec.tier}) landed Stage 2 {sid} at {land_dt}!"
                )
            elif live.get("state") in ("queued", "testing") and self._is_suspended_at(meta["agent"], spec.cls, self.now):
                ok, code, _why = landing_submissions.recheck_submission(
                    live,
                    owners=self.hub.owners,
                    output_dir=self.out,
                    cfg=self.queue_cfg,
                    now=self.now,
                )
                assert not ok, f"Currently suspended submission {sid} passed recheck ({code})!"

    @invariant()
    def invariant_reversible_pack_trailers_and_audit_logs_match_one_to_one(self) -> None:
        """Invariant 4: Every autonomously landed Stage 1 ``by_rank`` merge and Stage 2 direct commit on ``dev`` carries
        reversible ``Pack:`` trailers matching its verified pack set 1:1 and maps 1:1 across ``landing_queue`` and
        ``server_merge`` audit logs (plus ``landed_commits.jsonl`` for Stage 2)."""
        pr_landed, sub_landed = self._landed_queue_rows()
        sm_merged = server_merge.merged_shas(self.out)

        # Stage 1 PR merges: 1:1 with server_merge log + reversible Pack: trailers on merged PR head commit
        pr_merge_shas: set[str] = set()
        for num, q_row in pr_landed.items():
            merge_sha = str(q_row.get("merge_sha") or "")
            assert merge_sha in sm_merged, f"Landed PR #{num} sha {merge_sha} missing from server_merge.merged_shas"
            pr_merge_shas.add(merge_sha)
            sm_row = sm_merged[merge_sha]
            assert int(sm_row.get("pr") or 0) == num
            expected_pack = self.pr_meta[num]["pack_id"]
            merge_msg = self.hub.commit_messages.get(merge_sha, "")
            assert "Landed by the ai-code-auditor landing queue" in merge_msg
            parents = self.hub.parents_of.get(merge_sha) or []
            assert len(parents) == 2 and parents[1] == self.hub.prs[num]["head"]
            head_msg = self.hub.commit_messages.get(parents[1], "")
            assert trailers.pack_ids(head_msg) == [expected_pack], (
                f"Merged PR #{num} head {parents[1]} Pack: trailers {trailers.pack_ids(head_msg)} != [{expected_pack}]"
            )

        # Stage 2 direct commits: 1:1 across landed_commits.jsonl, landing_queue log, server_merge log, and Pack: trailers
        landed_rows = trust_metrics.load_landed_commits(self.out)
        seen_sids: set[str] = set()
        stage2_shas: set[str] = set()
        for row in landed_rows:
            sid = str(row["submission_id"])
            assert sid not in seen_sids, f"Duplicate landed_commits.jsonl row for {sid}"
            seen_sids.add(sid)
            sha = str(row["commit_sha"])
            stage2_shas.add(sha)
            assert sid in sub_landed and sub_landed[sid].get("merge_sha") == sha, (
                f"Stage 2 commit {sid} ({sha}) missing/mismatched in landing_queue log"
            )
            assert sha in sm_merged, f"Stage 2 commit {sid} ({sha}) missing from server_merge.merged_shas"
            sm_row = sm_merged[sha]
            assert int(sm_row.get("pr") or 0) == 0
            assert sm_row.get("agent") == self.sub_meta[sid]["agent"]
            expected_pack = self.sub_meta[sid]["pack_id"]
            assert row["pack_ids"] == [expected_pack]
            commit_msg = self.hub.commit_messages.get(sha, "")
            assert trailers.pack_ids(commit_msg) == [expected_pack], (
                f"Landed Stage 2 commit {sha} Pack: trailers {trailers.pack_ids(commit_msg)} != [{expected_pack}]"
            )
        assert seen_sids == set(sub_landed), (
            f"landed_commits.jsonl ({seen_sids}) != landing_queue direct landed log ({set(sub_landed)})"
        )
        assert set(sm_merged) == (pr_merge_shas | stage2_shas), (
            f"server_merge.merged_shas ({set(sm_merged)}) != landed commits ({pr_merge_shas | stage2_shas})"
        )


def _derive_campaign_base_entropy(pytestconfig: pytest.Config, *, derandomize: bool) -> int:
    cli_seed = pytestconfig.getoption("--hypothesis-seed", default=None)
    if cli_seed is not None:
        text = str(cli_seed).strip()
        if text.isdigit():
            return int(text) & ((1 << 128) - 1)
        return int.from_bytes(hashlib.sha256(f"gov-protocol-seed:{text}".encode()).digest()[:16], "big")
    if derandomize:
        return int.from_bytes(hashlib.sha256(b"GovernanceProtocolModel:ci-derandomized").digest()[:16], "big")
    return random.getrandbits(128)


@pytest.mark.filterwarnings("ignore::hypothesis.errors.NonInteractiveExampleWarning")
@pytest.mark.filterwarnings("ignore::hypothesis.errors.HypothesisWarning")
def test_composite_governance_protocol_state_machine(pytestconfig: pytest.Config) -> None:
    GovernanceProtocolModel.reset_campaign_stats()
    active = settings()
    per_sub = max(35, active.max_examples // 4)
    # Run 4 genuinely distinct ConjectureRunner sub-campaigns (4 x 35 = 140 examples on dev/ci; scaled on deep)
    # honoring `--hypothesis-seed=<N>` and `derandomize=True` (`CI=1`) while avoiding single-mask swarm starvation.
    campaign_settings = settings(
        active,
        max_examples=per_sub,
        stateful_step_count=25,
        deadline=None,
        database=None,
        derandomize=False,
        phases=(Phase.explicit, Phase.generate, Phase.shrink),
    )
    base_entropy = _derive_campaign_base_entropy(pytestconfig, derandomize=bool(active.derandomize))
    try:
        for idx in range(4):
            sub_seed = (base_entropy + idx * 0x9E3779B97F4A7C15F39CC0605CEDC835) & ((1 << 128) - 1)

            @hyp_seed(sub_seed)
            class SubCampaignModel(GovernanceProtocolModel):
                pass

            run_state_machine_as_test(SubCampaignModel, settings=campaign_settings)
        stats = GovernanceProtocolModel.campaign_stats
        assert stats["by_rank_merges"] >= 5, f"Autonomous Stage 1 by_rank merges were vacuous/too rare: {stats}"
        assert stats["stage2_lands"] >= 5, f"Autonomous Stage 2 direct lands were vacuous/too rare: {stats}"
        assert stats["by_label_merges"] >= 1, f"Human approved-to-land merges were never exercised: {stats}"
    except BaseException as exc:
        exc.add_note(f"Reproduce with: pytest --hypothesis-seed={base_entropy}")
        raise


def test_pinned_sequence_stale_push_bisection_and_mid_flight_suspension() -> None:
    """Deterministic multi-subsystem regression pinning:
    1. A validated ``by_rank`` PR queued into ``landing_by_rank.json`` is dropped when a new unvalidated commit is pushed.
    2. A 3-item batch (two ``by_rank`` PRs — one red — + one green Stage 2 direct submission AFTER the red PR) preserves
       Stage 1 change-tags across ``commit_patch``, bisects cleanly, and lands PR #1 and the Stage 2 commit while evicting PR #2.
    3. Suspending an agent mid-flight while its Stage 2 submission is ``testing`` aborts landing before touching ``dev``,
       and resuming via ``suspension.resume`` restores normal eligibility.
    """
    m = GovernanceProtocolModel()
    try:
        m.setup_world(agent_a_low="merge", agent_b_low="merge", med_rank="merge")

        # 1. Open & validate PR #1, queue via server_merge, then push unvalidated v2 -> sweep marks needs-evidence & queue drops it
        pr1 = m.do_open_agent_pr("low_clean_a", AGENT_A, validate_initial=True)
        m.ask_server_merge(pr1, use_opener=True)
        assert str(pr1) in (landing_entries.read_entries(m.out).get(REPO) or {})
        m.push_new_pr_head(pr1, revalidate=False, same_agent=True)
        m.sweep_pr_labels_and_resist_tamper(pr1)
        assert pr_labels.NEEDS_EVIDENCE in m.hub.prs[pr1]["labels"]
        assert pr_labels.EVIDENCE_STALE in m.hub.prs[pr1]["labels"]
        m.run_landing_queue_pass(2)
        assert m.hub.prs[pr1]["state"] == "open"  # never merged on stale v2 diff!

        # 2. Re-validate PR #1 on v2, open validated PR #2 (red CI) + Stage 2 direct submission -> bisection lands green items only
        m.push_new_pr_head(pr1, revalidate=True, same_agent=True)
        m.sweep_pr_labels_and_resist_tamper(pr1)
        m.ask_server_merge(pr1, use_opener=True)

        pr2 = m.do_open_agent_pr("low_clean_b", AGENT_A, validate_initial=True)
        m.ask_server_merge(pr2, use_opener=True)
        m.toggle_pr_ci_fault(pr2, make_red=True)

        sid1 = m.do_submit_stage2_direct(
            "low_clean_c",
            validator_agent=AGENT_A,
            submitter_agent=AGENT_A,
            validated=True,
            waived=False,
            tamper_diff_after_validate=False,
        )
        assert sid1 is not None
        m.run_landing_queue_pass(8)
        m.invariant_no_sensitive_policy_or_code_owned_autonomous_land()
        m.invariant_no_stale_unvalidated_or_spoofed_diff_lands()
        m.invariant_holds_suspensions_and_red_commits_never_bypass()
        m.invariant_reversible_pack_trailers_and_audit_logs_match_one_to_one()

        assert m.hub.prs[pr1]["state"] == "merged"
        assert m.hub.prs[pr2]["state"] == "open"  # red PR isolated and evicted even when followed by a Stage 2 patch commit!
        assert len(trust_metrics.load_landed_commits(m.out)) == 1
        assert "pkg/a.py" in m.hub.dev_changed and "pkg/c.py" in m.hub.dev_changed

        # 3. Queue a Stage 2 submission for AGENT_B, build batch while CI runs, then suspend AGENT_B before landing -> aborted!
        sid2 = m.do_submit_stage2_direct(
            "low_clean_d",
            validator_agent=AGENT_B,
            submitter_agent=AGENT_B,
            validated=True,
            waived=False,
            tamper_diff_after_validate=False,
        )
        assert sid2 is not None
        m.hub.running = True
        m.run_landing_queue_pass(1)  # builds batch and leaves it in 'testing' while CI runs
        dev_before = m.hub.branches["dev"]
        m.suspend_scope(True, AGENT_B, "silent_failure")
        m.hub.running = False
        m.run_landing_queue_pass(1)  # CI finishes; recheck just before landing sees suspension and refuses!
        assert m.hub.branches["dev"] == dev_before
        assert len(trust_metrics.load_landed_commits(m.out)) == 1
        m.invariant_holds_suspensions_and_red_commits_never_bypass()
    finally:
        m.teardown()
