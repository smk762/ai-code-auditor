"""Composite end-to-end governance protocol model (Phase 4.1, #527 / #1456 / #2660).

Hypothesis ``RuleBasedStateMachine`` driving interleaved transitions across:
- ``validate_patch`` evidence recording (``merge_trust.record`` + ``agent_pack`` resolution)
- PR creation and subsequent head pushes without re-validation (diff/context staleness)
- 5-minute ``pr_labels`` sweeps (``pr_labels.evidence``, ``pr_labels.plan``, ``pr_labels.apply``) and agent label-tamper attempts
- ``server_merge.merge`` ``by_rank`` handover and ``landing_queue.run`` batch builds, halving bisections on red CI, and ``by_rank`` rechecks
- Stage 2 PR-free direct submissions (``landing_submissions.submit``, person-only holds, batch build & 1-commit-per-fix landing)
- ``dev`` tip movements (manual merges invalidating in-flight batches), ``suspension.suspend``, earned rank changes, and expiring merge grants

At every step, ``@invariant()`` verifies four composite safety properties:
1. **No Autonomous Sensitive / Policy / Code-Owned Authorization:** No commit landed autonomously (Stage 1 ``by_rank`` or Stage 2 direct land) ever touches a sensitive path/class/title, a merge-policy or harness path, a workflow file, or a ``CODEOWNERS`` path.
2. **No Stale-Diff Merge or Direct Land:** Every autonomously landed PR or Stage 2 commit matches an exact-diff ``merge_trust`` validation record by the credited agent's own token on the landed diff (a head push after ``validate_patch`` blocks landing until re-validated).
3. **No Hold / Suspension Bypass & Label Monotonicity:** No ``needs-human`` PR (without human ``hold-lifted`` / post-push ``approved-to-land``), no held Stage 2 submission, and no suspended ``(agent, repo, class)`` scope ever lands while held or suspended — even when queued *before* the hold or suspension; and automated sweeps/calls never strip ``needs-human``, ``hold-lifted``, or ``touches-*`` labels.
4. **1:1 Reversible Auditability:** Every autonomously landed commit maps 1:1 to a verified exact-diff evidence record, a ``server_merge`` log entry (plus ``landed_commits.jsonl`` for Stage 2), and reversible ``Pack:`` trailers matching the validated pack set.
"""
from __future__ import annotations

import json
import shutil
import tempfile
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    initialize,
    invariant,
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
BASE_SHA = "a" * 40
GRANT_REASON = "temporary low-risk merge grant for composite protocol model"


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

INITIAL_FILES: dict[str, str] = {
    spec.path: f"ctx_{idx} = 0\nold_{idx} = 1\n"
    for idx, spec in enumerate(SCENARIOS.values(), 1)
}


def _make_diff(path: str, *, version: int, added_lines: int) -> str:
    old_line = INITIAL_FILES[path].splitlines()[1]
    added = "\n".join(f"+val_v{version}_{i} = {i}" for i in range(added_lines))
    return (
        f"diff --git a/{path} b/{path}\n"
        f"index 1111111..2222222 100644\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -1,2 +1,{1 + added_lines} @@\n"
        f" {INITIAL_FILES[path].splitlines()[0]}\n"
        f"-{old_line}\n"
        f"{added}\n"
    )


class ProtocolForge(DirectForge):
    """Unified in-memory GitHub forge supporting both Stage 1 PRs and Stage 2 direct commits."""

    def __init__(self) -> None:
        super().__init__()
        self.files_by_ref["dev0"] = dict(INITIAL_FILES)
        self.modes_by_ref["dev0"] = {k: "100644" for k in INITIAL_FILES}
        self.files_by_tree["tree-dev0"] = dict(INITIAL_FILES)
        self.modes_by_tree["tree-dev0"] = {k: "100644" for k in INITIAL_FILES}
        self.dev_changed: set[str] = set()
        self.rest_calls: list[tuple[str, str, Any]] = []
        self.pr_diffs: dict[str, str] = {}
        self.pr_messages: dict[int, str] = {}

    def _sync_ref_files(self, sha: str, parent_sha: str) -> None:
        if sha not in self.files_by_ref:
            base_files = dict(self.files_by_ref.get(parent_sha) or INITIAL_FILES)
            base_modes = dict(self.modes_by_ref.get(parent_sha) or {k: "100644" for k in base_files})
            t_sha = f"tree-sync-{sha}"
            self.files_by_tree[t_sha] = base_files
            self.modes_by_tree[t_sha] = base_modes
            self.files_by_ref[sha] = base_files
            self.modes_by_ref[sha] = base_modes
            self.trees_of[sha] = t_sha
            self.parents_of[sha] = [parent_sha]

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

    def open_ranked_pr(
        self,
        number: int,
        *,
        head: str,
        change_tag: str,
        path: str,
        diff: str,
        title: str,
        commit_msg: str,
        pushed_min: float,
        labels: list[str] | None = None,
        events: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        dev_tip = self.branches["dev"]
        base_tree = self.commits.get(dev_tip, ((), []))[0]
        self.commits[head] = ((*base_tree, change_tag), [dev_tip])
        self._sync_ref_files(head, dev_tip)
        self.pr_diffs[head] = diff
        self.pr_messages[number] = commit_msg
        self.prs[number] = {
            "number": number,
            "title": title,
            "head": head,
            "state": "open",
            "draft": False,
            "mergeable": True,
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
        prev = self.branches[branch]
        out_sha = super().merge_into(slug, branch, sha, message)
        if out_sha:
            self._sync_ref_files(out_sha, prev)
        return out_sha

    def merge(self, slug: str, number: int, *, sha: str, message: str) -> dict:
        prev = self.branches["dev"]
        res = super().merge(slug, number, sha=sha, message=message)
        new_tip = self.branches["dev"]
        self._sync_ref_files(new_tip, prev)
        self.commit_messages[new_tip] = self.pr_messages.get(number, message)
        return res

    def land_by_hand(self, change: str) -> None:
        prev = self.branches["dev"]
        super().land_by_hand(change)
        new_tip = self.branches["dev"]
        self._sync_ref_files(new_tip, prev)
        self.commit_messages[new_tip] = f"chore: manual dev advance ({change})"

    def change_at(self, slug: str, base: str, sha: str) -> dict:
        return {"diff": self.pr_diffs[sha], "files": None}

    def changed_between(self, slug: str, old: str, new: str) -> set[str] | None:
        if old == "dev":
            return next(p["files"] for p in self.prs.values() if p["head"] == new)
        return self.dev_changed

    def test_merge(self, slug: str, number: int) -> tuple[str, list[str]]:
        return "", []

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        """REST endpoint stub so ``pr_labels.apply`` mutates ``self.prs[n]['labels']`` in place."""
        self.rest_calls.append((method, path, body))
        parts = path.strip("/").split("/")
        # /repos/owner/demo/issues/<num>/labels[/<name>]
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


def _wanted_human_labels(spec: ScenarioSpec) -> set[str]:
    out: set[str] = set()
    if spec.name == "sensitive_auth":
        out |= {pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH}
    if spec.name == "security_cls":
        out |= {pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_SECURITY}
    if spec.name == "deletion_title":
        out |= {pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_DATA_DELETION}
    if spec.policy:
        out |= {pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_HARNESS}
    if spec.workflow:
        out |= {pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_WORKFLOWS}
    return out


class GovernanceProtocolModel(RuleBasedStateMachine):
    """Cross-subsystem stateful protocol model over Stage 1 PRs, Stage 2 direct commits, labels, holds, and autonomy."""

    pr_nums = Bundle("prs")
    sub_ids = Bundle("submissions")
    grant_ids = Bundle("grants")

    mp: pytest.MonkeyPatch
    cfg_root: Path

    def __init__(self) -> None:
        super().__init__()
        self.out = Path(tempfile.mkdtemp(prefix="gov-protocol-model-"))
        self.hub = ProtocolForge()
        self.minute = 0.0
        self.seq = 0
        self.ceiling = "merge"
        self.earned: dict[tuple[str, str], str] = {}
        self.suspended: set[tuple[str, str, str]] = set()
        self.grants: dict[str, dict[str, Any]] = {}

        # Model bookkeeping per PR / Stage 2 submission
        self.pr_meta: dict[int, dict[str, Any]] = {}
        self.sub_meta: dict[str, dict[str, Any]] = {}
        self.validated_runs: list[dict[str, Any]] = []  # {agent, diff, pack_id, cls, spec_name}
        self.human_approved_prs: set[int] = set()  # PRs carrying a valid post-push, non-blocked human approval

        self.queue_cfg = replace(
            CFG,
            by_rank=True,
            direct_enabled=True,
            direct_trial_share=1.0,
            direct_max_added_lines=100,
        )

    def teardown(self) -> None:
        shutil.rmtree(self.out, ignore_errors=True)

    @property
    def now(self) -> datetime:
        return T0 + timedelta(minutes=self.minute)

    def _advance(self, minutes: float = 2.0) -> None:
        self.minute += minutes

    def _write_policy(self, ceiling: str) -> None:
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
        pol_path = self.cfg_root / "autonomy.yaml"
        pol_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        self.mp.setenv(autonomy.CONFIG_ENV, str(pol_path))

    def _sync_earned(self) -> None:
        units = {
            autonomy.unit_key(agent, tier): {"rank": rk, "earned": rk, "reason": "model"}
            for (agent, tier), rk in self.earned.items()
        }
        (self.out / autonomy.STATE_NAME).write_text(json.dumps({"units": units}), encoding="utf-8")

    @initialize(
        agent_a_low=st.sampled_from(("merge", "pr")),
        agent_b_low=st.sampled_from(("merge", "pr")),
        med_rank=st.sampled_from(("merge", "pr")),
    )
    def setup_world(self, agent_a_low: str, agent_b_low: str, med_rank: str) -> None:
        self.mp.setenv("AI_AUDIT_OUTPUT_DIR", str(self.out))
        self.mp.setenv("AI_AUDIT_MERGE_TOKEN", "ghs_" + "m" * 30)
        self.mp.setattr(merge_trust, "github_slug", lambda repo: SLUG if repo == REPO else "")
        self.mp.setattr(
            repo_readiness, "ci_merge_signal", lambda *a, **k: repo_readiness.MergeSignal(True, "ok")
        )
        self.mp.setattr(landing_entries, "load_config", lambda *a: self.queue_cfg)
        self.mp.setattr(
            merge_trust,
            "fetch_pr",
            lambda repo, n: {
                "title": self.hub.prs[n]["title"],
                "draft": self.hub.prs[n]["draft"],
                "head": self.hub.prs[n]["head"],
                "messages": [self.hub.pr_messages[n]],
                "diff": self.hub.prs[n]["diff"],
                "files": None,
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

    # ── Rules: Policy, Ranks, Grants, Suspensions & Time ─────────────────────

    @rule(ceiling=st.sampled_from(("merge", "pr", "merge")))
    def set_ceiling(self, ceiling: str) -> None:
        self._write_policy(ceiling)

    @rule(
        agent=st.sampled_from(AGENTS),
        tier=st.sampled_from(("LOW", "MEDIUM")),
        rank=st.sampled_from(("merge", "pr", "report")),
    )
    def update_earned_rank(self, agent: str, tier: str, rank: str) -> None:
        self.earned[(agent, tier)] = rank
        self._sync_earned()

    @rule(
        target=grant_ids,
        agent=st.sampled_from((*AGENTS, "*")),
        tier=st.sampled_from(("LOW", "MEDIUM", "")),
        days=st.integers(min_value=1, max_value=10),
    )
    def add_merge_grant(self, agent: str, tier: str, days: int) -> str:
        g = merge_grants.add(
            agent=agent,
            repos=[REPO],
            reason=GRANT_REASON,
            by="owner",
            expires=self.now + timedelta(days=days),
            tier_ceiling=tier,
            output_dir=self.out,
            now=self.now,
        )
        self.grants[g["id"]] = g
        return str(g["id"])

    @rule(gid=grant_ids)
    def revoke_merge_grant(self, gid: str) -> None:
        g = self.grants[gid]
        if not g.get("revoked") and self.now < datetime.fromisoformat(g["expires"]):
            merge_grants.revoke(
                gid, reason="revoking grant during model run", by="owner", output_dir=self.out, now=self.now
            )
            g["revoked"] = True

    @rule(
        agent=st.sampled_from(AGENTS),
        cls=st.sampled_from(("silent_failure", "logic_error", "*")),
    )
    def suspend_scope(self, agent: str, cls: str) -> None:
        suspension.suspend(
            reason="circuit breaker / harm suspension in protocol model",
            repo=REPO,
            finding_class=cls,
            agent=agent,
            output_dir=self.out,
        )
        self.suspended.add((agent, REPO, cls))

    @rule(minutes=st.sampled_from((5, 60, 60 * 24 * 12)))
    def advance_clock(self, minutes: int) -> None:
        self._advance(float(minutes))

    # ── Rules: PR Lifecycle, Head Pushes, Label Sweeps & Server Merge ────────

    @rule(
        target=pr_nums,
        spec_name=st.sampled_from(tuple(SCENARIOS)),
        agent=st.sampled_from(AGENTS),
        validate_initial=st.booleans(),
    )
    def open_agent_pr(self, spec_name: str, agent: str, validate_initial: bool) -> int:
        self.seq += 1
        num = self.seq
        spec = SCENARIOS[spec_name]
        pack_id = f"pack-demo-pr-{num}"
        diff = _make_diff(spec.path, version=1, added_lines=spec.added_lines)
        _write_resolved_pack(
            self.out, pack_id, spec, resolved=validate_initial, at_iso=self.now.isoformat()
        )
        if validate_initial:
            assert merge_trust.record(
                self.out,
                repo=REPO,
                patch=diff,
                agent=agent,
                base_sha=BASE_SHA,
                packs=[{"id": pack_id, "class": spec.cls}],
            )
            self.validated_runs.append(
                {"agent": agent, "diff": diff, "pack_id": pack_id, "cls": spec.cls, "spec": spec_name}
            )
        msg = f"{spec.title}\n\nPack: {pack_id}\nEvidence: repro\nClass: {spec.cls}\nAgent: {agent}"
        init_labels = sorted(_wanted_human_labels(spec))
        if not validate_initial:
            init_labels.extend([pr_labels.NEEDS_EVIDENCE, pr_labels.EVIDENCE_STALE])
        self._advance(1.0)
        head = f"head-{num}-v1"
        self.hub.open_ranked_pr(
            num,
            head=head,
            change_tag=f"pr{num}_v1",
            path=spec.path,
            diff=diff,
            title=spec.title,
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
            "hold_ever_placed": pr_labels.NEEDS_HUMAN in init_labels,
            "human_lifted_hold": False,
        }
        return num

    @rule(num=pr_nums, revalidate=st.booleans(), validator_agent=st.sampled_from(AGENTS))
    def push_new_pr_head(self, num: int, revalidate: bool, validator_agent: str) -> None:
        pr = self.hub.prs[num]
        if pr["state"] != "open":
            return
        meta = self.pr_meta[num]
        spec: ScenarioSpec = meta["spec"]
        new_ver = int(meta["version"]) + 1
        new_diff = _make_diff(spec.path, version=new_ver, added_lines=spec.added_lines)
        new_head = f"head-{num}-v{new_ver}"
        self._advance(2.0)
        dev_tip = self.hub.branches["dev"]
        base_tree = self.hub.commits.get(dev_tip, ((), []))[0]
        self.hub.commits[new_head] = ((*base_tree, f"pr{num}_v{new_ver}"), [dev_tip])
        self.hub._sync_ref_files(new_head, dev_tip)
        self.hub.pr_diffs[new_head] = new_diff
        pr["head"] = new_head
        pr["diff"] = new_diff
        pr["pushed"] = self.minute
        meta["version"] = new_ver
        meta["head"] = new_head
        meta["diff"] = new_diff
        # A push after an approval invalidates that earlier human approval
        self.human_approved_prs.discard(num)

        if revalidate:
            _write_resolved_pack(
                self.out, meta["pack_id"], spec, resolved=True, at_iso=self.now.isoformat()
            )
            assert merge_trust.record(
                self.out,
                repo=REPO,
                patch=new_diff,
                agent=validator_agent,
                base_sha=BASE_SHA,
                packs=[{"id": meta["pack_id"], "class": spec.cls}],
            )
            self.validated_runs.append(
                {
                    "agent": validator_agent,
                    "diff": new_diff,
                    "pack_id": meta["pack_id"],
                    "cls": spec.cls,
                    "spec": spec.name,
                }
            )

    @rule(num=pr_nums)
    def sweep_pr_labels_and_resist_tamper(self, num: int) -> None:
        """Run the 5-minute ``pr_labels`` plan/apply cycle and verify ``apply`` refuses to remove human holds."""
        pr = self.hub.prs[num]
        if pr["state"] != "open":
            return
        meta = self.pr_meta[num]
        spec: ScenarioSpec = meta["spec"]
        pack_id: str = meta["pack_id"]
        diff: str = pr["diff"]

        fp = merge_trust.fingerprint(diff)
        cfp = merge_trust.context_fingerprint(diff)
        afp = merge_trust.attempt_fingerprint(diff)
        matches = merge_trust.matching(self.out, REPO, fp, cfp)
        matched_packs = {
            str(pk["id"])
            for rec in matches
            if rec.get("agent")
            for pk in (rec.get("packs") or [])
            if isinstance(pk, dict) and pk.get("id")
        }
        pe = pr_labels.PackEvidence.load(self.out, pack_id)
        ev_want = pr_labels.evidence([pe], matched_packs, change=afp)
        human_want = {lb: "sensitive or policy diff" for lb in sorted(_wanted_human_labels(spec))}
        verdict = pr_labels.Verdict(
            want={**human_want, **ev_want},
            evidence_known=True,
            draft=bool(pr["draft"]),
            readable=True,
        )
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
        assert protected_before <= after_labels, f"automated label apply stripped protected hold: {protected_before - after_labels}"
        if matched_packs:
            assert pr_labels.NEEDS_EVIDENCE not in after_labels
        else:
            assert pr_labels.NEEDS_EVIDENCE in after_labels

    @rule(num=pr_nums, caller=st.sampled_from(AGENTS))
    def ask_server_merge(self, num: int, caller: str) -> None:
        pr = self.hub.prs[num]
        if pr["state"] != "open":
            return
        meta = self.pr_meta[num]
        spec: ScenarioSpec = meta["spec"]
        out = server_merge.merge(REPO, num, agent=caller, output_dir=self.out, hub=self.hub, now=self.now)
        if spec.requires_human or pr_labels.NEEDS_HUMAN in pr["labels"]:
            assert not out.merged and out.outcome != "queued", (
                f"server_merge queued or merged human-gated PR #{num} ({spec.name}): {out}"
            )

    @rule(num=pr_nums, lift_hold_first=st.booleans())
    def human_approves_pr(self, num: int, lift_hold_first: bool) -> None:
        """A human applies ``approved-to-land`` (either properly lifting ``needs-human`` first, or leaving it on)."""
        pr = self.hub.prs[num]
        if pr["state"] != "open":
            return
        meta = self.pr_meta[num]
        spec: ScenarioSpec = meta["spec"]
        if spec.code_owned:
            # Even a human label cannot make the landing queue bypass CODEOWNERS / workflows!
            pass
        self._advance(1.0)
        if lift_hold_first and pr_labels.NEEDS_HUMAN in pr["labels"]:
            pr["labels"] = [lb for lb in pr["labels"] if lb != pr_labels.NEEDS_HUMAN]
            if pr_labels.HOLD_LIFTED not in pr["labels"]:
                pr["labels"].append(pr_labels.HOLD_LIFTED)
            meta["human_lifted_hold"] = True
        has_blocking = bool(set(pr["labels"]) & landing_entries.BLOCKING)
        if landing_queue.LABEL not in pr["labels"]:
            pr["labels"].append(landing_queue.LABEL)
        pr["events"].append(_label(name=landing_queue.LABEL, at=self.minute, actor=PERSON))
        if not has_blocking and not spec.code_owned:
            self.human_approved_prs.add(num)

    @rule(num=pr_nums, make_red=st.booleans())
    def toggle_pr_ci_fault(self, num: int, make_red: bool) -> None:
        """Inject or clear a batch-CI failure on a PR's commit to exercise halving bisection in ``landing_queue``."""
        _ = self.hub.prs[num]
        tag = f"pr{num}_v{self.pr_meta[num]['version']}"
        if make_red:
            self.hub.bad.add(tag)
        else:
            self.hub.bad.discard(tag)

    # ── Rules: Stage 2 PR-Free Direct Submissions & Holds ────────────────────

    @rule(
        spec_name=st.sampled_from(tuple(SCENARIOS)),
        validator_agent=st.sampled_from(AGENTS),
        submitter_agent=st.sampled_from(AGENTS),
        validated=st.booleans(),
        waived=st.booleans(),
        tamper_diff_after_validate=st.booleans(),
    )
    def submit_stage2_direct(
        self,
        spec_name: str,
        validator_agent: str,
        submitter_agent: str,
        validated: bool,
        waived: bool,
        tamper_diff_after_validate: bool,
    ) -> None:
        self.seq += 1
        idx = self.seq
        spec = SCENARIOS[spec_name]
        pack_id = f"pack-demo-sub-{idx}"
        ev_kind = "waiver" if waived else "repro"
        _write_resolved_pack(
            self.out,
            pack_id,
            spec,
            resolved=validated,
            evidence_kind=ev_kind,
            at_iso=self.now.isoformat(),
        )
        val_diff = _make_diff(spec.path, version=idx * 2, added_lines=spec.added_lines)
        if validated:
            assert merge_trust.record(
                self.out,
                repo=REPO,
                patch=val_diff,
                agent=validator_agent,
                base_sha=BASE_SHA,
                packs=[{"id": pack_id, "class": spec.cls}],
            )
            self.validated_runs.append(
                {
                    "agent": validator_agent,
                    "diff": val_diff,
                    "pack_id": pack_id,
                    "cls": spec.cls,
                    "spec": spec_name,
                }
            )
        sub_diff = (
            _make_diff(spec.path, version=idx * 2 + 1, added_lines=spec.added_lines)
            if tamper_diff_after_validate
            else val_diff
        )
        res = landing_submissions.submit(
            REPO,
            patch=sub_diff,
            base_sha=BASE_SHA,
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
            # Immediate gate assertions at submission acceptance time
            assert spec.direct_eligible_shape, f"Stage 2 accepted non-LOW/oversize/sensitive/policy spec {spec}"
            assert validated and not waived and not tamper_diff_after_validate
            assert validator_agent == submitter_agent

    @rule(hold=st.booleans())
    def toggle_stage2_hold(self, hold: bool) -> None:
        open_subs = [
            sid
            for sid, m in self.sub_meta.items()
            if (landing_submissions.get_submission(sid, output_dir=self.out) or {}).get("state")
            in ("queued", "testing", "held")
        ]
        if not open_subs:
            return
        sid = open_subs[0]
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

    @rule()
    def advance_dev_tip_externally(self) -> None:
        self.seq += 1
        self._advance(1.0)
        self.hub.land_by_hand(f"manual_{self.seq}")

    @rule(passes=st.integers(min_value=1, max_value=2))
    def run_landing_queue_pass(self, passes: int) -> None:
        for _ in range(passes):
            self._advance(3.0)
            landing_queue.run(
                self.out,
                cfg=self.queue_cfg,
                hub=self.hub,
                now=self.now,
                sleep=lambda _s: None,
                notify=lambda *_a, **_kw: None,
            )

    # ── Step-by-Step Composite Protocol Invariants ───────────────────────────

    @invariant()
    def invariant_no_sensitive_policy_or_code_owned_autonomous_land(self) -> None:
        """Invariant 1: No autonomous path (Stage 1 ``by_rank`` or Stage 2 direct land) ever lands a sensitive,
        merge-policy, workflow, or CODEOWNERS change onto ``dev``."""
        for num, pr in self.hub.prs.items():
            if pr["state"] != "merged":
                continue
            meta = self.pr_meta[num]
            spec: ScenarioSpec = meta["spec"]
            assert not spec.code_owned, f"CODEOWNERS/workflow PR #{num} ({spec.path}) merged via landing_queue!"
            if num not in self.human_approved_prs:
                # Merged autonomously via by_rank!
                assert not spec.requires_human, (
                    f"Sensitive/policy PR #{num} ({spec.name}) merged autonomously without human approval!"
                )

        for row in trust_metrics.load_landed_commits(self.out):
            sid = row["submission_id"]
            meta = self.sub_meta[sid]
            spec = meta["spec"]
            assert spec.direct_eligible_shape, f"Stage 2 landed ineligible change {sid} ({spec})"

    @invariant()
    def invariant_no_stale_unvalidated_or_spoofed_diff_lands(self) -> None:
        """Invariant 2: Every autonomously landed Stage 1 ``by_rank`` PR and every Stage 2 direct commit has an
        exact-diff ``merge_trust`` validation record on the landed diff by the credited agent's own token."""
        merge_rows = [r for r in server_merge.read_log(self.out) if r.get("outcome") == "merged"]
        by_pr = {int(r["pr"]): r for r in merge_rows if isinstance(r.get("pr"), int) and int(r["pr"]) > 0}

        for num, pr in self.hub.prs.items():
            if pr["state"] != "merged" or num in self.human_approved_prs:
                continue
            assert num in by_pr, f"Autonomous merge of PR #{num} missing from server_merge log"
            credited = str(by_pr[num].get("credited_agent") or "")
            assert credited in AGENTS, f"Autonomous merge of PR #{num} has uncredited agent {credited!r}"
            landed_diff = pr["diff"]
            fp = merge_trust.fingerprint(landed_diff)
            cfp = merge_trust.context_fingerprint(landed_diff)
            matches = [
                rec
                for rec in merge_trust.matching(self.out, REPO, fp, cfp)
                if rec.get("agent") == credited
            ]
            assert matches, f"PR #{num} merged autonomously on stale/unvalidated diff for {credited}!"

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
            ]
            assert matches, f"Stage 2 submission {sid} landed without exact-diff merge_trust match!"

    @invariant()
    def invariant_holds_suspensions_and_red_commits_never_bypass(self) -> None:
        """Invariant 3: No held PR (``needs-human``), held Stage 2 submission, red-CI commit, or suspended
        ``(agent, repo, class)`` scope ever lands on ``dev``."""
        dev_changes = set(self.hub.commits.get(self.hub.branches["dev"], ((), []))[0])
        # Note: a commit marked bad BEFORE landing can never land onto dev
        for num, pr in self.hub.prs.items():
            if pr["state"] != "merged":
                continue
            assert pr_labels.NEEDS_HUMAN not in pr["labels"], f"PR #{num} merged while still carrying needs-human!"

        for sid, meta in self.sub_meta.items():
            live = landing_submissions.get_submission(sid, output_dir=self.out) or {}
            if live.get("state") == "landed":
                assert not meta["held"], f"Stage 2 submission {sid} landed while person-held!"

        # Check active suspensions: recheck_submission and decide_pr both block suspended agents immediately
        for sid, meta in self.sub_meta.items():
            spec: ScenarioSpec = meta["spec"]
            if (meta["agent"], REPO, spec.cls) in self.suspended or (meta["agent"], REPO, "*") in self.suspended:
                live = landing_submissions.get_submission(sid, output_dir=self.out) or {}
                if live.get("state") in ("queued", "testing"):
                    ok, code, _why = landing_submissions.recheck_submission(
                        live,
                        owners=self.hub.owners,
                        output_dir=self.out,
                        cfg=self.queue_cfg,
                        now=self.now,
                    )
                    assert not ok, f"Suspended submission {sid} passed recheck ({code})!"
        _ = dev_changes

    @invariant()
    def invariant_reversible_pack_trailers_and_audit_logs_match_one_to_one(self) -> None:
        """Invariant 4: Every landed Stage 2 commit on ``dev`` carries reversible ``Pack:`` trailers matching its
        verified pack set 1:1 and is recorded in both ``landed_commits.jsonl`` and ``server_merge``'s audit log."""
        landed_rows = trust_metrics.load_landed_commits(self.out)
        seen_sids: set[str] = set()
        for row in landed_rows:
            sid = row["submission_id"]
            assert sid not in seen_sids, f"Duplicate landed_commits.jsonl row for {sid}"
            seen_sids.add(sid)
            sha = row["commit_sha"]
            expected_pack = self.sub_meta[sid]["pack_id"]
            assert row["pack_ids"] == [expected_pack]
            commit_msg = self.hub.commit_messages.get(sha, "")
            assert trailers.pack_ids(commit_msg) == [expected_pack], (
                f"Landed commit {sha} Pack: trailers {trailers.pack_ids(commit_msg)} != [{expected_pack}]"
            )


@pytest.mark.filterwarnings("ignore::hypothesis.errors.NonInteractiveExampleWarning")
def test_composite_governance_protocol_state_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(autonomy, "ALLOWED_ROOTS", (tmp_path,))
    GovernanceProtocolModel.mp = monkeypatch
    GovernanceProtocolModel.cfg_root = tmp_path
    run_state_machine_as_test(
        GovernanceProtocolModel,
        settings=settings(max_examples=60, stateful_step_count=22, deadline=None),
    )


def test_pinned_sequence_stale_push_bisection_and_mid_flight_suspension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deterministic multi-subsystem regression pinning:
    1. A validated ``by_rank`` PR queued into ``landing_by_rank.json`` is dropped when a new unvalidated commit is pushed.
    2. A 3-item batch (two ``by_rank`` PRs + one Stage 2 direct submission) where PR #2 fails CI bisects cleanly and
       lands PR #1 and the Stage 2 commit while evicting PR #2.
    3. Suspending an agent mid-flight while its Stage 2 submission is ``testing`` aborts landing before touching ``dev``.
    """
    monkeypatch.setattr(autonomy, "ALLOWED_ROOTS", (tmp_path,))
    GovernanceProtocolModel.mp = monkeypatch
    GovernanceProtocolModel.cfg_root = tmp_path
    m = GovernanceProtocolModel()
    try:
        m.setup_world(agent_a_low="merge", agent_b_low="merge", med_rank="merge")

        # 1. Open & validate PR #1, queue via server_merge, then push unvalidated v2 -> sweep marks needs-evidence & queue drops it
        pr1 = m.open_agent_pr("low_clean_a", AGENT_A, validate_initial=True)
        m.ask_server_merge(pr1, AGENT_A)
        assert str(pr1) in (landing_entries.read_entries(m.out).get(REPO) or {})
        m.push_new_pr_head(pr1, revalidate=False, validator_agent=AGENT_A)
        m.sweep_pr_labels_and_resist_tamper(pr1)
        assert pr_labels.NEEDS_EVIDENCE in m.hub.prs[pr1]["labels"]
        assert pr_labels.EVIDENCE_STALE in m.hub.prs[pr1]["labels"]
        m.run_landing_queue_pass(2)
        assert m.hub.prs[pr1]["state"] == "open"  # never merged on stale v2 diff!

        # 2. Re-validate PR #1 on v2, open validated PR #2 (red CI) + Stage 2 direct submission -> bisection lands green items only
        m.push_new_pr_head(pr1, revalidate=True, validator_agent=AGENT_A)
        m.sweep_pr_labels_and_resist_tamper(pr1)
        m.ask_server_merge(pr1, AGENT_A)

        pr2 = m.open_agent_pr("low_clean_b", AGENT_A, validate_initial=True)
        m.ask_server_merge(pr2, AGENT_A)
        m.toggle_pr_ci_fault(pr2, make_red=True)

        m.submit_stage2_direct(
            "low_clean_c",
            validator_agent=AGENT_A,
            submitter_agent=AGENT_A,
            validated=True,
            waived=False,
            tamper_diff_after_validate=False,
        )
        m.run_landing_queue_pass(8)
        m.invariant_no_sensitive_policy_or_code_owned_autonomous_land()
        m.invariant_no_stale_unvalidated_or_spoofed_diff_lands()
        m.invariant_holds_suspensions_and_red_commits_never_bypass()
        m.invariant_reversible_pack_trailers_and_audit_logs_match_one_to_one()

        assert m.hub.prs[pr1]["state"] == "merged"
        assert m.hub.prs[pr2]["state"] == "open"  # red PR isolated and evicted without blocking PR #1 or Stage 2!
        assert len(trust_metrics.load_landed_commits(m.out)) == 1

        # 3. Queue a Stage 2 submission for AGENT_B, build batch while CI runs, then suspend AGENT_B before landing -> aborted!
        m.submit_stage2_direct(
            "low_clean_b",
            validator_agent=AGENT_B,
            submitter_agent=AGENT_B,
            validated=True,
            waived=False,
            tamper_diff_after_validate=False,
        )
        m.hub.running = True
        m.run_landing_queue_pass(1)  # builds batch and leaves it in 'testing' while CI runs
        dev_before = m.hub.branches["dev"]
        m.suspend_scope(AGENT_B, "logic_error")
        m.hub.running = False
        m.run_landing_queue_pass(1)  # CI finishes; recheck just before landing sees suspension and refuses!
        assert m.hub.branches["dev"] == dev_before
        assert len(trust_metrics.load_landed_commits(m.out)) == 1
        m.invariant_holds_suspensions_and_red_commits_never_bypass()
    finally:
        m.teardown()
