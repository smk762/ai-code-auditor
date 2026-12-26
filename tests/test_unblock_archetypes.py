"""Tests for Sub-Issue #2264 (Epic #2259): PR Lifecycle Worker upgrades in auditor/unblock.py.

Covers:
1. ``plumber`` reverse-dependency priority boost (``blocks_count`` / ``blocks_prs``).
2. ``examiner`` ``test_missing`` state classification, draft handling, precedence, and instructions.
3. External ``review-bot`` oversight with strictly in-family commits (``requires_in_family_commit``,
   ``may_push_commits``, ``may_take``, and review instructions).
"""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from auditor import agent_tokens, audit_api, opened_prs, pack_loop, pr_intel, pr_labels, unblock
from tests.test_agent_pack import _client

SLUG = "acme/demo"
OTHER_SLUG = "acme/other"
OPUS = "claude-code:claude-opus-5.5"
HAIKU = "claude-code:claude-haiku-5.5"
NEON = "antigravity:gemini-4-neon"
GROK = "cursor:grok-4.7"
NOW = datetime(2026, 12, 26, 12, tzinfo=UTC)


def _url(n: int, slug: str = SLUG) -> str:
    return f"https://github.com/{slug}/pull/{n}"


def _green(**extra: Any) -> dict[str, Any]:
    return {
        "state": "OPEN",
        "headRefName": "fix/green",
        "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        **extra,
    }


def _red(**extra: Any) -> dict[str, Any]:
    return {
        "state": "OPEN",
        "headRefName": "fix/red",
        "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "FAILURE"}],
        **extra,
    }


def _review(**extra: Any) -> dict[str, Any]:
    return {
        "state": "OPEN",
        "headRefName": "fix/review",
        "statusCheckRollup": [
            {"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"__typename": "StatusContext", "context": "pre-merge review", "state": "FAILURE"},
        ],
        **extra,
    }


def _labels(*names: str) -> list[dict[str, str]]:
    return [{"name": n} for n in names]


def _by(agent: str) -> list[dict[str, str]]:
    return [{"messageHeadline": "fix: thing", "messageBody": f"Body.\n\nAgent: {agent}"}]


def _seed_loop_prs(out: Path, entries: dict[str, dict[str, Any]]) -> None:
    d = out / pack_loop.REPORT_DIR
    d.mkdir(parents=True, exist_ok=True)
    payload = {}
    for url, extra in entries.items():
        n = url.rsplit("/", 1)[1]
        payload[url] = {
            "pack_id": f"p-{n}",
            "repo": "demo",
            "checkout": "/x/demo",
            "branch": f"fix/pr-{n}",
            "model": "claude-haiku-5-5",
            "fixes": 0,
            "state": "",
            "needs_human": False,
            **extra,
        }
    (d / "prs.json").write_text(json.dumps(payload), encoding="utf-8")


# ── 1. plumber reverse-dependency priority boost ─────────────────────────────

def test_plumber_boosts_prs_blocking_other_open_prs_and_preserves_tie_order(tmp_path: Path) -> None:
    """PRs that unblock more open PRs sort first; ties fall back to (repo, number)."""
    _seed_loop_prs(tmp_path, {
        _url(1): {},
        _url(2): {},
        _url(3): {},
        _url(10): {},
        _url(11): {},
        _url(12): {},
        _url(13): {},
        _url(14): {},
        _url(15): {},
    })
    views: dict[str, dict[str, Any]] = {
        _url(1): _red(headRefName="fix/pr-1"),  # blocks 0
        _url(2): _red(headRefName="fix/pr-2"),  # blocks 1 (demo#10)
        _url(3): _red(headRefName="fix/pr-3"),  # blocks 2 (demo#11, demo#12)
        # waiting-for-pr parked PR waiting on #2
        _url(10): _red(headRefName="fix/pr-10", labels=_labels(pr_labels.WAITING_FOR_PR),
                       body="Waiting for #2 before merging."),
        # draft PR depending on #3
        _url(11): _green(headRefName="fix/pr-11", isDraft=True, body="Draft: blocked\n\nDepends on #3"),
        # open red PR waiting on #3 (and mentioning itself, which must not count)
        _url(12): _red(headRefName="fix/pr-12", body="Waiting for #3 and #12."),
        # merged PR that used to wait on #1 -> must NOT boost #1
        _url(13): {"state": "MERGED", "headRefName": "fix/pr-13", "body": "Waiting for #1"},
        # closed PR that used to wait on #1 -> must NOT boost #1
        _url(14): {"state": "CLOSED", "headRefName": "fix/pr-14", "body": "Depends on #1"},
        # fork PR mentioning #1 -> must NOT boost #1
        _url(15): _red(headRefName="fix/pr-15", isCrossRepository=True, body="Waiting for #1"),
    }

    items = unblock.selection(tmp_path, view=lambda u: views[u], now=NOW)
    assert [i["number"] for i in items] == [3, 2, 1, 12]
    by_num = {i["number"]: i for i in items}
    assert by_num[3]["blocks_count"] == 2 and by_num[3]["blocks_prs"] == ["demo#11", "demo#12"]
    assert by_num[2]["blocks_count"] == 1 and by_num[2]["blocks_prs"] == ["demo#10"]
    assert by_num[1]["blocks_count"] == 0 and by_num[1]["blocks_prs"] == []
    assert by_num[12]["blocks_count"] == 0 and by_num[12]["blocks_prs"] == []

    # Cached read returns the same priority and reverse-dependency fields without calling the forge again.
    cached = unblock.selection(tmp_path, view=lambda _u: (_ for _ in ()).throw(AssertionError("cache miss")), now=NOW)
    assert [(i["number"], i["blocks_count"], i["blocks_prs"]) for i in cached] == [
        (3, 2, ["demo#11", "demo#12"]),
        (2, 1, ["demo#10"]),
        (1, 0, []),
        (12, 0, []),
    ]


def test_plumber_cross_repo_reverse_dependencies_and_legacy_cache(tmp_path: Path) -> None:
    """Cross-repo Waiting/Depends refs boost the upstream repo PR; legacy cache rows without waits_for work."""
    _seed_loop_prs(tmp_path, {
        _url(5, SLUG): {"repo": "demo"},
        _url(1, OTHER_SLUG): {"repo": "other"},
        _url(2, OTHER_SLUG): {"repo": "other"},
    })
    views = {
        _url(5, SLUG): _red(headRefName="fix/demo-5"),
        _url(1, OTHER_SLUG): _red(headRefName="fix/other-1"),
        _url(2, OTHER_SLUG): _green(
            headRefName="fix/other-2",
            labels=_labels(pr_labels.WAITING_FOR_PR),
            body=f"Waiting for {SLUG}#5 and https://github.com/{SLUG}/pull/5",
        ),
    }

    items = unblock.selection(tmp_path, view=lambda u: views[u], now=NOW)
    assert [(i["repo"], i["number"], i["blocks_count"], i["blocks_prs"]) for i in items] == [
        ("demo", 5, 1, ["other#2"]),
        ("other", 1, 0, []),
    ]

    # Simulate an older unblock.json written before waits_for existed.
    cache_file = tmp_path / pack_loop.REPORT_DIR / unblock.CACHE_NAME
    cache = json.loads(cache_file.read_text(encoding="utf-8"))
    for k, v in cache.items():
        if k != "_meta" and isinstance(v, dict):
            v.pop("waits_for", None)
    cache_file.write_text(json.dumps(cache), encoding="utf-8")

    legacy_items = unblock.selection(tmp_path, view=lambda _u: (_ for _ in ()).throw(AssertionError("cache")), now=NOW)
    assert [(i["repo"], i["number"], i["blocks_count"], i["blocks_prs"]) for i in legacy_items] == [
        ("demo", 5, 0, []),
        ("other", 1, 0, []),
    ]


def test_graphql_view_and_gh_cli_fallback_include_body(monkeypatch: pytest.MonkeyPatch) -> None:
    pr = {
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "headRefName": "fix/x",
        "headRefOid": "a" * 40,
        "isDraft": False,
        "isCrossRepository": False,
        "body": "Waiting for #42",
        "labels": {"nodes": []},
        "commits": {"nodes": []},
    }
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(pr_intel, "github_graphql", lambda _t: lambda _q, _v: {"repository": {"pullRequest": pr}})
    got = unblock.gh_view(_url(9))
    assert got["body"] == "Waiting for #42"

    # CLI fallback path: verify --json requests body and returns it cleanly.
    seen_cmd: list[str] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        seen_cmd.extend(cmd)
        return SimpleNamespace(stdout=json.dumps({
            "state": "OPEN",
            "mergeable": "MERGEABLE",
            "headRefName": "fix/x",
            "body": "Depends on #7",
        }))

    monkeypatch.setattr("auditor.github_auth.github_token", lambda: "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    cli_got = unblock.gh_view(_url(9))
    assert "--json" in seen_cmd
    fields = seen_cmd[seen_cmd.index("--json") + 1].split(",")
    assert "body" in fields
    assert cli_got["body"] == "Depends on #7"


# ── 2. examiner test_missing state ───────────────────────────────────────────

def test_states_includes_test_missing_in_order() -> None:
    assert unblock.STATES == ("red", "conflict", "test_missing", "review")


@pytest.mark.parametrize(
    ("view", "expected"),
    [
        # Ready PR with needs-evidence + test-missing, green CI -> test_missing
        (_green(labels=_labels(pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING)), "test_missing"),
        # Ready PR with test-missing and pending CI (no checks yet) -> test_missing
        ({"state": "OPEN", "labels": _labels(pr_labels.TEST_MISSING), "statusCheckRollup": []}, "test_missing"),
        # Ready PR with test-missing and only pre-merge review red -> test_missing precedes review
        (_review(labels=_labels(pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING)), "test_missing"),
        # Draft PR waiting ONLY on evidence -> test_missing
        (
            _green(isDraft=True, body="Draft: evidence\n\nPack fix.",
                   labels=_labels(pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING)),
            "test_missing",
        ),
        # Draft PR with no Draft: line (empty reasons) + test-missing -> test_missing
        (
            _green(isDraft=True, body="Pack fix without Draft line.",
                   labels=_labels(pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING)),
            "test_missing",
        ),
        # Draft PR waiting on sensitive or blocked or evidence+sensitive -> stays draft
        (
            _green(isDraft=True, body="Draft: sensitive",
                   labels=_labels(pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING)),
            "draft",
        ),
        (
            _green(isDraft=True, body="Draft: blocked",
                   labels=_labels(pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING)),
            "draft",
        ),
        (
            _green(isDraft=True, body="Draft: evidence, sensitive",
                   labels=_labels(pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING)),
            "draft",
        ),
        # Conflict and real red CI take precedence over test_missing
        (
            _green(mergeable="CONFLICTING", labels=_labels(pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING)),
            "conflict",
        ),
        (
            _red(labels=_labels(pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING)),
            "red",
        ),
        (
            _red(isDraft=True, body="Draft: evidence", labels=_labels(pr_labels.TEST_MISSING)),
            "red",
        ),
        # needs-human / human-only block test_missing pickup
        (
            _green(labels=_labels(pr_labels.NEEDS_HUMAN, pr_labels.TEST_MISSING)),
            "needs_human",
        ),
        (
            _green(labels=_labels(pr_labels.HUMAN_ONLY, pr_labels.TEST_MISSING)),
            "needs_human",
        ),
        (
            _green(labels=_labels(pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH, pr_labels.TEST_MISSING)),
            "green",
        ),
        (
            _green(isDraft=True, body="Draft: evidence",
                   labels=_labels(pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH, pr_labels.TEST_MISSING)),
            "draft",
        ),
        # Parked states stay parked
        (
            _green(labels=_labels(pr_labels.WAITING_FOR_PR, pr_labels.TEST_MISSING)),
            "waiting_pr",
        ),
        (
            _green(labels=_labels(pr_labels.BLOCKED_BY_DEV, pr_labels.TEST_MISSING)),
            "dev_blocked",
        ),
    ],
)
def test_state_of_test_missing_classification(view: dict[str, Any], expected: str) -> None:
    assert unblock.state_of(view) == expected


def test_test_missing_pr_is_selected_and_claimable_only_by_author_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(tmp_path, monkeypatch)
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: SLUG if repo == "demo" else "")
    opened_prs.register(tmp_path, agent=NEON, repo="demo", pr=21, head="ab" * 20, pack_backed=True)
    view = _green(
        isDraft=True,
        headRefName="fix/missing-test",
        body="Draft: evidence",
        labels=_labels(pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING),
        commits=_by(NEON),
    )
    monkeypatch.setattr(unblock, "gh_view", lambda _u: view)

    neon_tok = agent_tokens.add(NEON, "work")
    opus_tok = agent_tokens.add(OPUS, "work")

    with TestClient(audit_api.app) as client:
        neon_list = client.get("/audit/work/unblock", headers={"X-API-Token": neon_tok}).json()
        assert [(i["number"], i["state"]) for i in neon_list["items"]] == [(21, "test_missing")]
        opus_list = client.get("/audit/work/unblock", headers={"X-API-Token": opus_tok}).json()
        assert opus_list["items"] == [] and opus_list["others"] == 1

        # External agent gets 403; author gets 200.
        assert client.post("/audit/work/unblock/demo/21/claim", headers={"X-API-Token": opus_tok}).status_code == 403
        r = client.post("/audit/work/unblock/demo/21/claim", headers={"X-API-Token": neon_tok})
        assert r.status_code == 200 and r.json()["item"]["state"] == "test_missing"


def test_test_missing_steps_and_instructions_guide_in_family_repro() -> None:
    item = {"repo": "demo", "number": 21, "url": _url(21), "branch": "fix/missing-test", "state": "test_missing"}
    steps = unblock.steps("https://audit.example", item)
    joined = " ".join(steps)
    assert "origin/dev" in steps[2]
    assert "validate_patch" in steps[2]
    assert "head branch" in steps[2]
    assert "pre-merge-review" not in joined  # never posts review marker for test_missing

    prompt = unblock.instructions("https://audit.example")["prompt"]
    assert "test-missing" in prompt
    assert "origin/dev" in prompt
    assert "validate_patch" in prompt


# ── 3. external review oversight, strictly in-family commits ─────────────────

def test_in_family_commit_policy_helpers() -> None:
    assert unblock.requires_in_family_commit("red") is True
    assert unblock.requires_in_family_commit("conflict") is True
    assert unblock.requires_in_family_commit("test_missing") is True
    assert unblock.requires_in_family_commit("review") is False
    assert unblock.requires_in_family_commit("green") is False

    # Canonical match required for pushing commits.
    assert unblock.may_push_commits(OPUS, OPUS) is True
    assert unblock.may_push_commits(OPUS, "claude-code:claude-opus-5-5") is True
    assert unblock.may_push_commits(NEON, NEON) is True
    assert unblock.may_push_commits(HAIKU, OPUS) is False
    assert unblock.may_push_commits(NEON, OPUS) is False
    assert unblock.may_push_commits(GROK, OPUS) is False
    assert unblock.may_push_commits("", "") is False
    assert unblock.may_push_commits("acme/x:y", "acme/x:y") is False
    assert unblock.may_push_commits("not-an-agent", OPUS) is False


def test_may_take_allows_external_review_oversight_but_blocks_external_commits() -> None:
    for state in ("red", "conflict", "test_missing"):
        assert unblock.may_take(OPUS, {"author": OPUS, "state": state}) is True
        assert unblock.may_take(NEON, {"author": OPUS, "state": state}) is False
        assert unblock.may_take(HAIKU, {"author": OPUS, "state": state}) is False

    # External listed models may take "review" for read-only oversight.
    assert unblock.may_take(NEON, {"author": OPUS, "state": "review"}) is True
    assert unblock.may_take(GROK, {"author": OPUS, "state": "review"}) is True
    assert unblock.may_take(OPUS, {"author": OPUS, "state": "review"}) is True
    # Unlisted/invalid callers cannot take review either.
    assert unblock.may_take("nobody:unknown", {"author": OPUS, "state": "review"}) is False
    assert unblock.may_take("not-an-agent", {"author": OPUS, "state": "review"}) is False


def test_review_instructions_state_read_only_external_oversight_and_in_family_commits() -> None:
    item = {"repo": "demo", "number": 3, "url": _url(3), "branch": "fix/x", "state": "review"}
    steps = unblock.steps("https://audit.example", item)
    assert "read-only external oversight" in steps[2]
    assert "never push commits to another family's PR branch" in steps[2]
    assert "author family" in steps[2]
    assert "pre-merge-review" not in steps[2]
    assert "pre-merge-review" in steps[4]
    assert "/audit/prs/reviewed" in steps[4]

    prompt = unblock.instructions("https://audit.example")["prompt"]
    assert "strictly in-family" in prompt
    assert "read-only" in prompt
    assert "never push commits to another family's PR branch" in prompt
