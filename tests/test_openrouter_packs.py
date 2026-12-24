"""OpenRouter's models on real packs: only a run forced onto one (``pack-loop --model openrouter/<maker>/<model>``) works
any, and each model is credited as itself, never as its host."""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import requests

from auditor import (
    action_record,
    agent_tokens,
    autonomy,
    comparisons,
    fix_loop,
    limits,
    merge_trust,
    pack_loop,
    trailers,
)
from tests.test_fix_loop import RESOLVED, VALIDATE, Api, Provider, _call, _git
from tests.test_pack_loop import _e, _index
from tests.test_pack_loop_hand_over import (
    GROK,
    NEON,
    NO_CREDIT,
    OPUS,
    PLAIN,
    SPLIT,
    Night,
    _dealt,
    _packs,
)

LUNA, KIMI = "openrouter/openai/gpt-5.6-luna", "openrouter/moonshotai/kimi-k3.1-pro"
AGENTS = {LUNA: "fix-loop:gpt-5.6-luna", KIMI: "fix-loop:kimi-k3.1-pro"}


@pytest.fixture
def keys(monkeypatch: pytest.MonkeyPatch, set_limits, outside_models_allowed) -> None:
    for name in ("XAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(name, "k" * 30)
    monkeypatch.delenv(pack_loop.BILLING_VAR, raising=False)
    set_limits({"spend.pack_loop_night_usd.xai": 50, "spend.pack_loop_night_usd.gemini": 50,
                "spend.pack_loop_night_usd.openrouter": 5, "spend.providers.openrouter_usd": 10})


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Python project on ``dev``, with a bare origin to push to."""
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.invalid")
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "m.py").write_text("def pages(n, size):\n    return n // size\n")
    (repo / "pyproject.toml").write_text("")
    subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / "origin.git")], check=True, timeout=60)
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "remote", "add", "origin", str(tmp_path / "origin.git"))
    _git(repo, "push", "-q", "origin", "dev")
    return repo


@pytest.mark.parametrize("budgets", [
    {"anthropic": 3.05, "xai": 50, "gemini": 50},  # Neon is down; Claude's and Grok's nights go on
    {"anthropic": 3.05, "xai": 0.2, "gemini": 50},  # every provider's night ends before the packs do
])
def test_a_night_deals_openrouter_nothing_and_every_other_pack_as_before(tmp_path: Path, monkeypatch, keys, set_comparisons,
                                                                      budgets) -> None:
    set_comparisons(SPLIT)
    entries = _packs([p for three in zip(*(_dealt(m, 4) for m in (NEON, GROK, OPUS)), strict=True) for p in three])
    seen = []
    for i, (usd, cap) in enumerate(((None, 0), (5, 0), (5, 20))):
        night = Night(tmp_path / str(i), monkeypatch)
        night.says["gemini"] = NO_CREDIT
        rep = night.run(entries, budget_usd=budgets["anthropic"], provider_budgets={**budgets, "openrouter": usd},
                        per_severity={"anthropic": 20, "xai": 3, "gemini": 20, "openrouter": cap}, hand_over_room=2)
        assert night.ran and not night.by("openrouter")
        seen.append((night.ran, night.skipped(), [r["providers"] for r in night.room()], rep.stopped))
    assert seen[0] == seen[1] == seen[2]


def test_a_broken_comparisons_config_still_lets_the_packs_no_comparison_is_asked_about_run(
        tmp_path: Path, monkeypatch, keys, set_comparisons) -> None:
    set_comparisons("comparisons: nonsense\n")
    night = Night(tmp_path, monkeypatch)
    with pytest.raises(comparisons.ComparisonsError):  # at the first pack to route, as with no OpenRouter budget
        night.run([_e("crit", severity="CRITICAL", title=PLAIN), _e("med", severity="MEDIUM", title=PLAIN)],
                  provider_budgets={"openrouter": 5})
    assert night.ran == [("crit", OPUS)]


@pytest.mark.parametrize(("stop", "named"), [("", True), (", stop: 2026-01-01", False)])
def test_a_stopped_openrouter_arm_leaves_the_night_as_if_none_named_it(
        tmp_path: Path, monkeypatch, keys, set_comparisons, stop, named) -> None:
    set_comparisons(f"""{SPLIT}  - name: router-low
    tier: LOW
    arms:
      - {{agent: "{AGENTS[LUNA]}", model: {LUNA}, share_pct: 1{stop}}}
""")
    night = Night(tmp_path, monkeypatch)
    night.says["gemini"] = NO_CREDIT
    night.run(_packs(_dealt(NEON, 2)), provider_budgets={"xai": 50, "gemini": 50, "openrouter": 5},
              per_severity={"anthropic": 20, "xai": 20, "gemini": 20, "openrouter": 20}, hand_over_room=2)
    assert [("openrouter" in r["providers"]) for r in night.room()] == [named]


def test_each_openrouter_model_is_credited_as_itself_from_the_pack_to_its_prs_ci(
        tmp_path: Path, checkout: Path, monkeypatch, keys) -> None:
    out, prs, sent = tmp_path / "out", {}, []

    class Server(Api):
        """The audit API: like the server, it credits the agent the session's token resolves to."""
        def __init__(self, _base: str, token: str, _session: str):
            super().__init__(RESOLVED)
            self.agent = agent_tokens.resolve(token).agent

        def validate(self, body: dict[str, Any]) -> dict[str, Any]:
            merge_trust.record(out, repo="r", patch=body["patch"], agent=self.agent, base_sha="0" * 40,
                               packs=[{"id": body["pack_id"], "class": ""}])
            return super().validate(body)

    class Hand:
        base = "http://audit.invalid"

        def handoff(self, _repo: str, pid: str) -> dict[str, Any]:
            return {"ids": [pid], "prompt": ""}

    def worktree(_repo: Any, pid: str) -> tuple[Path, str]:
        _git(checkout, "checkout", "-q", "-b", f"fix/{pid}", "origin/dev")
        return checkout, f"fix/{pid}"

    def open_pr(_wt: Path, branch: str, *_a: Any, **_k: Any) -> str:
        return prs.setdefault(branch, f"https://github.com/o/r/pull/{len(prs) + 1}")

    monkeypatch.setattr(fix_loop, "AgentApi", Server)
    monkeypatch.setattr(fix_loop, "run_pack", partial(fix_loop.run_pack, pr=open_pr))
    monkeypatch.setattr(pack_loop, "checkouts", lambda: {"r": checkout})
    monkeypatch.setattr(pack_loop, "make_worktree", worktree)
    monkeypatch.setattr(pack_loop, "pr_for", lambda _wt, branch: prs.get(branch, ""))
    _index(out, [_e(f"p{i}", severity="LOW", title=PLAIN, file_path="pkg/m.py") for i in (1, 2)])

    run = partial(pack_loop.run, out, api=Hand(), binary="claude", limit=1, budget_usd=1, per_pack_usd=1,
                  provider_budgets=limits.pack_loop_night_usd(), holds=lambda *_a: "", sync=lambda _r: "", recover_map={})
    for pid, model in (("p1", LUNA), ("p2", KIMI)):
        provider = Provider([_call("replace_in_file", path="pkg/m.py", old="n // size", new=f"-(-n // size)  # {pid}")],
                            VALIDATE)
        monkeypatch.setattr(requests, "post", provider)
        run(ids=[pid], model=model, ci=lambda *_a, **_k: [])
        assert {json.loads(b["body"])["model"] for b in provider.bodies} == {model.removeprefix("openrouter/")}
        assert {b["url"] for b in provider.bodies} == {fix_loop.ENDPOINTS["openrouter"]}

    rows = [json.loads(x) for f in (out / "pack_loop").glob("2*.jsonl") for x in f.read_text().splitlines()]
    assert {(r["model"], r["agent"], r["tier"], bool(r["pr_url"])) for r in rows} == {
        (m, a, "forced", True) for m, a in AGENTS.items()}
    now = datetime.now(UTC)
    spent = action_record.load_ledger(now - timedelta(hours=1), now + timedelta(hours=1)) or []
    assert {(r["model"], r["agent"]) for r in spent} == set(AGENTS.items())
    units = set()
    for pid, agent in (("p1", AGENTS[LUNA]), ("p2", AGENTS[KIMI])):
        assert trailers.agents(_git(checkout, "log", "-1", "--format=%B", f"origin/fix/{pid}")) == [agent]
        diff = _git(checkout, "diff", "origin/dev", f"origin/fix/{pid}")  # as the merge decision reads the PR
        credited, why = merge_trust.credited_agent(merge_trust.matching(
            out, "r", merge_trust.fingerprint(diff), merge_trust.context_fingerprint(diff)))
        assert (credited, why) == (agent, "")
        units.add(autonomy.unit_key(credited, "LOW"))
    assert units == {f"{a}/LOW" for a in AGENTS.values()}

    # a later pass, whatever its run was forced onto: each PR's CI and review sessions are its own model's
    red = {"state": "OPEN", "headRefOid": "a" * 40, "statusCheckRollup": [{"name": "ci", "conclusion": "FAILURE"}]}

    def fixer(r: pack_loop.CiResult, p: dict[str, Any], _v: Any, *, model: str, budget_usd: float, **_k: Any):
        sent.append((p["branch"], model, pack_loop.pr_author(p), budget_usd))
        return r

    pack_loop.ci_pass(out, binary="claude", per_pack_usd=1, model=GROK, view=lambda _u: red, fixer=fixer,
                      budget_left=lambda provider="anthropic": 5.0 if provider == "openrouter" else 0.0,
                      sync=lambda _r: "")
    assert sorted(sent) == [("fix/p1", LUNA, AGENTS[LUNA], 1), ("fix/p2", KIMI, AGENTS[KIMI], 1)]
