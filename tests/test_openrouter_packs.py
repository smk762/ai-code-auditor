"""OpenRouter's models on real packs: only a run forced onto one (``pack-loop --model openrouter/<maker>/<model>``) works
any, and each model is credited as itself, never as its host."""
from __future__ import annotations

import io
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


@pytest.mark.parametrize(("start", "stop", "named"), [
    ("", "", True), ("", ", stop: 2026-01-01", False), ("    start: 2099-01-01\n", "", False)])
def test_an_openrouter_arm_that_deals_nothing_now_leaves_the_night_as_if_none_named_it(
        tmp_path: Path, monkeypatch, keys, set_comparisons, start, stop, named) -> None:
    set_comparisons(f"""{SPLIT}  - name: router-low
    tier: LOW
{start}    arms:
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
    monkeypatch.setattr(pack_loop, "pr_for", lambda _wt, branch, **_k: prs.get(branch, ""))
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


@pytest.mark.parametrize("free", ["openrouter/z-ai/glm-5.3:free", "openrouter/openrouter/free"])  # and the free router
def test_a_free_openrouter_variant_is_refused_outside_model_taste(
        tmp_path: Path, checkout: Path, monkeypatch, keys, free) -> None:
    import cli
    from auditor import pr_scanner

    out = tmp_path / "out"
    monkeypatch.setattr(pack_loop, "checkouts", lambda: {"r": checkout})
    _index(out, [_e("p1", severity="LOW", title=PLAIN, file_path="pkg/m.py")])
    [pick], _ = pack_loop.select(out)
    assert pack_loop.arm_hold_code(free, pick, runtime=False)[0] == "opt_in"
    url = "https://github.com/o/r/pull/9"
    (out / "pack_loop").mkdir(parents=True, exist_ok=True)
    (out / "pack_loop" / "prs.json").write_text(json.dumps({
        url: {"pack_id": "p1", "repo": "r", "checkout": str(checkout), "branch": "fix/p1", "model": free,
              "fixes": 0, "state": "", "needs_human": False}}))
    scan_rep = pr_scanner.scan(out, pr_scanner.Bot("red_ci_bot", "red"), binary="claude", day_usd=10, per_session_usd=3,
                               view=lambda _u: {"state": "OPEN", "headRefName": "fix/p1",
                                                "statusCheckRollup": [{"name": "ci", "status": "COMPLETED",
                                                                       "conclusion": "FAILURE"}]},
                               now=datetime(2026, 12, 20, 12, tzinfo=UTC))
    assert ":free" in scan_rep.left[url] and not scan_rep.todo
    with pytest.raises(ValueError, match=":free"):
        pack_loop.run(out, api=Api(), binary="claude", limit=1, budget_usd=1, per_pack_usd=1, model=free)
    with pytest.raises(SystemExit, match=":free"):
        cli._run_pack_loop(cli._build_parser().parse_args(["pack-loop", "--budget-usd", "1", "--model", free]),
                           str(out))
    minted: list[str] = []
    monkeypatch.setattr(agent_tokens, "session_token", lambda a: minted.append(a) or "tok")
    monkeypatch.setattr(requests, "post", lambda *_a, **_k: pytest.fail("a :free session sent a request"))
    res = fix_loop.run_pack(repo="r", pack_id="p1", title=PLAIN, finding_class="", worktree=checkout, branch="dev",
                            model=free, agent=pack_loop.session_agent(free), lane="pack_loop", budget_usd=1.0,
                            api_base="http://audit.invalid", output_dir=out, api=Api())
    assert res["is_error"] and "OutsideModelRefused" in res["result"] and not minted
    res = fix_loop.run_ci_fix(repo="r", pack_id="p1", worktree=checkout, branch="dev",
                              pr_url="https://github.com/o/r/pull/1", state="red", detail="red", model=free,
                              agent=pack_loop.session_agent(free), lane="pack_loop", budget_usd=1.0, output_dir=out)
    assert res["is_error"] and "OutsideModelRefused" in res["result"] and not minted
    res = fix_loop.run_review(repo="r", pack_id="p1", worktree=checkout, branch="dev",
                              pr_url="https://github.com/o/r/pull/1", model=free,
                              agent=pack_loop.session_agent(free), lane="pack_loop", budget_usd=1.0, output_dir=out)
    assert res["is_error"] and "OutsideModelRefused" in res["result"] and not minted


# ── an error in the body of a 200 ────────────────────────────────────────────

SECRET = "sk-or-v1-" + "0123456789abcdef" * 4


def _reply(status: int, body: dict[str, Any]) -> requests.Response:
    resp = requests.Response()
    resp.status_code, resp.url, resp.encoding = status, fix_loop.ENDPOINTS["openrouter"], "utf-8"
    resp.raw = io.BytesIO(json.dumps(body).encode())
    return resp


def _error(code: Any, **more: Any) -> dict[str, Any]:
    return {"error": {"code": code, "message": f"the upstream said no {SECRET}"}, **more}


def _calls(*calls: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": "", "tool_calls": list(calls)}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200}, **more}


GIVE_UP = _calls(_call("give_up", category="false_positive", message="the page count is right as it is"))


@pytest.fixture
def session(tmp_path: Path, checkout: Path, monkeypatch, keys):
    """One real fix-loop session on scripted replies, the last of them for good: its result and how many were asked for."""
    monkeypatch.setattr("auditor.retry.time.sleep", lambda _s: None)

    def work(*replies: requests.Response | dict[str, Any] | BaseException, model: str = LUNA,
             budget_usd: float = 1.0) -> tuple[dict[str, Any], int]:
        asked: list[str] = []

        def post(url: str, **_kw: Any) -> requests.Response:
            asked.append(url)
            got = replies[min(len(asked), len(replies)) - 1]
            if isinstance(got, BaseException):
                raise got
            return _reply(200, got) if isinstance(got, dict) else _reply(got.status_code, _error(got.status_code))

        res = fix_loop.run_pack(repo="r", pack_id="p1", title=PLAIN, finding_class="", worktree=checkout, branch="dev",
                                model=model, agent=pack_loop.session_agent(model), lane="pack_loop", budget_usd=budget_usd,
                                api_base="http://audit.invalid", output_dir=tmp_path / "out", post=post, api=Api())
        return res, len(asked)

    return work


@pytest.mark.parametrize("failure", [
    _error(502), _error(429), _error(None), _error("overloaded"), {"error": "gone"},
    {"choices": [{"finish_reason": "error", "message": {"content": "half a"}}]},
    {"choices": [{"finish_reason": "error", "message": {"content": "half a"}, "error": {"code": 503, "message": "x"}}]}])
def test_an_error_in_a_200_that_passes_is_retried_and_leaves_no_mark(session, failure) -> None:
    res, asked = session(failure, failure, GIVE_UP)
    assert (asked, res["num_turns"], res["is_error"], res["refused"], res["outage"]) == (3, 1, False, False, "")
    assert res["result"] == "RESULT: gave_up false_positive"


@pytest.mark.parametrize(("code", "outage", "refused", "asked"), [
    (429, "rate_limited", True, 3), (402, "no_credit", True, 1), (401, "key_refused", True, 1),
    (404, "unknown_model", False, 1), (502, "unavailable", False, 3), (400, "", False, 1)])
def test_an_error_in_a_200_ends_the_session_as_its_http_status_does(session, tmp_path: Path, code, outage, refused, asked) -> None:
    got, n = session(_error(code))
    http, m = session(_reply(code, {}))
    facts = [(r["is_error"], r["refused"], r["outage"], r["subtype"], r["total_cost_usd"], r["num_turns"]) for r in (got, http)]
    assert facts == [(True, refused, outage, "error_error", 0, 1)] * 2 and (n, m) == (asked, asked)
    assert f"HTTPError: {code} " in got["result"]  # what the watchdog reads
    kept = "".join(f.read_text(errors="replace") for f in (tmp_path / "out").rglob("*.json"))
    assert SECRET not in json.dumps(got) + kept and "upstream" not in json.dumps(got) + kept


def test_a_server_fault_is_what_an_error_with_no_usable_code_counts_as(session) -> None:
    for code in (None, "overloaded", True, 200, 0):
        assert session(_error(code))[0]["outage"] == "unavailable"


def test_a_failed_reply_that_was_billed_is_booked_and_a_retry_keeps_to_the_cap(session, set_limits) -> None:
    now = datetime.now(UTC)

    def rows() -> list[dict[str, Any]]:
        return action_record.load_ledger(now - timedelta(hours=1), now + timedelta(hours=1)) or []

    billed = _error(502, usage={"prompt_tokens": 500_000, "completion_tokens": 0})  # $0.10 on Luna
    billed_429 = _error(429, usage={"prompt_tokens": 500_000, "completion_tokens": 0})
    res, asked = session(billed, billed, GIVE_UP)
    assert asked == 3 and res["total_cost_usd"] == pytest.approx(0.2 + 1000 * 0.2e-6 + 200 * 1.2e-6)
    assert sum(r["cost_usd"] for r in rows()) == pytest.approx(res["total_cost_usd"]) and len(rows()) == 3
    assert {r["agent"] for r in rows()} == {AGENTS[LUNA]}
    res, asked = session(billed_429, budget_usd=0.1)
    assert (asked, res["subtype"], res["outage"], res["refused"]) == (1, "error_budget", "", False)
    assert res["total_cost_usd"] == pytest.approx(0.1)
    # the monthly provider cap binds a retry too, even when the session's own cap still has room
    set_limits({"spend.providers.openrouter_usd": 0.35})  # ~$0.05 left after the $0.30 above: covers try 1, not try 2
    res, asked = session(billed_429, budget_usd=1.0)
    assert (asked, res["subtype"], res["outage"], res["refused"]) == (1, "error_budget", "our_budget", False)
    assert res["total_cost_usd"] == pytest.approx(0.1)
    # a retry that fails without a reply (a timeout) never keeps an earlier try's refusal
    set_limits({"spend.providers.openrouter_usd": 10})
    res, asked = session(_error(429), requests.ReadTimeout(), requests.ReadTimeout())
    assert (asked, res["outage"], res["refused"]) == (3, "no_answer", False)


def test_a_makers_own_reply_is_read_as_before(session) -> None:
    odd = {"choices": [{"finish_reason": "error", "message": {"content": "hm"}}]}
    res, asked = session(odd, model=GROK)
    assert (asked, res["subtype"], res["outage"]) == (fix_loop.MAX_NUDGES + 1, "error_silent", "")
    for model in (GROK, LUNA):
        res, asked = session({**GIVE_UP, "error": None}, model=model)
        assert (asked, res["is_error"], res["result"]) == (1, False, "RESULT: gave_up false_positive")


@pytest.mark.parametrize("code", [429, 402, 404, 502])
def test_a_session_refused_in_the_body_before_a_paid_turn_leaves_the_pack_its_outside_try(
        tmp_path: Path, checkout: Path, monkeypatch, keys, code) -> None:
    out = tmp_path / "out"

    class Hand:
        base = "http://audit.invalid"

        def handoff(self, _repo: str, pid: str) -> dict[str, Any]:
            return {"ids": [pid], "prompt": ""}

    monkeypatch.setattr("auditor.retry.time.sleep", lambda _s: None)
    monkeypatch.setattr(requests, "post", lambda *_a, **_k: _reply(200, _error(code)))
    monkeypatch.setattr(fix_loop, "AgentApi", lambda *_a: Api())
    monkeypatch.setattr(pack_loop, "checkouts", lambda: {"r": checkout})
    monkeypatch.setattr(pack_loop, "make_worktree", lambda _repo, pid: (checkout, f"fix/{pid}"))
    monkeypatch.setattr(pack_loop, "pr_for", lambda *_a, **_k: "")
    monkeypatch.setattr(pack_loop, "remove_if_empty", lambda *_a: True)
    _index(out, [_e("p1", severity="LOW", title=PLAIN, file_path="pkg/m.py")])
    rep = pack_loop.run(out, api=Hand(), binary="claude", limit=1, budget_usd=1, per_pack_usd=1, model=LUNA,
                        provider_budgets={"openrouter": 5}, holds=lambda *_a: "", sync=lambda _r: "", recover_map={},
                        ci=lambda *_a, **_k: [])
    assert [(o.is_error, o.cost_usd) for o in rep.outcomes] == [(True, 0)]
    [pick], _skipped = pack_loop.select(out)
    assert (pick.outside_failed, pick.worked) == (0, 0)


@pytest.mark.parametrize(("replies", "tries"), [
    ([requests.ReadTimeout("slow")], 0),
    ([_error(429), requests.ReadTimeout("slow")], 0),  # turned away, then no answer: still nothing from the model
    ([_calls(_call("read_file", path="pkg/m.py")), requests.ReadTimeout("slow")], 1),
    ([_error(502, usage={"prompt_tokens": 1000, "completion_tokens": 0}), requests.ReadTimeout("slow")], 1),
])
def test_a_session_no_turn_of_which_was_answered_is_no_attempt_though_it_is_charged(
        tmp_path: Path, checkout: Path, monkeypatch, keys, replies, tries) -> None:
    """Two packs: each is sent once in the run, the charge is in the night's spend, and only a session the model (or
    its bill) answered uses up its pack's outside try."""
    out, left = tmp_path / "out", []

    class Hand:
        base = "http://audit.invalid"

        def handoff(self, _repo: str, pid: str) -> dict[str, Any]:
            left[:] = replies
            worked.append(pid)
            return {"ids": [pid], "prompt": ""}

    def post(*_a: Any, **_k: Any) -> requests.Response:
        got = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(got, Exception):
            raise got
        return _reply(200, got)

    worked: list[str] = []
    monkeypatch.setattr("auditor.retry.time.sleep", lambda _s: None)
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(fix_loop, "AgentApi", lambda *_a: Api())
    monkeypatch.setattr(pack_loop, "checkouts", lambda: {"r": checkout})
    monkeypatch.setattr(pack_loop, "make_worktree", lambda _repo, pid: (checkout, f"fix/{pid}"))
    monkeypatch.setattr(pack_loop, "pr_for", lambda *_a, **_k: "")
    monkeypatch.setattr(pack_loop, "remove_if_empty", lambda *_a: True)
    _index(out, [_e(f"p{i}", severity="LOW", title=PLAIN, file_path=f"pkg/{f}.py") for i, f in ((1, "m"), (2, "n"))])
    rep = pack_loop.run(out, api=Hand(), binary="claude", limit=9, budget_usd=1, per_pack_usd=1, model=LUNA,
                        provider_budgets={"openrouter": 5}, holds=lambda *_a: "", sync=lambda _r: "", recover_map={},
                        ci=lambda *_a, **_k: [])
    assert sorted(worked) == ["p1", "p2"] and all(o.is_error and o.cost_usd > 0 for o in rep.outcomes)
    assert rep.spent == pytest.approx(sum(o.cost_usd for o in rep.outcomes), abs=1e-3)
    now = datetime.now(UTC)
    ledger = action_record.load_ledger(now - timedelta(hours=1), now + timedelta(hours=1)) or []
    assert sum(r["cost_usd"] for r in ledger) == pytest.approx(sum(o.cost_usd for o in rep.outcomes), abs=1e-5)
    picks, _skipped = pack_loop.select(out)
    assert {(p.outside_failed, p.worked) for p in picks} == {(tries, tries)}


def test_a_charge_for_no_answer_is_no_sign_of_work_to_any_reader(tmp_path: Path) -> None:
    from auditor import model_outage, pr_fixes, rankings, watchdog

    now = datetime.now(UTC)
    at = (now - timedelta(hours=2)).isoformat(timespec="seconds")
    lost = {"model": LUNA, "started_at": at, "is_error": True, "turns": 1, "cost_usd": 0.05, "unanswered": True,
            "tokens": {"in": 0, "out": 0}, "status_after": "open"}
    refused = {**lost, "refused": True, "outage": "no_credit", "error": "session ended on error: HTTPError: 402 x"}
    paid = {**refused, "unanswered": False}
    assert (model_outage.worked_usd(lost), model_outage.worked_usd(paid)) == (0, 0.05)
    assert [pack_loop._no_attempt(r) for r in (lost, refused, paid)] == [True, True, False]
    assert [pack_loop.refused_outright(r) for r in (lost, refused, paid)] == [False, True, False]
    assert [rankings._is_untried(r) for r in (lost, refused, paid)] == [False, True, False]
    assert [pr_fixes.judge(r, [], next_start=None, pr={}, now=now)[0] for r in (refused, paid)] == ["unknown", "failed"]
    for row, free in ((refused, True), (paid, False)):
        ci = pack_loop.CiResult(url="u", pack_id="p", repo="r", state="red", refused=True, cost_usd=0.05,
                                unanswered=bool(row["unanswered"]))
        assert ci.untried is free
    # a provider's refusals stay an alert: a session it never answered doesn't clear them
    log = tmp_path / "pack_loop"
    log.mkdir()

    def status(last: dict[str, Any]) -> str:
        rows = [{**refused, "cost_usd": 0}] * watchdog.REFUSED_RUN + [last]
        (log / f"{at[:10]}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        return next(c.status for c in watchdog.check_refusals(output_dir=tmp_path, now=now) if "openrouter" in c.name)

    assert (status(lost), status({**lost, "unanswered": False})) == ("fail", "ok")


@pytest.mark.parametrize(("queued", "named"), [(True, True), (False, False)])
def test_a_fixed_sample_names_its_openrouter_arm_only_while_one_of_its_packs_waits(
        tmp_path: Path, monkeypatch, keys, set_comparisons, queued, named) -> None:
    """low-openrouter-1: a sample whose packs are all worked (none in this run's queue) deals nothing more, so the night
    leaves OpenRouter out of its hand-over room and its early stop, as if no comparison named it."""
    from dataclasses import replace

    set_comparisons(f"""{SPLIT}  - name: router-low
    tier: LOW
    arms:
      - {{agent: "{AGENTS[LUNA]}", model: {LUNA}, share_pct: 1}}
""")
    ids = _dealt(NEON, 2)
    sample = ((ids[0] if queued else "pack-worked-already", AGENTS[LUNA]),)
    real = comparisons.load
    monkeypatch.setattr(comparisons, "load", lambda *a, **k: [
        replace(c, sample="samples/router-low.json", sample_ids=sample) if c.name == "router-low" else c
        for c in real(*a, **k)])
    night = Night(tmp_path, monkeypatch)
    night.says["gemini"] = NO_CREDIT
    night.run(_packs(ids), provider_budgets={"xai": 50, "gemini": 50, "openrouter": 5},
              per_severity={"anthropic": 20, "xai": 20, "gemini": 20, "openrouter": 20}, hand_over_room=2)
    assert [("openrouter" in r["providers"]) for r in night.room()] == [named]
