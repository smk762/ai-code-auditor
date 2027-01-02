"""Stage 2 (#2660): per-commit trust & harm accounting, ``decide_direct`` ``land`` eligibility, deterministic
hash-split trial, person-only holds, per-change inspection page, and 1-commit-per-fix batch landing."""
from __future__ import annotations

import hashlib
import itertools
import json
import subprocess
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import (
    agent_pack,
    agent_tokens, api_app,
    autonomy,
    harm_labels,
    landing_entries,
    landing_queue,
    landing_submissions,
    merge_trust,
    repo_readiness,
    server_merge,
    trust_metrics,
)
from tests.test_landing_queue import CFG, T0, FakeGitHub

AGENT = "antigravity:gemini-4-neon"
OTHER_AGENT = "cursor:grok-4.7"
SHARED = "shared-" + "s" * 25
BASE_SHA = "a" * 40


def _make_patch(path: str, old_line: str = "old = 1", added_count: int = 2) -> str:
    added = "\n".join(f"+new_{i} = {i}" for i in range(added_count))
    return (
        f"diff --git a/{path} b/{path}\n"
        f"index 1111111..2222222 100644\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -1,2 +1,{1 + added_count} @@\n"
        f" ctx = 0\n"
        f"-{old_line}\n"
        f"{added}\n"
    )


def _write_pack(
    out: Path,
    pack_id: str,
    *,
    repo: str = "demo",
    severity: str = "LOW",
    cls: str = "silent_failure",
    title: str = "Return value ignored in helper",
    evidence_kind: str = "repro",
    tool: str = "pytest",
    resolved_at: str = "2026-12-01T00:00:00+00:00",
) -> None:
    pack = agent_pack.AgentCodingPack.from_dict({
        "work_item_id": pack_id,
        "kind": "nightly",
        "priority": {"severity": severity, "score": 0.3},
        "repo": {"name": repo, "base_branch": "dev"},
        "location": {"file_path": "pkg/mod.py", "line": 10},
        "narrative": {"title": title, "finding_type": "bug"},
        "governance": {"finding_class": {"id": cls, "guard": "rule", "by": "static:ruff"}} if cls else {},
        "verification": {
            "tool": tool,
            "evidence": {
                "kind": evidence_kind,
                "tool": tool,
                "reason": "1 test fails on dev and passes with fix",
                "at": resolved_at,
            },
        },
        "status": "resolved",
        "status_history": [
            {
                "status": "resolved",
                "note": f"validate_patch passed (repo={repo}, tool={tool}, evidence={evidence_kind})",
                "at": resolved_at,
            }
        ],
    })
    agent_pack.write_pack(pack, out, preserve_status=False)
    agent_pack.upsert_index_entries(out, [pack])


def _set_rank(out: Path, agent: str, rank: str = "merge") -> None:
    (out / autonomy.STATE_NAME).write_text(
        json.dumps({"units": {autonomy.unit_key(agent, t): {"rank": rank, "earned": rank, "reason": "test"}
                              for t in ("LOW", "MEDIUM", "HIGH")}}),
        encoding="utf-8",
    )


class DirectForge(FakeGitHub):
    """Extends ``FakeGitHub`` with Git Data tree/blob/commit/ref operations for Stage 2 1-commit-per-fix tests."""

    def __init__(self) -> None:
        super().__init__()
        self.branches["dev"] = "dev0"
        self.commits["dev0"] = ((), [])
        self.files_by_ref: dict[str, dict[str, str]] = {"dev0": {"pkg/a.py": "ctx = 0\nold = 1\n",
                                                                 "pkg/b.py": "ctx = 0\nold = 1\n",
                                                                 "pkg/c.py": "ctx = 0\nold = 1\n"}}
        self.modes_by_ref: dict[str, dict[str, str]] = {"dev0": {"pkg/a.py": "100644",
                                                                 "pkg/b.py": "100644",
                                                                 "pkg/c.py": "100644"}}
        self.files_by_tree: dict[str, dict[str, str]] = {"tree-dev0": dict(self.files_by_ref["dev0"])}
        self.modes_by_tree: dict[str, dict[str, str]] = {"tree-dev0": dict(self.modes_by_ref["dev0"])}
        self.trees_of: dict[str, str] = {"dev0": "tree-dev0"}
        self.parents_of: dict[str, list[str]] = {"dev0": []}
        self.commit_messages: dict[str, str] = {}
        self.green_shas: set[str] = {"dev0"}
        self._seq = 0

    def green(self, sha: str) -> None:
        self.green_shas.add(sha)

    def dev_ci(self, slug: str, sha: str) -> dict:
        was_running = self.running
        self.running = sha not in self.green_shas
        try:
            return super().dev_ci(slug, sha)
        finally:
            self.running = was_running

    def file_at(self, slug: str, path: str, ref: str) -> str | None:
        return (self.files_by_ref.get(ref) or {}).get(path)

    def file_mode_at(self, slug: str, path: str, ref: str) -> str | None:
        if path not in (self.files_by_ref.get(ref) or {}):
            return None
        return (self.modes_by_ref.get(ref) or {}).get(path, "100644")

    def commit(self, slug: str, sha: str) -> tuple[str, list[str]]:
        if sha in self.trees_of:
            return self.trees_of[sha], list(self.parents_of.get(sha, []))
        return super().commit(slug, sha)

    def create_tree_commit(self, slug: str, tree_sha: str, parent_sha: str, message: str) -> str:
        self._seq += 1
        sha = hashlib.sha256(f"{self._seq}:{parent_sha}:{tree_sha}:{message}".encode("utf-8")).hexdigest()[:40]
        self.files_by_ref[sha] = dict(self.files_by_tree[tree_sha])
        self.modes_by_ref[sha] = dict(self.modes_by_tree[tree_sha])
        self.trees_of[sha] = tree_sha
        self.parents_of[sha] = [parent_sha]
        self.commit_messages[sha] = message
        self.commits[sha] = ((), [parent_sha])
        return sha

    def create_patch_commit(self, slug: str, parent_sha: str, patch: str, message: str) -> str:
        try:
            fpatches = landing_submissions.parse_text_patch(patch)
        except ValueError as exc:
            raise landing_queue.Conflict(str(exc)) from exc
        parent_files = dict(self.files_by_ref.get(parent_sha) or {})
        parent_modes = dict(self.modes_by_ref.get(parent_sha) or {})
        for fp in fpatches:
            mode = self.file_mode_at(slug, fp.path, parent_sha)
            if fp.is_new:
                if mode is not None:
                    raise landing_queue.Conflict(f"{fp.path} already exists ({mode})")
                cur = None
            else:
                if mode is None:
                    raise landing_queue.Conflict(f"{fp.path} does not exist on target tree")
                if mode != "100644":
                    raise landing_queue.NeedsPr(f"{fp.path} has mode {mode!r}, not 100644")
                cur = parent_files.get(fp.path)
            try:
                updated = landing_submissions.apply_file_patch(cur, fp)
            except landing_submissions.NeedsPr as exc:
                raise landing_queue.NeedsPr(str(exc)) from exc
            except landing_submissions.PatchConflict as exc:
                raise landing_queue.Conflict(str(exc)) from exc
            if updated is None:
                parent_files.pop(fp.path, None)
                parent_modes.pop(fp.path, None)
            else:
                parent_files[fp.path] = updated
                parent_modes[fp.path] = "100644"
        tree_digest = hashlib.sha256(json.dumps(parent_files, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        tree_sha = f"tree-{tree_digest}"
        self.files_by_tree[tree_sha] = parent_files
        self.modes_by_tree[tree_sha] = parent_modes
        return self.create_tree_commit(slug, tree_sha, parent_sha, message)

    def advance_branch(self, slug: str, branch: str, sha: str) -> None:
        cur = self.branches.get(branch, "")
        parents = self.parents_of.get(sha, [])
        if cur and parents and parents[0] != cur:
            import email.message
            import io
            import urllib.error

            raise urllib.error.HTTPError(
                "https://api.github.com",
                422,
                "not a fast-forward",
                email.message.Message(),
                io.BytesIO(b""),
            )
        self.branches[branch] = sha

    def commit_patch(self, slug: str, branch: str, parent_sha: str, patch: str, message: str) -> str:
        sha = self.create_patch_commit(slug, parent_sha, patch, message)
        self.advance_branch(slug, branch, sha)
        return sha


def test_checked_in_landing_queue_config_keeps_stage2_direct_disabled_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = landing_entries.load_config()
    assert cfg.direct_enabled is False
    assert cfg.direct_max_added_lines == 100
    assert cfg.direct_trial_share == 0.5

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_AGENT_TOKENS", str(tmp_path / "tokens.json"))
    tok = agent_tokens.add(AGENT, "work")
    client = TestClient(api_app.app)
    resp = client.post(
        "/audit/landing/submit",
        headers={"X-API-Token": tok, "X-Audit-Agent": AGENT},
        json={"repo": "ai-code-auditor", "patch": _make_patch("pkg/a.py"), "base_sha": BASE_SHA, "title": "fix: demo"},
    )
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["accepted"] is False
    assert detail["route"] == "pr"
    assert "direct_disabled" in detail["codes"]


def test_decide_direct_enforces_low_tier_100_lines_exact_evidence_non_sensitive_and_merge_rank(
    tmp_path: Path,
) -> None:
    policy = replace(autonomy.load_config(), ceiling="merge")
    _set_rank(tmp_path, AGENT, "merge")

    # 1. Valid LOW <= 100 lines with repro evidence -> capability == 'land'
    _write_pack(tmp_path, "pack-demo-low1", severity="LOW", cls="silent_failure")
    p_ok = _make_patch("pkg/orders.py", added_count=10)
    assert merge_trust.record(tmp_path, repo="demo", patch=p_ok, agent=AGENT, base_sha=BASE_SHA,
                              packs=[{"id": "pack-demo-low1", "class": "silent_failure"}])
    d_ok = autonomy.decide_direct("demo", p_ok, title="fix(silent_failure): orders (pack-demo-low1)",
                                  output_dir=tmp_path, cfg=policy)
    assert d_ok.eligible is True and d_ok.capability == "land" and d_ok.added_lines == 10

    # 2. > 100 added lines -> refused (too_large)
    p_big = _make_patch("pkg/orders_big.py", added_count=101)
    assert merge_trust.record(tmp_path, repo="demo", patch=p_big, agent=AGENT, base_sha=BASE_SHA,
                              packs=[{"id": "pack-demo-low1", "class": "silent_failure"}])
    d_big = autonomy.decide_direct("demo", p_big, title="fix: big", output_dir=tmp_path, cfg=policy)
    assert not d_big.eligible and "too_large" in d_big.codes

    # 3. MEDIUM pack -> refused (tier_not_low)
    _write_pack(tmp_path, "pack-demo-med1", severity="MEDIUM", cls="silent_failure")
    p_med = _make_patch("pkg/med.py", added_count=4)
    assert merge_trust.record(tmp_path, repo="demo", patch=p_med, agent=AGENT, base_sha=BASE_SHA,
                              packs=[{"id": "pack-demo-med1", "class": "silent_failure"}])
    d_med = autonomy.decide_direct("demo", p_med, title="fix: med", output_dir=tmp_path, cfg=policy)
    assert not d_med.eligible and "tier_not_low" in d_med.codes

    # 4. Waived pack, unverified re-run after waiver (kind='none'), non_code, and reopened pack -> all refused
    _write_pack(tmp_path, "pack-demo-waived", severity="LOW", cls="silent_failure", evidence_kind="waiver")
    p_waived = _make_patch("pkg/waived.py", added_count=3)
    assert merge_trust.record(tmp_path, repo="demo", patch=p_waived, agent=AGENT, base_sha=BASE_SHA,
                              packs=[{"id": "pack-demo-waived", "class": "silent_failure"}])
    d_waived = autonomy.decide_direct("demo", p_waived, title="fix: waived", output_dir=tmp_path, cfg=policy)
    assert not d_waived.eligible and "unproven_pack" in d_waived.codes

    _write_pack(tmp_path, "pack-demo-waived", severity="LOW", cls="silent_failure", evidence_kind="none")
    agent_pack.update_pack_status(tmp_path, "pack-demo-waived", "unverified", "missing repro test")
    d_unver = autonomy.decide_direct("demo", p_waived, title="fix: unverified", output_dir=tmp_path, cfg=policy)
    assert not d_unver.eligible and "unproven_pack" in d_unver.codes

    _write_pack(tmp_path, "pack-demo-noncode", severity="LOW", cls="silent_failure", evidence_kind="non_code")
    p_noncode = _make_patch("pkg/noncode.py", added_count=2)
    assert merge_trust.record(tmp_path, repo="demo", patch=p_noncode, agent=AGENT, base_sha=BASE_SHA,
                              packs=[{"id": "pack-demo-noncode", "class": "silent_failure"}])
    d_noncode = autonomy.decide_direct("demo", p_noncode, title="fix: noncode", output_dir=tmp_path, cfg=policy)
    assert not d_noncode.eligible and "unproven_pack" in d_noncode.codes

    # 5. Sensitive path & merge-policy path -> refused
    p_sens = _make_patch("pkg/auth_tokens.py", added_count=3)
    assert merge_trust.record(tmp_path, repo="demo", patch=p_sens, agent=AGENT, base_sha=BASE_SHA,
                              packs=[{"id": "pack-demo-low1", "class": "silent_failure"}])
    d_sens = autonomy.decide_direct("demo", p_sens, title="fix: auth", output_dir=tmp_path, cfg=policy)
    assert not d_sens.eligible and "sensitive" in d_sens.codes

    p_pol = _make_patch("auditor/autonomy.py", added_count=2)
    assert merge_trust.record(tmp_path, repo="demo", patch=p_pol, agent=AGENT, base_sha=BASE_SHA,
                              packs=[{"id": "pack-demo-low1", "class": "silent_failure"}])
    d_pol = autonomy.decide_direct("demo", p_pol, title="fix: policy", output_dir=tmp_path, cfg=policy)
    assert not d_pol.eligible and "policy_path" in d_pol.codes

    # 5b. touches-harness (AGENT_TEXT) and .github/actions/* -> refused
    for hpath in ("config/prompts.yaml", "AGENTS.md", "sub/CLAUDE.md"):
        p_har = _make_patch(hpath, added_count=2)
        assert merge_trust.record(tmp_path, repo="demo", patch=p_har, agent=AGENT, base_sha=BASE_SHA,
                                  packs=[{"id": "pack-demo-low1", "class": "silent_failure"}])
        d_har = autonomy.decide_direct("demo", p_har, title="fix: harness", output_dir=tmp_path, cfg=policy)
        assert not d_har.eligible and "harness_path" in d_har.codes, hpath

    p_act = _make_patch(".github/actions/ci/action.yml", added_count=2)
    assert merge_trust.record(tmp_path, repo="demo", patch=p_act, agent=AGENT, base_sha=BASE_SHA,
                              packs=[{"id": "pack-demo-low1", "class": "silent_failure"}])
    d_act = autonomy.decide_direct("demo", p_act, title="fix: gh action", output_dir=tmp_path, cfg=policy)
    assert not d_act.eligible and "workflow_change" in d_act.codes

    # 6. Rank drops to 'pr' (e.g. after harm) -> refused (rank_below_merge), putting agent back to PRs
    _set_rank(tmp_path, AGENT, "pr")
    d_demoted = autonomy.decide_direct("demo", p_ok, title="fix(silent_failure): orders (pack-demo-low1)",
                                       output_dir=tmp_path, cfg=policy)
    assert not d_demoted.eligible and d_demoted.capability == "pr" and "rank_below_merge" in d_demoted.codes


def test_deterministic_hash_split_routes_control_arm_to_pr_and_treatment_arm_to_direct_land() -> None:
    arms = {landing_submissions.trial_arm("stage2-2660", [f"pack-demo-{i:03d}"], 0.5) for i in range(40)}
    assert arms == {"direct_land", "control_pr"}
    # Order-invariant on multi-pack sets
    for i in range(20):
        a = f"pack-demo-a{i}"
        b = f"pack-demo-b{i}"
        assert landing_submissions.trial_arm("s", [a, b], 0.5) == landing_submissions.trial_arm("s", [b, a], 0.5)


def test_verified_landed_commits_earn_in_low_and_revert_or_harmful_fix_demotes_agent_to_pr(tmp_path: Path) -> None:
    """Per-commit trust & harm accounting (#2660): server-verified mirror commit diffs earn in LOW, forged claims earn
    nothing, and either a revert or a person-labelled harmful fix-forward demotes merge -> pr."""
    mirror = tmp_path / "mirror"
    git_env = {
        "PATH": "/usr/bin:/bin",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    subprocess.run(["git", "init", "-q", "-b", "dev", str(mirror)], check=True, env=git_env)
    (mirror / "pkg").mkdir()
    (mirror / "pkg" / "m.py").write_text("ctx = 0\nv0 = 0\nv1 = 0\nv2 = 0\nv3 = 0\n", encoding="utf-8")
    base_time = datetime(2026, 11, 1, tzinfo=UTC)
    subprocess.run(
        ["git", "-C", str(mirror), "add", "."],
        check=True,
        env=git_env,
    )
    subprocess.run(
        ["git", "-C", str(mirror), "commit", "-q", "-m", "init"],
        check=True,
        env={**git_env, "GIT_AUTHOR_DATE": base_time.isoformat(), "GIT_COMMITTER_DATE": base_time.isoformat()},
    )
    base_sha = subprocess.run(["git", "-C", str(mirror), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    landed_shas: list[str] = []
    packs_views: list[trust_metrics.PackView] = []
    for i in range(3):
        pid = f"pack-demo-c{i}"
        t_commit = base_time + timedelta(days=i + 1)
        _write_pack(tmp_path, pid, severity="LOW", resolved_at=(t_commit - timedelta(hours=1)).isoformat())
        cur_text = (mirror / "pkg" / "m.py").read_text(encoding="utf-8")
        new_text = cur_text.replace(f"v{i} = 0", f"v{i} = {i + 1}")
        (mirror / "pkg" / "m.py").write_text(new_text, encoding="utf-8")
        diff = subprocess.run(["git", "-C", str(mirror), "diff"], check=True, capture_output=True, text=True).stdout
        assert merge_trust.record(tmp_path, repo="demo", patch=diff, agent=AGENT, base_sha=base_sha,
                                  packs=[{"id": pid, "class": "silent_failure"}])
        # Overwrite recorded timestamp so validate_patch precedes landed_at
        rec_lines = (tmp_path / merge_trust.RECORD_NAME).read_text(encoding="utf-8").splitlines()
        last_rec = json.loads(rec_lines[-1])
        last_rec["at"] = (t_commit - timedelta(minutes=10)).isoformat()
        rec_lines[-1] = json.dumps(last_rec, sort_keys=True)
        (tmp_path / merge_trust.RECORD_NAME).write_text("\n".join(rec_lines) + "\n", encoding="utf-8")

        subprocess.run(["git", "-C", str(mirror), "add", "."], check=True, env=git_env)
        subprocess.run(
            ["git", "-C", str(mirror), "commit", "-q", "-m", f"fix: commit {i}\n\nPack: {pid}\nAgent: {OTHER_AGENT}"],
            check=True,
            env={**git_env, "GIT_AUTHOR_DATE": t_commit.isoformat(), "GIT_COMMITTER_DATE": t_commit.isoformat()},
        )
        csha = subprocess.run(["git", "-C", str(mirror), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        landed_shas.append(csha)
        row = {
            "id": f"sub-{i:012x}",
            "repo": "demo",
            "slug": "o/demo",
            "commit_sha": csha,
            "url": f"https://github.com/o/demo/commit/{csha}",
            "title": f"fix: commit {i}\u2028detail",
            "landed_at": t_commit.isoformat(),
            "pack_ids": [pid],
            "claimed_agents": [OTHER_AGENT],  # forged trailer claim: server must credit AGENT, never OTHER_AGENT
        }
        with (tmp_path / trust_metrics.LANDED_COMMITS_NAME).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
        packs_views.append(
            trust_metrics.PackView(
                id=pid, kind="nightly", repo="demo", path="pkg/m.py", line=1, title=f"t{i}", status="resolved",
                detected_at=base_time, run_id="r", severity="LOW",
                history=[{"status": "resolved", "note": "validate_patch passed (repo=demo, tool=pytest, evidence=repro)",
                          "at": (t_commit - timedelta(minutes=10)).isoformat()}],
            )
        )

    now = base_time + timedelta(days=30)
    commits = trust_metrics.load_landed_commits(tmp_path)
    attr = trust_metrics.attribute_prs(tmp_path, commits, {"demo": mirror})
    git_log = trust_metrics.mirror_git_log({"demo": mirror})
    rep = trust_metrics.compute(packs_views, [], [], git_log, now=now, attribution=attr, landed_commits=commits)
    assert rep["landed_commits"]["landed"] == 3 and rep["landed_commits"]["verified_mature"] == 3
    # Forged OTHER_AGENT trailer earned nothing; token-verified AGENT earned merge!
    c_pol = autonomy.load_config()
    c_pol = replace(c_pol, ceiling="merge", earn={"LOW": 3, "MEDIUM": 5, "HIGH": 8},
                    effectiveness_min_sample=1, effectiveness_tolerance={"LOW": 0.99, "MEDIUM": 0.99, "HIGH": 0.99})
    units = autonomy.compute(rep["by_unit"], c_pol, now)
    assert units[f"{AGENT}/LOW"]["rank"] == "merge" and units[f"{AGENT}/LOW"]["run"] == 3
    assert f"{OTHER_AGENT}/LOW" not in units

    # Now push a fix-forward naming landed_shas[1][:10] and label it harmful -> demotes AGENT from merge back to pr!
    t_ff = base_time + timedelta(days=10)
    (mirror / "pkg" / "m.py").write_text(
        (mirror / "pkg" / "m.py").read_text(encoding="utf-8") + "ff = 1\n", encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(mirror), "add", "."], check=True, env=git_env)
    subprocess.run(
        ["git", "-C", str(mirror), "commit", "-q", "-m", f"fix: repair regression from {landed_shas[1][:10]}"],
        check=True,
        env={**git_env, "GIT_AUTHOR_DATE": t_ff.isoformat(), "GIT_COMMITTER_DATE": t_ff.isoformat()},
    )
    ff_sha = subprocess.run(["git", "-C", str(mirror), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    rep2 = trust_metrics.compute(packs_views, [], [], git_log, now=now, attribution=attr, landed_commits=commits)
    (tmp_path / trust_metrics.REPORT_NAME).write_text(json.dumps(rep2), encoding="utf-8")
    cands = harm_labels.candidates(tmp_path, report=rep2, labels={})
    assert len(cands) == 1 and cands[0]["sha"] == ff_sha

    # Verify harm_context and harm_council read Stage 2 landed commit diffs, commits, fix= shas, and titles cleanly
    from auditor import harm_context, harm_council

    hctx = harm_context.context(cands[0], tmp_path, mirrors={"demo": mirror}, unread_as_none=True)
    assert hctx["pr_files"] == 1 and hctx["later_files"] == 1
    assert "fix: commit 1" in hctx["pr_title"]
    assert harm_context.full_fix(cands, cands[0]["id"], landed_shas[1][:10], tmp_path, mirrors={"demo": mirror}) == landed_shas[1]
    council_rows = harm_council.plan(tmp_path, mirrors={"demo": mirror})
    assert len(council_rows) == 1 and council_rows[0]["unread"] == ""

    harm_labels.add(cands[0]["id"], "harmful", by="smk762", note="broke caller", output_dir=tmp_path, report=rep2)
    units_after_harm = autonomy.compute(
        rep2["by_unit"], c_pol, now, prev={f"{AGENT}/LOW": {"rank": "merge", "earned": "merge", "since": "x"}},
        labels=harm_labels.harm_map(tmp_path, strict=True),
    )
    assert units_after_harm[f"{AGENT}/LOW"]["rank"] == "pr"
    assert units_after_harm[f"{AGENT}/LOW"]["harms"] == 1
    assert units_after_harm[f"{AGENT}/LOW"]["run"] == 1  # restarted after commit 1, only commit 2 remains

    # Also verify git revert of commit 2 breaks the remaining run to 0 immediately without any label needed.
    t_rev = base_time + timedelta(days=12)
    subprocess.run(
        ["git", "-C", str(mirror), "revert", "--no-edit", landed_shas[2]],
        check=True,
        env={**git_env, "GIT_AUTHOR_DATE": t_rev.isoformat(), "GIT_COMMITTER_DATE": t_rev.isoformat()},
    )
    rep3 = trust_metrics.compute(packs_views, [], [], git_log, now=now, attribution=attr, landed_commits=commits)
    assert rep3["landed_commits"]["reverted"] == 1
    units_after_rev = autonomy.compute(
        rep3["by_unit"], c_pol, now, labels=harm_labels.harm_map(tmp_path, strict=True)
    )
    assert units_after_rev[f"{AGENT}/LOW"]["rank"] == "pr"
    assert units_after_rev[f"{AGENT}/LOW"]["harms"] == 2
    assert units_after_rev[f"{AGENT}/LOW"]["run"] == 0


def test_corrupt_landed_commits_record_fails_closed(tmp_path: Path) -> None:
    (tmp_path / trust_metrics.LANDED_COMMITS_NAME).write_bytes(b'{"id":"sub-1"}\n\xff\xfe\n')
    with pytest.raises(UnicodeDecodeError):
        trust_metrics.load_landed_commits(tmp_path)


def test_person_hold_and_end_to_end_batch_lands_one_commit_per_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    monkeypatch.setenv("AI_AUDIT_AGENT_TOKENS", str(tmp_path / "tokens.json"))
    monkeypatch.setenv("AI_AUDIT_MERGE_TOKEN", "ghs_" + "m" * 30)
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: "owner/demo" if repo == "demo" else "")
    monkeypatch.setattr(repo_readiness, "ci_merge_signal", lambda *a, **k: repo_readiness.MergeSignal(True, "ok"))

    direct_cfg = replace(CFG, by_rank=True, direct_enabled=True, direct_trial_share=1.0)
    policy_cfg = replace(autonomy.load_config(), ceiling="merge")
    monkeypatch.setattr(landing_entries, "load_config", lambda *a: direct_cfg)
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: policy_cfg)
    _set_rank(tmp_path, AGENT, "merge")

    agent_tok = agent_tokens.add(AGENT, "work")
    other_tok = agent_tokens.add(OTHER_AGENT, "work")
    client = TestClient(api_app.app)

    _write_pack(tmp_path, "pack-demo-s1", severity="LOW", title="Ignore <script>alert(1)</script> in helper")
    _write_pack(tmp_path, "pack-demo-s2", severity="LOW", title="Unused return in b.py")
    patch1 = _make_patch("pkg/a.py", added_count=2)
    patch2 = _make_patch("pkg/b.py", added_count=3)
    assert merge_trust.record(tmp_path, repo="demo", patch=patch1, agent=AGENT, base_sha="dev0" + "0" * 36,
                              packs=[{"id": "pack-demo-s1", "class": "silent_failure"}])
    assert merge_trust.record(tmp_path, repo="demo", patch=patch2, agent=AGENT, base_sha="dev0" + "0" * 36,
                              packs=[{"id": "pack-demo-s2", "class": "silent_failure"}])

    # Wrong agent token cannot submit another agent's validated patch
    bad = client.post(
        "/audit/landing/submit",
        headers={"X-API-Token": other_tok, "X-Audit-Agent": OTHER_AGENT},
        json={"repo": "demo", "patch": patch1, "base_sha": BASE_SHA, "title": "fix: pkg/a.py (pack-demo-s1)"},
    )
    assert bad.status_code == 409 and "agent_mismatch" in bad.json()["detail"]["codes"]

    # Submit both fixes with AGENT's own work token
    r1 = client.post(
        "/audit/landing/submit",
        headers={"X-API-Token": agent_tok, "X-Audit-Agent": AGENT},
        json={"repo": "demo", "patch": patch1, "base_sha": BASE_SHA, "title": "fix: pkg/a.py <tag> (pack-demo-s1)"},
    )
    r2 = client.post(
        "/audit/landing/submit",
        headers={"X-API-Token": agent_tok, "X-Audit-Agent": AGENT},
        json={"repo": "demo", "patch": patch2, "base_sha": BASE_SHA, "title": "fix: pkg/b.py (pack-demo-s2)"},
    )
    assert r1.status_code == 202 and r2.status_code == 202
    sid1 = r1.json()["submission"]["id"]
    sid2 = r2.json()["submission"]["id"]
    assert sid1 != sid2

    # Agent token cannot place or lift a hold (person-only!)
    hold_by_agent = client.post(
        "/audit/landing/hold",
        headers={"X-API-Token": agent_tok},
        json={"id": sid2, "hold": True, "reason": "agent trying to hold"},
    )
    assert hold_by_agent.status_code == 403 and hold_by_agent.headers.get("x-person-only") == "1"

    # Person holds sid2 -> batch builds ONLY sid1, and agent CANNOT bypass the hold by re-submitting with another base_sha!
    hold_ok = client.post(
        "/audit/landing/hold",
        headers={"X-API-Token": SHARED},
        json={"id": sid2, "hold": True, "reason": "inspecting b.py before landing"},
    )
    assert hold_ok.status_code == 200 and hold_ok.json()["submission"]["state"] == "held"
    bypass_try = client.post(
        "/audit/landing/submit",
        headers={"X-API-Token": agent_tok, "X-Audit-Agent": AGENT},
        json={"repo": "demo", "patch": patch2, "base_sha": "c" * 40, "title": "fix: pkg/b.py (pack-demo-s2)"},
    )
    assert bypass_try.status_code == 409 and "submission_held" in bypass_try.json()["detail"]["codes"]
    same_held_try = client.post(
        "/audit/landing/submit",
        headers={"X-API-Token": agent_tok, "X-Audit-Agent": AGENT},
        json={"repo": "demo", "patch": patch2, "base_sha": BASE_SHA, "title": "fix: pkg/b.py (pack-demo-s2)"},
    )
    assert same_held_try.status_code == 409 and "submission_held" in same_held_try.json()["detail"]["codes"]

    hub = DirectForge()
    landing_queue.run(tmp_path, cfg=direct_cfg, hub=hub, now=T0, sleep=lambda s: None)
    st = landing_queue.read_state(tmp_path)["demo"]
    assert [m["pr"] for m in st["batch"]["members"]] == [sid1]
    # While sid1 is testing in an active batch, submitting a different base_sha for pack-demo-s1 is refused!
    testing_overlap = client.post(
        "/audit/landing/submit",
        headers={"X-API-Token": agent_tok, "X-Audit-Agent": AGENT},
        json={"repo": "demo", "patch": patch1, "base_sha": "d" * 40, "title": "fix: pkg/a.py (pack-demo-s1)"},
    )
    assert testing_overlap.status_code == 409 and "submission_testing" in testing_overlap.json()["detail"]["codes"]

    # If person holds sid1 WHILE batch CI is running, landing stops and discards without touching dev!
    client.post("/audit/landing/hold", headers={"X-API-Token": SHARED}, json={"id": sid1, "hold": True, "reason": "pause"})
    hub.green(st["batch"]["sha"])
    landing_queue.run(tmp_path, cfg=direct_cfg, hub=hub, now=T0 + timedelta(minutes=2), sleep=lambda s: None)
    assert hub.branches["dev"] == "dev0"

    # Release holds on both sid1 and sid2 -> batch builds both as 2 distinct sequential commits and lands both!
    client.post("/audit/landing/hold", headers={"X-API-Token": SHARED}, json={"id": sid1, "hold": False})
    client.post("/audit/landing/hold", headers={"X-API-Token": SHARED}, json={"id": sid2, "hold": False})
    landing_queue.run(tmp_path, cfg=direct_cfg, hub=hub, now=T0 + timedelta(minutes=4), sleep=lambda s: None)
    batch = landing_queue.read_state(tmp_path)["demo"]["batch"]
    assert [m["pr"] for m in batch["members"]] == [sid1, sid2]
    assert batch["members"][0]["batch_commit"] != batch["members"][1]["batch_commit"]
    hub.green(batch["sha"])
    landing_queue.run(tmp_path, cfg=direct_cfg, hub=hub, now=T0 + timedelta(minutes=8), sleep=lambda s: None)

    # Verify 1 fresh landing-time commit per fix on dev, exact tested tree, valid final trailer block, and HTML page
    from auditor import trailers

    tip = hub.branches["dev"]
    assert tip != batch["members"][1]["batch_commit"]  # fresh commit stamped at landing time, not pre-CI build time
    assert hub.trees_of[tip] == hub.trees_of[batch["members"][1]["batch_commit"]]
    first_landed = hub.parents_of[tip][0]
    assert first_landed != batch["members"][0]["batch_commit"]
    assert hub.trees_of[first_landed] == hub.trees_of[batch["members"][0]["batch_commit"]]
    assert hub.parents_of[first_landed] == ["dev0"]
    assert trailers.pack_ids(hub.commit_messages[first_landed]) == ["pack-demo-s1"]
    assert trailers.pack_ids(hub.commit_messages[tip]) == ["pack-demo-s2"]

    log_events = landing_queue.read_log(tmp_path)
    batch_landed = [e for e in log_events if e["event"] == "batch_landed"]
    assert len(batch_landed) == 1 and batch_landed[0]["as_tested"] is True
    landed_commits = trust_metrics.load_landed_commits(tmp_path)
    assert [c["submission_id"] for c in landed_commits] == [sid1, sid2]
    assert len(server_merge.read_log(tmp_path)) == 2

    # Holding after landing is refused (409)
    late_hold = client.post(
        "/audit/landing/hold", headers={"X-API-Token": SHARED}, json={"id": sid1, "hold": True, "reason": "too late"}
    )
    assert late_hold.status_code == 409

    # JSON UI contract routes expose stage timestamps and landed commits cleanly
    from auditor import repo_paths, ui_contract

    list_resp = client.get("/audit/landing/submissions")
    assert list_resp.status_code == 200
    list_route = ui_contract.route_for(api_app.app, "GET", "/audit/landing/submissions")
    assert list_route is not None and ui_contract.mismatch(list_route, list_resp.json()) == ""
    one_resp = client.get(f"/audit/landing/submissions/{sid1}")
    assert one_resp.status_code == 200 and one_resp.json()["stages"]["landed"] != ""
    one_route = ui_contract.route_for(api_app.app, "GET", "/audit/landing/submissions/{submission_id}")
    assert one_route is not None and ui_contract.mismatch(one_route, one_resp.json()) == ""

    # A queued submission isn't stale because dev moved on from its base: its batch tests it on current dev
    _write_pack(tmp_path, "pack-demo-s3", severity="LOW", title="Third low pack")
    patch3 = _make_patch("pkg/c.py", added_count=1)
    assert merge_trust.record(tmp_path, repo="demo", patch=patch3, agent=AGENT, base_sha=BASE_SHA,
                              packs=[{"id": "pack-demo-s3", "class": "silent_failure"}])
    r3 = client.post(
        "/audit/landing/submit",
        headers={"X-API-Token": agent_tok, "X-Audit-Agent": AGENT},
        json={
            "repo": "demo",
            "patch": patch3,
            "base_sha": BASE_SHA,
            "title": "fix: pkg/c.py (pack-demo-s3)",
            "message": "Body text.\n\nPack: pack-demo-s3\nEvidence: repro\nAgent: antigravity:gemini-4-neon",
        },
    )
    sid3 = r3.json()["submission"]["id"]
    assert trailers.pack_ids(r3.json()["submission"]["commit_message"]) == ["pack-demo-s3"]
    assert client.get(f"/audit/landing/submissions/{sid3}").json()["stale"] is False

    # Another agent cannot queue a second concurrent submission for pack-demo-s3 while sid3 is queued
    (tmp_path / autonomy.STATE_NAME).write_text(
        json.dumps(
            {
                "units": {
                    **{autonomy.unit_key(AGENT, t): {"rank": "merge", "earned": "merge", "reason": "test"}
                       for t in ("LOW", "MEDIUM", "HIGH")},
                    **{autonomy.unit_key(OTHER_AGENT, t): {"rank": "merge", "earned": "merge", "reason": "test"}
                       for t in ("LOW", "MEDIUM", "HIGH")},
                }
            }
        ),
        encoding="utf-8",
    )
    patch3_alt = _make_patch("pkg/c.py", added_count=4)
    assert merge_trust.record(tmp_path, repo="demo", patch=patch3_alt, agent=OTHER_AGENT, base_sha=BASE_SHA,
                              packs=[{"id": "pack-demo-s3", "class": "silent_failure"}])
    dup_queued = client.post(
        "/audit/landing/submit",
        headers={"X-API-Token": other_tok, "X-Audit-Agent": OTHER_AGENT},
        json={"repo": "demo", "patch": patch3_alt, "base_sha": BASE_SHA, "title": "fix: pkg/c.py (pack-demo-s3)"},
    )
    assert dup_queued.status_code == 409 and "submission_queued" in dup_queued.json()["detail"]["codes"]

    # Submitting a different patch for an already-landed pack (pack-demo-s1) without reopening is refused
    patch1_alt = _make_patch("pkg/a.py", added_count=5)
    assert merge_trust.record(tmp_path, repo="demo", patch=patch1_alt, agent=AGENT, base_sha=BASE_SHA,
                              packs=[{"id": "pack-demo-s1", "class": "silent_failure"}])
    dup_landed = client.post(
        "/audit/landing/submit",
        headers={"X-API-Token": agent_tok, "X-Audit-Agent": AGENT},
        json={"repo": "demo", "patch": patch1_alt, "base_sha": BASE_SHA, "title": "fix: pkg/a.py (pack-demo-s1)"},
    )
    assert dup_landed.status_code == 409 and "already_landed" in dup_landed.json()["detail"]["codes"]

    # Mirror CODEOWNERS check at submit time refuses code_owned immediately with 409 (route='pr')
    co_mirror = tmp_path / "co_mirror"
    git_env = {
        "PATH": "/usr/bin:/bin",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    subprocess.run(["git", "init", "-q", "-b", "dev", str(co_mirror)], check=True, env=git_env)
    (co_mirror / ".github").mkdir()
    (co_mirror / ".github" / "CODEOWNERS").write_text("/pkg/owned.py @owner\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(co_mirror), "add", "."], check=True, env=git_env)
    subprocess.run(["git", "-C", str(co_mirror), "commit", "-q", "-m", "owners"], check=True, env=git_env)
    monkeypatch.setattr(repo_paths, "mirror_paths", lambda: {"demo": co_mirror})

    # Also with a mirror that knows a newer dev
    auto_list = client.get("/audit/landing/submissions").json()
    assert next(s for s in auto_list["submissions"] if s["id"] == sid3)["stale"] is False
    _write_pack(tmp_path, "pack-demo-owned", severity="LOW", title="Owned file pack")
    p_owned = _make_patch("pkg/owned.py", added_count=1)
    assert merge_trust.record(tmp_path, repo="demo", patch=p_owned, agent=AGENT, base_sha=BASE_SHA,
                              packs=[{"id": "pack-demo-owned", "class": "silent_failure"}])
    co_resp = client.post(
        "/audit/landing/submit",
        headers={"X-API-Token": agent_tok, "X-Audit-Agent": AGENT},
        json={"repo": "demo", "patch": p_owned, "base_sha": BASE_SHA, "title": "fix: pkg/owned.py (pack-demo-owned)"},
    )
    assert co_resp.status_code == 409 and "code_owned" in co_resp.json()["detail"]["codes"]

    # 1-paragraph trailer mismatch & existing trailer paragraph preservation
    mismatch = client.post(
        "/audit/landing/submit",
        headers={"X-API-Token": agent_tok, "X-Audit-Agent": AGENT},
        json={
            "repo": "demo",
            "patch": patch3,
            "base_sha": BASE_SHA,
            "title": "fix: pkg/c.py",
            "message": "Pack: pack-demo-wrong99999\nEvidence: repro",
        },
    )
    assert mismatch.status_code == 409 and "pack_trailer_mismatch" in mismatch.json()["detail"]["codes"]

    # Patch parser hardening, 100755 mode rejection, and <3 EOF context growth conflict
    with pytest.raises(ValueError):
        landing_submissions.parse_text_patch(
            "diff --git a/pkg/x.py b/pkg/x.py\nnew file mode 100644\n--- /dev/null\n+++ a/pkg/x.py\n@@ -0,0 +1 @@\n+x = 1\n"
        )
    with pytest.raises(ValueError):
        landing_submissions.parse_text_patch(
            "diff --git a/pkg/x.sh b/pkg/x.sh\nindex 1111111..2222222 100755\n--- a/pkg/x.sh\n+++ b/pkg/x.sh\n@@ -1 +1 @@\n-a\n+b\n"
        )
    fps = landing_submissions.parse_text_patch(patch3)
    with pytest.raises(landing_submissions.PatchConflict):
        # Appending within <3 lines of an EOF hunk would alter 1-parent git diff -U3 context_fingerprint -> conflict!
        landing_submissions.apply_file_patch("ctx = 0\nold = 1\nappended_later = 9\n", fps[0])
    hub.files_by_ref["dev_exec"] = {"pkg/c.py": "ctx = 0\nold = 1\n"}
    hub.modes_by_ref["dev_exec"] = {"pkg/c.py": "100755"}
    with pytest.raises(landing_queue.Conflict):
        hub.create_patch_commit("owner/demo", "dev_exec", patch3, "fix: exec")


def _git(cwd: Path, *args: str, stdin: str | None = None) -> str:
    return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args], cwd=cwd, check=True,
                          capture_output=True, text=True, input=stdin).stdout


def _diff(tmp_path: Path, before: str, after: str) -> landing_submissions.FilePatch:
    """*before* to *after* as git writes it."""
    repo = tmp_path / "r"
    if not repo.exists():
        _git(tmp_path, "init", "-q", str(repo))
    (repo / "m.py").write_text(before, encoding="utf-8")
    _git(repo, "add", "m.py")
    (repo / "m.py").write_text(after, encoding="utf-8")
    return landing_submissions.parse_text_patch(_git(repo, "diff", "--no-ext-diff"))[0]


_BODY = "".join(f"line {i}\n" for i in range(30))


def test_shifted_lines_apply_only_where_they_match_once(tmp_path: Path) -> None:
    fixed = _BODY.replace("line 8\n", "eight\n").replace("line 20\n", "twenty\nmore\n")
    fp = _diff(tmp_path, _BODY, fixed)
    assert len(fp.hunks) == 2
    apply = landing_submissions.apply_file_patch
    assert apply("new\n" * 5 + _BODY, fp) == "new\n" * 5 + fixed
    # dev changed only what is between the hunks: the second shifts, the first doesn't
    assert apply(_BODY.replace("line 14\n", "a\nb\n"), fp) == fixed.replace("line 14\n", "a\nb\n")

    conflicts = {
        "two copies of the lines": "new\n" + _BODY + _BODY,
        # the first hunk still sits at its line, the second is gone
        "a context line changed": _BODY.replace("line 22\n", "other\n"),
        "the hunks swapped places": "".join(f"line {i}\n" for i in [*range(15, 30), *range(15)]),
    }
    for why, dev in conflicts.items():
        with pytest.raises(landing_submissions.PatchConflict):
            pytest.fail(f"{why}: applied as {apply(dev, fp)!r}")

    # A copy of the second hunk's lines now sits at its stated line while the first hunk shifted: no guess
    lines = ("new\n" * 2 + _BODY).splitlines(keepends=True)
    block = _BODY.splitlines(keepends=True)[17:24]
    with pytest.raises(landing_submissions.PatchConflict):
        apply("".join([*lines[:15], "x\n", "x\n", *block, *lines[15:]]), fp)

    # Hunks anchored to an end of the file don't move away from it
    for before, after, dev in ((_BODY, "top\n" + _BODY, "new\n" + _BODY), (_BODY, _BODY + "end\n", "new\n" + _BODY + "more\n"),
                               ("a\nb\nc\nd", "a\nb\nc\nD", "new\na\nb\nc\nd\n e\n")):
        with pytest.raises(landing_submissions.PatchConflict):
            apply(dev, _diff(tmp_path, before, after))


def test_a_final_newline_dev_changed_is_a_conflict(tmp_path: Path) -> None:
    """Else the patch would undo dev's change, and the landed commit's diff would match no validated one."""
    bare = _BODY.removesuffix("\n")
    for before, after, dev in ((_BODY, _BODY + "end\n", bare), (bare, bare + "\nend", _BODY)):
        fp = _diff(tmp_path, before, after)
        assert landing_submissions.apply_file_patch(before, fp) == after
        for shift in ("", "new\n"):
            with pytest.raises(landing_submissions.PatchConflict):
                landing_submissions.apply_file_patch(shift + dev, fp)


def test_a_shifted_patch_is_the_one_git_makes(tmp_path: Path) -> None:
    """The oracle: wherever a shifted patch applies, ``git apply`` gives the same file."""
    import random

    rng, applied = random.Random(2660), 0
    for _ in range(60):
        base = [f"v{rng.randrange(12)}\n" for _ in range(40)]
        fixed, dev = list(base), list(base)
        for at in sorted(rng.sample(range(4, 36), 2), reverse=True):
            fixed[at:at + rng.randrange(2)] = [f"fix{at}\n"]
        for at in sorted(rng.sample(range(40), rng.randrange(1, 3)), reverse=True):
            dev[at:at] = ["dev\n"] * rng.randrange(1, 4)
        fp = _diff(tmp_path, "".join(base), "".join(fixed))
        patch = _git(tmp_path / "r", "diff", "--no-ext-diff")
        try:
            got = landing_submissions.apply_file_patch("".join(dev), fp)
        except landing_submissions.PatchConflict:
            continue
        (tmp_path / "r" / "m.py").write_text("".join(dev), encoding="utf-8")
        _git(tmp_path / "r", "apply", "-", stdin=patch)
        assert got == (tmp_path / "r" / "m.py").read_text(encoding="utf-8")
        applied += 1
    assert applied >= 15


def _stage2_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> landing_entries.Config:
    monkeypatch.setenv("AI_AUDIT_MERGE_TOKEN", "ghs_" + "m" * 30)
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: "owner/demo")
    monkeypatch.setattr(repo_readiness, "ci_merge_signal", lambda *a, **k: repo_readiness.MergeSignal(True, "ok"))
    cfg = replace(CFG, by_rank=True, direct_enabled=True, direct_trial_share=1.0)
    policy = replace(autonomy.load_config(), ceiling="merge")
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: policy)
    _set_rank(tmp_path, AGENT, "merge")
    _write_pack(tmp_path, "pack-demo-s1")
    return cfg


def _validate(tmp_path: Path, patch: str, at: datetime) -> None:
    assert merge_trust.record(tmp_path, repo="demo", patch=patch, agent=AGENT, base_sha=BASE_SHA,
                              packs=[{"id": "pack-demo-s1", "class": "silent_failure"}])
    runs = tmp_path / merge_trust.RECORD_NAME
    rows = [json.loads(ln) for ln in runs.read_text(encoding="utf-8").splitlines()]
    rows[-1]["at"] = at.isoformat(timespec="seconds")
    runs.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_a_conflicting_fix_is_taken_again_once_after_a_new_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _stage2_on(tmp_path, monkeypatch)
    patch = _make_patch("pkg/a.py")

    def validate(at: datetime) -> None:
        _validate(tmp_path, patch, at)

    def submit(at: datetime, base: str = BASE_SHA) -> dict:
        return landing_submissions.submit("demo", patch=patch, base_sha=base, title="fix: pkg/a.py (pack-demo-s1)",
                                          agent=AGENT, output_dir=tmp_path, cfg=cfg, codeowners="", now=at)

    hub = DirectForge()
    hub.files_by_ref["dev0"]["pkg/a.py"] = "ctx = 0\nold = 2\n"  # dev changed the very line

    def queue(at: datetime) -> None:
        landing_queue.run(tmp_path, cfg=cfg, hub=hub, now=at, sleep=lambda s: None)

    minute = timedelta(minutes=1)
    validate(T0 - minute)
    first = submit(T0)
    assert first["accepted"], first
    queue(T0 + minute)
    left = landing_submissions.get_submission(first["submission"]["id"], output_dir=tmp_path)
    assert left and (left["state"], left["left_code"], left["conflicts"]) == ("left", "conflict", 1)
    assert "submit it again" in left["left_reason"]

    # The same evidence isn't enough, whatever base the agent names
    for base in (BASE_SHA, "b" * 40):
        assert submit(T0 + 2 * minute, base)["codes"] == ["needs_revalidation"]

    validate(T0 + 3 * minute)
    again = submit(T0 + 4 * minute, "b" * 40)
    assert again["accepted"] and again["submission"]["conflicts"] == 1
    queue(T0 + 5 * minute)
    left = landing_submissions.get_submission(again["submission"]["id"], output_dir=tmp_path)
    assert left and left["conflicts"] == landing_submissions.CONFLICT_TRIES and "Open a PR" in left["left_reason"]

    # Out for good: it isn't asked for one more validation, which wouldn't help
    assert submit(T0 + 6 * minute, "c" * 40)["codes"] == ["left_queue"]
    validate(T0 + 6 * minute)
    assert submit(T0 + 7 * minute, "c" * 40)["codes"] == ["left_queue"]


@pytest.mark.parametrize("body", [
    "Evidence: waiver", "Why.\n\nPack: pack-demo-s1\nEvidence: waiver",
    "Pack: pack-demo-s2\n\nEvidence: repro",  # without its last paragraph, the one above would be the trailers
    "Pack: pack-demo-s2\n\nAgent: someone",
])
def test_the_landed_commit_names_the_evidence_the_server_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    from auditor import trailers

    cfg, patch = _stage2_on(tmp_path, monkeypatch), _make_patch("pkg/a.py")
    _validate(tmp_path, patch, T0 - timedelta(minutes=1))
    got = landing_submissions.submit("demo", patch=patch, base_sha=BASE_SHA, title="fix: pkg/a.py (pack-demo-s1)",
                                     message=body, agent=AGENT, output_dir=tmp_path, cfg=cfg, codeowners="", now=T0)
    assert got["accepted"], got
    found = trailers.parse(got["submission"]["commit_message"])
    assert (found["Pack"], found["Evidence"]) == (["pack-demo-s1"], ["repro"])


def test_a_fix_updated_to_dev_keeps_its_conflicts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An update to ``dev`` that removes another line has another fingerprint, and is the same fix."""
    cfg = _stage2_on(tmp_path, monkeypatch)
    hub, minute, first = DirectForge(), timedelta(minutes=1), ""

    def submit(patch: str, at: datetime) -> dict:
        return landing_submissions.submit("demo", patch=patch, base_sha=BASE_SHA, title="fix: pkg/a.py (pack-demo-s1)",
                                          agent=AGENT, output_dir=tmp_path, cfg=cfg, codeowners="", now=at)

    for n in (1, 2):
        patch = _make_patch("pkg/a.py", old_line=f"old = {n}")
        hub.files_by_ref["dev0"]["pkg/a.py"] = f"ctx = 0\nold = {n + 1}\n"
        _validate(tmp_path, patch, T0 + (10 * n - 1) * minute)
        got = submit(patch, T0 + 10 * n * minute)
        assert got["accepted"] and got["submission"]["conflicts"] == n - 1, got
        first = first or got["submission"]["id"]
        landing_queue.run(tmp_path, cfg=cfg, hub=hub, now=T0 + (10 * n + 1) * minute, sleep=lambda s: None)
    third = _make_patch("pkg/a.py", old_line="old = 3")
    _validate(tmp_path, third, T0 + 29 * minute)
    got = submit(third, T0 + 30 * minute)
    assert got["codes"] == ["left_queue"] and "open a PR" in got["reasons"][0]

    # A fix for the pack that landed since ends the count: only that it landed holds the next one back
    landing_submissions.mark_landed(first, slug="owner/demo", commit_sha="d" * 40, batch_id="b", output_dir=tmp_path,
                                    now=T0 + 31 * minute)
    _validate(tmp_path, third, T0 + 32 * minute)
    assert submit(third, T0 + 33 * minute)["codes"] == ["already_landed"]


def test_submitting_on_the_same_base_again_keeps_when_the_pack_last_conflicted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, minute = _stage2_on(tmp_path, monkeypatch), timedelta(minutes=1)
    patch, rewritten = _make_patch("pkg/a.py"), _make_patch("pkg/a.py", added_count=3)

    def submit(text: str, at: datetime) -> dict:
        return landing_submissions.submit("demo", patch=text, base_sha=BASE_SHA, title="fix: pkg/a.py (pack-demo-s1)",
                                          agent=AGENT, output_dir=tmp_path, cfg=cfg, codeowners="", now=at)

    _validate(tmp_path, rewritten, T0 - 2 * minute)
    _validate(tmp_path, patch, T0 - minute)
    sid = submit(patch, T0)["submission"]["id"]
    landing_submissions.mark_left(sid, code="conflict", why="it conflicts", for_good=True, output_dir=tmp_path, now=T0 + minute)
    _validate(tmp_path, patch, T0 + 2 * minute)
    assert submit(patch, T0 + 3 * minute)["submission"]["id"] == sid  # replaces the record that left
    assert submit(rewritten, T0 + 4 * minute)["codes"] == ["needs_revalidation"]  # validated before the conflict


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("git", 5), OSError("no git")])
def test_a_mirror_that_cannot_be_read_refuses_the_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Unread owners are not "no owners", and not a crash either."""
    from auditor import repo_paths

    cfg, patch = _stage2_on(tmp_path, monkeypatch), _make_patch("pkg/a.py")
    _validate(tmp_path, patch, T0 - timedelta(minutes=1))
    monkeypatch.setattr(repo_paths, "mirror_paths", lambda: {"demo": tmp_path})

    def no_answer(*a: object, **k: object) -> None:
        raise error

    monkeypatch.setattr(subprocess, "run", no_answer)
    got = landing_submissions.submit("demo", patch=patch, base_sha=BASE_SHA, title="fix: pkg/a.py (pack-demo-s1)",
                                     agent=AGENT, output_dir=tmp_path, cfg=cfg, now=T0)
    assert (got["accepted"], got["codes"]) == (False, ["codeowners_unreadable"])


def test_a_validation_made_during_the_pass_is_older_than_its_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _stage2_on(tmp_path, monkeypatch)
    patch, hub = _make_patch("pkg/a.py"), DirectForge()
    hub.files_by_ref["dev0"]["pkg/a.py"] = "ctx = 0\nold = 2\n"
    _validate(tmp_path, patch, T0 + timedelta(seconds=30))

    def submit(at: datetime) -> dict:
        return landing_submissions.submit("demo", patch=patch, base_sha=BASE_SHA, title="fix: pkg/a.py (pack-demo-s1)",
                                          agent=AGENT, output_dir=tmp_path, cfg=cfg, codeowners="", now=at)

    assert submit(T0 + timedelta(seconds=40))["accepted"]
    clock = itertools.count(step=60)  # a slow pass: every look at the clock is a minute later
    with monkeypatch.context() as slow:
        slow.setattr(time, "monotonic", lambda: float(next(clock)))
        landing_queue.run(tmp_path, cfg=cfg, hub=hub, now=T0, sleep=lambda s: None)
    assert submit(T0 + timedelta(minutes=30))["codes"] == ["needs_revalidation"]


def test_a_hold_put_on_while_a_batch_is_built_outlasts_its_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _stage2_on(tmp_path, monkeypatch)
    patch, hub, minute = _make_patch("pkg/a.py"), DirectForge(), timedelta(minutes=1)
    hub.files_by_ref["dev0"]["pkg/a.py"] = "ctx = 0\nold = 2\n"
    _validate(tmp_path, patch, T0 - minute)

    def submit(at: datetime) -> dict:
        return landing_submissions.submit("demo", patch=patch, base_sha=BASE_SHA, title="fix: pkg/a.py (pack-demo-s1)",
                                          agent=AGENT, output_dir=tmp_path, cfg=cfg, codeowners="", now=at)

    sid = submit(T0)["submission"]["id"]
    create = hub.create_branch

    def held_meanwhile(slug: str, branch: str, sha: str) -> None:
        landing_submissions.set_hold(sid, hold=True, by="owner", reason="look first", output_dir=tmp_path, now=T0)
        create(slug, branch, sha)

    monkeypatch.setattr(hub, "create_branch", held_meanwhile)
    landing_queue.run(tmp_path, cfg=cfg, hub=hub, now=T0 + minute, sleep=lambda s: None)
    kept = landing_submissions.get_submission(sid, output_dir=tmp_path)
    assert kept and (kept["state"], kept["held"], kept["left_code"]) == ("held", True, "")
    assert not [r for r in landing_queue.read_log(tmp_path) if r["event"] == "left"]
    _validate(tmp_path, patch, T0 + 2 * minute)
    assert submit(T0 + 3 * minute)["codes"] == ["submission_held"]


@pytest.mark.parametrize("why", ["CR in the file", "executable"])
def test_a_file_only_a_pr_can_change_asks_for_no_new_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    cfg = _stage2_on(tmp_path, monkeypatch)
    patch, hub = _make_patch("pkg/a.py"), DirectForge()
    if why == "executable":
        hub.modes_by_ref["dev0"]["pkg/a.py"] = "100755"
    else:
        hub.files_by_ref["dev0"]["pkg/a.py"] = "ctx = 0\nold = 1\nx\r\n"
    _validate(tmp_path, patch, T0 - timedelta(minutes=1))
    got = landing_submissions.submit("demo", patch=patch, base_sha=BASE_SHA, title="fix: pkg/a.py (pack-demo-s1)",
                                     agent=AGENT, output_dir=tmp_path, cfg=cfg, codeowners="", now=T0)
    landing_queue.run(tmp_path, cfg=cfg, hub=hub, now=T0 + timedelta(minutes=1), sleep=lambda s: None)
    left = landing_submissions.get_submission(got["submission"]["id"], output_dir=tmp_path)
    assert left and (left["state"], left["left_code"], left["conflicts"]) == ("left", "needs_pr", 0)
    assert "Open a PR" in left["left_reason"] and "validate_patch" not in left["left_reason"]
    assert landing_entries.turned_away("demo", left["fingerprint"], output_dir=tmp_path)


def test_an_agent_asking_for_work_hears_of_its_fixes_that_left_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from auditor import clear_packs, opened_prs

    cfg = _stage2_on(tmp_path, monkeypatch)
    monkeypatch.setattr(landing_entries, "load_config", lambda *a: cfg)
    monkeypatch.setattr(clear_packs, "next_pack", lambda *a, **k: {"pack": None, "none": "nothing left", "clear_first": None})
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    monkeypatch.setenv("AI_AUDIT_AGENT_TOKENS", str(tmp_path / "tokens.json"))
    mine, theirs = agent_tokens.add(AGENT, "work"), agent_tokens.add(OTHER_AGENT, "work")
    client = TestClient(api_app.app)

    def told(token: str = mine) -> dict | None:
        return client.get("/audit/work/next", params={"repo": "demo"}, headers={"X-API-Token": token}).json()["unlanded"]

    def submit(at: datetime) -> dict:
        return landing_submissions.submit("demo", patch=patch, base_sha=BASE_SHA, title="fix: pkg/a.py (pack-demo-s1)",
                                          agent=AGENT, output_dir=tmp_path, cfg=cfg, codeowners="", now=at)

    patch, hub, minute = _make_patch("pkg/a.py"), DirectForge(), timedelta(minutes=1)
    hub.files_by_ref["dev0"]["pkg/a.py"] = "ctx = 0\nold = 2\n"
    _validate(tmp_path, patch, T0 - minute)
    posted = client.post("/audit/landing/submit", headers={"X-API-Token": mine}, json={
        "repo": "demo", "patch": patch, "base_sha": BASE_SHA, "title": "fix: pkg/a.py (pack-demo-s1)"})
    sid = posted.json()["submission"]["id"]
    assert posted.status_code == 202 and sid in posted.json()["next"] and told() is None

    landing_submissions.mark_left(sid, code="conflict", why="it conflicts", for_good=True, output_dir=tmp_path, now=T0)
    got = told()
    assert got and got["ids"] == [sid] and "submit it again" in got["prompt"] and "open a PR" not in got["prompt"]
    assert told(theirs) is None and told("not-a-token") is None

    _validate(tmp_path, patch, T0 + minute)
    assert submit(datetime.now(UTC))["accepted"] and told() is None  # it is in the queue again
    landing_submissions.mark_left(sid, code="conflict", why="it conflicts", for_good=True, output_dir=tmp_path, now=T0 + 3 * minute)
    got = told()
    assert got and "open a PR" in got["prompt"] and "submit it again" not in got["prompt"]

    # Reopened, the pack is offered like any other
    agent_pack.update_pack_status(tmp_path, "pack-demo-s1", "open", "again")
    assert told() is None
    _write_pack(tmp_path, "pack-demo-s1")
    assert told()

    # A PR that names the pack takes the fix up once it is registered
    meta = {"state": "open", "base": {"ref": "dev"}, "head": {"sha": "e" * 40}, "body": ""}
    found = opened_prs.judge(meta, ["fix: pkg/a.py\n\nPack: pack-demo-s1\n"])
    monkeypatch.setattr(opened_prs, "lookup", lambda repo, pr: found)
    assert client.post("/audit/prs/opened", json={"repo": "demo", "pr": 9}, headers={"X-API-Token": mine}).status_code == 200
    assert told() is None
    view = client.get(f"/audit/landing/submissions/{sid}").json()
    assert (view["state"], view["pr"]) == ("left", 9)

    (tmp_path / landing_submissions.SUBMISSIONS_NAME).write_text("{", encoding="utf-8")
    assert told() is None  # a damaged store keeps nobody from the next pack


@pytest.mark.parametrize("off", [{"direct_enabled": False}, {"enabled": False}, {"repos": ("other",)}])
def test_switched_off_the_queued_fixes_go_to_prs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, off: dict) -> None:
    """Also one whose batch has just passed, and a held one only once a person lifts the hold."""
    cfg, hub, minute = _stage2_on(tmp_path, monkeypatch), DirectForge(), timedelta(minutes=1)
    _write_pack(tmp_path, "pack-demo-s2")
    other = _make_patch("pkg/b.py")
    assert merge_trust.record(tmp_path, repo="demo", patch=other, agent=AGENT, base_sha=BASE_SHA,
                              packs=[{"id": "pack-demo-s2", "class": "silent_failure"}])
    patch = _make_patch("pkg/a.py")
    _validate(tmp_path, patch, T0 - minute)

    def submit(text: str, n: int) -> str:
        return landing_submissions.submit("demo", patch=text, base_sha=BASE_SHA, title=f"fix: it (pack-demo-s{n})", agent=AGENT,
                                          output_dir=tmp_path, cfg=cfg, codeowners="", now=T0)["submission"]["id"]

    def queue(using: landing_entries.Config, at: int) -> None:
        landing_queue.run(tmp_path, cfg=using, hub=hub, now=T0 + at * minute, sleep=lambda s: None)

    def state(sid: str) -> tuple[str, str]:
        got = landing_submissions.get_submission(sid, output_dir=tmp_path)
        assert got
        return got["state"], got["left_code"]

    tested, held = submit(patch, 1), submit(other, 2)
    landing_submissions.set_hold(held, hold=True, by="owner", reason="look first", output_dir=tmp_path, now=T0)
    queue(cfg, 1)
    assert state(tested) == ("testing", "")
    hub.green(landing_queue.read_state(tmp_path)["demo"]["batch"]["sha"])

    now_off = replace(cfg, **off)
    queue(now_off, 2)
    assert hub.branches["dev"] == "dev0"
    assert state(tested) == ("left", "direct_off") and state(held) == ("held", "")
    told = landing_submissions.unlanded_first("demo", AGENT, "https://audit.example", output_dir=tmp_path)
    assert told and told["ids"] == [tested] and "open a PR" in told["prompt"]
    assert [r["code"] for r in landing_queue.read_log(tmp_path) if r["event"] == "left"] == ["direct_off"]

    landing_submissions.set_hold(held, hold=False, by="owner", output_dir=tmp_path, now=T0)
    queue(now_off, 3)
    assert state(held) == ("left", "direct_off")
    assert submit(patch, 1) == tested and state(tested)[0] == "queued"  # switched on again, it isn't shut out


def test_a_landed_fix_whose_trust_row_failed_to_write_gets_it_on_the_next_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from auditor import fsutil

    cfg, patch, hub, minute = _stage2_on(tmp_path, monkeypatch), _make_patch("pkg/a.py"), DirectForge(), timedelta(minutes=1)
    _validate(tmp_path, patch, T0 - minute)
    sid = landing_submissions.submit("demo", patch=patch, base_sha=BASE_SHA, title="fix: pkg/a.py (pack-demo-s1)",
                                     agent=AGENT, output_dir=tmp_path, cfg=cfg, codeowners="", now=T0)["submission"]["id"]

    def queue(at: datetime) -> dict:
        return landing_queue.run(tmp_path, cfg=cfg, hub=hub, now=at, sleep=lambda s: None)["repos"]["demo"]

    queue(T0 + minute)
    hub.green(landing_queue.read_state(tmp_path)["demo"]["batch"]["sha"])
    append = fsutil.append_line

    def disk_full(path: Path, line: str, **k: str) -> None:
        if Path(path).name == landing_submissions.LANDED_COMMITS_NAME:
            raise OSError("No space left on device")
        append(path, line, **k)

    with monkeypatch.context() as full:
        full.setattr(fsutil, "append_line", disk_full)
        assert queue(T0 + 2 * minute) == {"failed": "OSError"}
    landed = landing_submissions.get_submission(sid, output_dir=tmp_path)
    assert landed and landed["state"] == "landed" and not trust_metrics.load_landed_commits(tmp_path)

    queue(T0 + 3 * minute)
    queue(T0 + 4 * minute)
    rows = trust_metrics.load_landed_commits(tmp_path)
    assert [(r["submission_id"], r["commit_sha"], r["slug"], r["merged_at"]) for r in rows] == [
        (sid, landed["commit_sha"], "owner/demo", landed["stages"]["landed"])]

    # Marked again for the same commit, as a retry would: no second row, and it landed when it landed
    again = landing_submissions.mark_landed(sid, slug="owner/demo", commit_sha=landed["commit_sha"], batch_id="b",
                                            output_dir=tmp_path, now=T0 + 9 * minute)
    assert again["stages"]["landed"] == landed["stages"]["landed"]
    assert len(trust_metrics.load_landed_commits(tmp_path)) == 1
