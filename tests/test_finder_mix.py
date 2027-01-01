"""The nightly batch review on a mix of models (#1636): real prefetch, cache, client, parser and pass; only the three
providers' HTTP and SDK calls are fakes, and every one of them is recorded."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests
import yaml

import auditor.batch_review as br
from auditor import job_models, model_scope, outside_models
from auditor.config import RepoConfig
from auditor.llm_client import LLMClient
from auditor.profile import config_path
from auditor.repo_auditor import run_repo_audit
from auditor.spend_ledger import get_ledger
from tests.test_model_outage import DEAD, refused_connection

PLAN = "batch_review"
REPLY = '[{"title": "found it", "severity": "LOW", "description": "d", "line": 1}]'
CLAUDE = ("claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5", "claude-sonnet-5-6")
GROK, NEON, HELIUM = "grok-4.7", "gemini-4-neon", "gemini-helium"
MODELS = {*CLAUDE, GROK, NEON, HELIUM}


class _Resp:
    def __init__(self, body: dict[str, Any], status: int = 200) -> None:
        self.body, self.status_code = body, status

    @property
    def text(self) -> str:
        return json.dumps(self.body)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def json(self) -> dict[str, Any]:
        return self.body


def _status_error(status: int, text: str = "no") -> Exception:
    """The Anthropic SDK's error for *status*."""
    import anthropic
    import httpx

    resp = httpx.Response(status, request=httpx.Request("POST", "https://api.anthropic.com"))
    kind = anthropic.NotFoundError if status == 404 else anthropic.APIStatusError
    return kind(text, response=resp, body=None)


def _no_connection() -> Exception:
    import anthropic
    import httpx

    return anthropic.APIConnectionError(request=httpx.Request("GET", "https://api.anthropic.com"))


class _World:
    """The providers. ``sent``: (model, prompt, the request) of every review asked of any of them."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict[str, Any]]] = []
        self.claude: dict[str, list[dict[str, Any]]] = {}
        self.gemini: dict[str, list[dict[str, Any]]] = {}
        self.names: dict[str, str] = {}  # a Gemini batch's id: the name it was sent under
        self.listed = True  # Google answers a list of its batches
        self.lose: set[str] = set()  # Gemini models whose next batch is taken, and the answer lost
        self.replies: Any = lambda out: out  # what a Gemini batch gives back of its replies
        self.claude_running = False
        self.unreadable: dict[str, Exception] = {}  # a Claude batch's id: what a look at it raises
        self.options: list[dict[str, Any]] = []  # what the client was asked to be
        self.looks: list[str] = []  # the Claude batches looked at
        self.grok: Any = lambda req: (REPLY, "stop")  # Grok's text for a request, and why it ended
        self.gemini_running = False
        self.says = "unavailable"  # the text of a refusal
        self.down: dict[str, Any] = {}  # model: what every request to it gets, a status or an exception
        self.once: dict[str, list[Any]] = {}  # model: what its next requests get
        self.messages = SimpleNamespace(batches=self, create=self._no_sync)

    def with_options(self, **kw: Any) -> Any:
        self.options.append(kw)
        return self

    def _no_sync(self, **kw: Any) -> Any:
        raise AssertionError("a sync Claude call")

    def _refusal(self, model: str) -> Any:
        """What stands in the way of a request to *model*: a status, None for nothing. Raises when it is an exception."""
        got = self.once[model].pop(0) if self.once.get(model) else self.down.get(model)
        if isinstance(got, Exception):
            raise got
        return got

    # Anthropic
    def create(self, *, requests: list[dict[str, Any]]) -> Any:
        model = requests[0]["params"]["model"]
        if status := self._refusal(model):
            raise _status_error(status)
        for r in requests:
            text = "".join(b["text"] for b in r["params"]["messages"][0]["content"])
            self.sent.append((r["params"]["model"], text, r["params"]))
        bid = f"msgbatch_{len(self.claude)}"
        self.claude[bid] = requests
        return SimpleNamespace(id=bid)

    def retrieve(self, bid: str) -> Any:
        assert bid in self.claude, f"{bid} asked of the wrong provider"
        self.looks.append(bid)
        if bid in self.unreadable:
            raise self.unreadable[bid]
        if self.claude_running:
            return SimpleNamespace(processing_status="in_progress", request_counts=SimpleNamespace(processing=1))
        return SimpleNamespace(processing_status="ended", request_counts=SimpleNamespace(processing=0))

    def list(self, **kw: Any) -> Any:
        return SimpleNamespace(data=[], has_more=False)  # Anthropic lists no batch that isn't known

    def results(self, bid: str) -> Any:
        for r in self.claude[bid]:
            yield SimpleNamespace(custom_id=r["custom_id"], result=SimpleNamespace(
                type="succeeded", message=SimpleNamespace(
                    model=r["params"]["model"], content=[SimpleNamespace(type="text", text=REPLY)],
                    usage=SimpleNamespace(input_tokens=1000, output_tokens=100))))

    # xAI and Google
    def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float) -> _Resp:
        if "x.ai" in url:
            if status := self._refusal(json["model"]):
                return _Resp({"error": self.says}, status)
            self.sent.append((json["model"], json["messages"][0]["content"], json))
            text, ended = self.grok(json)
            return _Resp({"id": f"r{len(self.sent)}", "choices": [{"message": {"content": text}, "finish_reason": ended}],
                          "usage": {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1500}})
        model = url.rsplit("/", 1)[-1].removesuffix(":batchGenerateContent")
        if status := self._refusal(model):
            return _Resp({"error": self.says}, status)
        reqs = json["batch"]["inputConfig"]["requests"]["requests"]
        for r in reqs:
            self.sent.append((model, r["request"]["contents"][0]["parts"][0]["text"], r["request"]))
        bid = f"batches/{len(self.gemini)}"
        self.gemini[bid], self.names[bid] = reqs, json["batch"]["displayName"]
        if model in self.lose:
            self.lose.discard(model)
            raise requests.ReadTimeout("read timed out")
        return _Resp({"name": bid, "metadata": {"state": "BATCH_STATE_PENDING"}})

    def get(self, url: str, *, headers: dict[str, str], timeout: float) -> _Resp:
        if "/batches?" in url:
            if not self.listed:
                return _Resp({}, 503)
            return _Resp({"operations": [{"name": b, "metadata": {"displayName": n}} for b, n in self.names.items()]})
        bid = "batches/" + url.rsplit("/", 1)[-1]
        if self.gemini_running:
            return _Resp({"name": bid, "metadata": {"state": "BATCH_STATE_RUNNING",
                                                    "batchStats": {"pendingRequestCount": "3"}}})
        out = [{"metadata": r["metadata"], "response": {
            "candidates": [{"content": {"parts": [{"text": "thinking", "thought": True}, {"text": REPLY}]}}],
            "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 50, "thoughtsTokenCount": 450,
                              "totalTokenCount": 1500}}} for r in self.gemini[bid]]
        return _Resp({"name": bid, "done": True, "metadata": {"state": "BATCH_STATE_SUCCEEDED"},
                      "response": {"inlinedResponses": {"inlinedResponses": self.replies(out)}}})

    def models(self) -> set[str]:
        return {m for m, _, _ in self.sent}


@pytest.fixture
def world(tmp_path: Path, cache_env: Path, monkeypatch: pytest.MonkeyPatch, set_limits) -> SimpleNamespace:
    """Two repos of 60 one-unit files: ``open`` opted in to outside models, ``closed`` did not."""
    repos = []
    for name in ("open", "closed"):
        root = tmp_path / name
        root.mkdir()
        for i in range(60):
            (root / f"m{i}.py").write_text(f"{name}_{i} = {i}\n", encoding="utf-8")
        repos.append(RepoConfig(name=name, path=str(root)))
    w = _World()
    import anthropic

    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: w)
    monkeypatch.setattr(requests, "post", w.post)
    monkeypatch.setattr(requests, "get", w.get)
    monkeypatch.setattr(outside_models, "with_retries", lambda f, **kw: f())
    monkeypatch.setattr("auditor.model_outage.pause", lambda s: None)
    config = tmp_path / "ecosystem.yaml"
    config.write_text(yaml.safe_dump({"repos": [{"name": r.name, "path": r.path, "allow_outside_models": r.name == "open"}
                                                for r in repos]}), encoding="utf-8")
    monkeypatch.setattr("auditor.config.config_path",
                        lambda name, *a, **kw: config if name == "ecosystem.yaml" else config_path(name, *a, **kw))
    for var, val in {"AI_AUDIT_LLM_PROVIDER": "anthropic", "AI_AUDIT_LLM_MODEL": CLAUDE[0],
                     "AI_AUDIT_LLM_EFFORT": "medium", "AI_AUDIT_XAI_API_KEY": "k", "AI_AUDIT_GEMINI_API_KEY": "k",
                     "AI_AUDIT_FREE_TIER_PROVIDERS": ""}.items():
        monkeypatch.setenv(var, val)
    for var in job_models.env_names(PLAN):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(br, "build_repo_briefing", lambda name, root: "")
    monkeypatch.setattr("auditor.repo_auditor.build_repo_briefing", lambda *a, **k: "")
    monkeypatch.setattr("auditor.repo_auditor.run_static_checks", lambda *a: [])
    set_limits({"spend.finder_night_usd.xai": 50, "spend.finder_night_usd.gemini": 50,
                "spend.providers.xai_usd": 100, "spend.providers.gemini_usd": 100})
    return SimpleNamespace(w=w, repos=repos, root=tmp_path, limits=set_limits,
                           night=lambda **kw: br.prefetch_reviews(repos, poll_s=0, plan=job_models.plan(PLAN), **kw))


def _dealt(world: SimpleNamespace) -> dict[str, str]:
    """{the unit's text: the model the mix deals it}, worked out apart from the prefetch."""
    mix = job_models.plan(PLAN).mix
    assert mix is not None
    out = {}
    for r in world.repos:
        for f in br.scan_repo(r):
            for u in br.extract_code_units(r.name, f):
                out[u.raw_text.strip()] = job_models.deal(mix, br.unit_key(u, r.path), job_models.repo_block(r.name)).model
    return out


def _got(world: SimpleNamespace) -> dict[str, str]:
    return {p.rsplit("```\n", 1)[-1].removesuffix("\n```").strip(): m for m, p, _ in world.w.sent}


def test_each_unit_goes_to_its_own_model_once_with_the_same_prompt_and_effort(world) -> None:
    stats = world.night()
    assert _got(world) == _dealt(world) and len(world.w.sent) == 120 == stats.cached_new
    assert world.w.models() == MODELS
    for model, prompt, req in world.w.sent:
        assert prompt.count(LLMClient().instructions) == 1
        effort = (req["output_config"]["effort"] if model in CLAUDE else req["reasoning_effort"] if model == GROK
                  else req["generationConfig"]["thinkingConfig"]["thinkingLevel"].lower())
        assert effort == "medium" and "temperature" not in json.dumps(req)
    for m, a in stats.arms.items():
        assert a["dealt"] == a["sent"] == a["reviewed"] == sum(x == m for x, _, _ in world.w.sent), m
        assert a["cost_usd"] > 0 and a["deferred"] == a["failed"] == a["running"] == 0


def test_a_repo_that_has_not_opted_in_sends_nothing_outside(world) -> None:
    stats = world.night()
    outside = [p for m, p, _ in world.w.sent if m not in CLAUDE]
    assert outside and not any("closed_" in p for p in outside)
    assert sum("closed_" in p for m, p, _ in world.w.sent if m in CLAUDE) == 60  # and all of it is still reviewed
    assert sum(a["closed"] for a in stats.arms.values()) == 60
    assert 0 < sum(a["redealt"] for a in stats.arms.values()) < 60
    # the last line of defence, whatever dealt the unit
    with pytest.raises(model_scope.OutsideModelRefused):
        outside_models.GeminiBatches.request("closed", NEON, "k", "p", "medium")
    with pytest.raises(model_scope.OutsideModelRefused):
        outside_models.xai_review(GROK, "medium", "closed", "p", lane=br.LANE, note="n", review_key="k", readable=bool)


def test_the_cache_only_pass_reads_every_models_review_and_names_it(world) -> None:
    stats = world.night()
    n = len(world.w.sent)
    llm = LLMClient()
    llm.cache_only, llm.reviewers = True, stats.reviewers
    found = [f for r in world.repos for f in run_repo_audit(r, llm=llm)[1]]
    assert len(world.w.sent) == n and llm.cache_misses == 0 and not llm.unreviewed_files
    want = _dealt(world)
    assert len(found) == 120
    for f in found:
        by = f.found_by
        assert by["model"] == want[Path(f.file_path).read_text(encoding="utf-8").strip()]
        assert llm.cache.entry(by["key"])[1] == by["model"]  # the review it came from
        assert (by["effort"], by["mix"], by["opted_in"]) == ("medium", "finders", f.repo == "open")
        assert (by["reason"] == "not_opted_in") == (by["first"] != by["model"])
    assert {f.found_by["model"] for f in found} == MODELS
    # without the reviewers, the client reads only its own model's reviews: what one model used to mean
    alone = LLMClient()
    alone.cache_only = True
    for r in world.repos:
        run_repo_audit(r, llm=alone)
    assert alone.cache_misses == sum(m != CLAUDE[0] for m in want.values())


def test_an_unchanged_unit_is_not_sent_again_whoever_reviewed_it_before(world, monkeypatch) -> None:
    single = br.prefetch_reviews(world.repos, poll_s=0)  # nights before the mix: Opus 5.5 alone
    assert single.cached_new == 120 and world.w.models() == {CLAUDE[0]}
    assert world.night().candidates == 0 and len(world.w.sent) == 120
    (world.root / "open" / "m0.py").write_text("changed = 1\n", encoding="utf-8")
    assert world.night().candidates == 1 and len(world.w.sent) == 121
    # a mix switched off by a pinned model keeps the mix's reviews too
    (world.root / "open" / "m1.py").write_text("changed = 2\n", encoding="utf-8")
    world.night()
    monkeypatch.setenv("AI_AUDIT_BATCH_REVIEW_MODEL", CLAUDE[1])
    assert world.night().candidates == 0


def test_when_the_lane_is_short_no_harmless_unit_goes_before_a_risky_one(world) -> None:
    for i in range(0, 60, 3):
        (world.root / "open" / f"m{i}.py").write_text(f"password_{i} = {i}\n", encoding="utf-8")
    whole = world.night(dry_run=True)
    world.limits({"spend.lanes.audit_batch_usd": whole.estimated_usd / 12})  # less than the risky ones cost
    stats = world.night()
    got = _got(world)
    assert 0 < len(got) < 20 and all(t.startswith("password") for t in got)
    assert stats.deferred_for_budget == 120 - len(got)
    whys = {r["why"] for r in _rows("deal_nights") if r["state"] == "deferred"}
    assert "the batch review's monthly budget is used up" in whys and all("budget" in w for w in whys)


def _by_text(world: SimpleNamespace) -> dict[str, list[dict[str, Any]]]:
    """{the unit's text: its rows of ``deals``, the first model's first}, each with its nights' ``ends``."""
    texts = {br.unit_key(u, r.path): u.raw_text.strip() for r in world.repos for f in br.scan_repo(r)
             for u in br.extract_code_units(r.name, f)}
    ends: dict[str, list[tuple[str, str]]] = {}
    for row in _rows("deal_nights"):
        ends.setdefault(row["key"], []).append((row["state"], row["why"]))
    out: dict[str, list[dict[str, Any]]] = {}
    for d in _rows("deals"):
        out.setdefault(texts[d["unit"]], []).append({**d, "ends": ends.get(d["key"], [])})
    return out


def _adds_up(stats: Any) -> None:
    for m, a in stats.arms.items():
        assert a["dealt"] + a["taken"] == a["sent"] + a["deferred"] + a["delegated"], (m, a)
        assert a["sent"] == a["reviewed"] + a["failed"] + a["running"], (m, a)
    assert sum(a["taken"] for a in stats.arms.values()) == sum(a["delegated"] for a in stats.arms.values())


def _ledger_refuses(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    """The ledger turns *provider*'s holds down once the night is planned, as when another process spent the money."""
    ledger = get_ledger()

    def refuse(real: Any) -> Any:
        def call(lane: str, *a: Any, model: str | None = None, **kw: Any) -> Any:
            if model and br.Reviewer(model, "").provider == provider:
                raise br.BudgetExceeded("audit_batch: $1.00 to reserve, but $0.00 is left")
            return real(lane, *a, model=model, **kw)
        return call

    monkeypatch.setattr(ledger, "reserve", refuse(ledger.reserve))
    monkeypatch.setattr(ledger, "hold", refuse(ledger.hold))


@pytest.mark.parametrize(("limit", "models"), [
    ({"spend.finder_night_usd.gemini": 0.2}, {NEON, HELIUM}),
    ({"spend.finder_night_usd.xai": None}, {GROK}),
    ({"spend.providers.xai_usd": 0}, {GROK}),
    ("xai", {GROK}), ("gemini", {NEON, HELIUM}),  # the ledger refuses them while they are sent
])
def test_what_our_own_limits_do_not_cover_waits_for_its_own_model(world, monkeypatch, limit: Any,
                                                                  models: set[str]) -> None:
    planned = isinstance(limit, dict)
    if planned:
        world.limits(limit)
    else:
        _ledger_refuses(world, monkeypatch, limit)
    dry = world.night(dry_run=True)
    stats = world.night()
    want, got = _dealt(world), _got(world)
    assert all(want[t] == m for t, m in got.items()) and len(world.w.sent) == len(got)  # nobody else's, and once
    waits = set(want) - set(got)
    assert waits and {want[t] for t in waits} <= models
    _adds_up(stats)
    for m, a in stats.arms.items():
        assert (a["deferred"], a["delegated"], a["taken"], a["failed"]) == (sum(want[t] == m for t in waits), 0, 0, 0)
        assert bool(a["why"]) == (m in models)
        if planned:
            assert dry.arms[m]["deferred"] == a["deferred"]  # a dry run says so beforehand
    if limit == {"spend.finder_night_usd.gemini": 0.2}:  # a little money: it keeps what that pays for
        assert 0.15 < sum(dry.arms[m]["estimated_usd"] for m in models) <= 0.2
    else:
        assert not set(got.values()) & models
    for t, rows in _by_text(world).items():
        (own,) = rows
        assert own["model"] == want[t]
        if t in waits:
            (state, why), = own["ends"]
            assert state == "deferred" and (("used up" if planned else "our own budget refused it") in why)
    if planned:  # the next night, with money again, each goes to the model it waited for
        world.limits(dict.fromkeys(limit, 50))
        world.night()
        assert _got(world) == want


def test_a_takers_own_limit_passes_a_unit_on_and_its_own_units_wait(world, monkeypatch) -> None:
    """Grok has no key; the ledger refuses Google's holds: Google's units wait, and what it took from Grok goes to Claude."""
    _ledger_refuses(world, monkeypatch, "gemini")
    monkeypatch.delenv("AI_AUDIT_XAI_API_KEY")
    stats = world.night()
    want, got = _dealt(world), _got(world)
    assert {t for t in want if t not in got} == {t for t, m in want.items() if m in (NEON, HELIUM)}
    assert all(got[t] in CLAUDE for t, m in want.items() if m == GROK)
    assert any(r["model"] in (NEON, HELIUM) for t, rs in _by_text(world).items() if want[t] == GROK for r in rs)
    _adds_up(stats)


def test_grok_reviews_its_own_units_before_those_it_took_over(world, monkeypatch) -> None:
    """Else a risky unit of a model that is out could use up the share that a unit of its own then waits for."""
    for i in range(0, 60, 2):
        (world.root / "open" / f"m{i}.py").write_text(f"password_{i} = {i}\n", encoding="utf-8")
    monkeypatch.setattr(br, "XAI_WORKERS", 1)
    monkeypatch.delenv("AI_AUDIT_GEMINI_API_KEY")
    world.night()
    want = _dealt(world)
    order = [(want[t] != GROK, "password" not in t) for t, m in _got(world).items() if m == GROK]
    assert order == sorted(order) and len(set(order)) == 4  # both kinds, risky and harmless


@pytest.mark.parametrize("found", ["before", "while sending"])
def test_an_outage_moves_only_what_the_share_would_have_paid_for(world, monkeypatch, found: str) -> None:
    arm = world.night(dry_run=True).arms[GROK]
    keep = arm["dealt"] // 2
    world.limits({"spend.finder_night_usd.xai": arm["dealt_usd"] / arm["dealt"] * (keep + 0.5)})
    if found == "before":
        monkeypatch.delenv("AI_AUDIT_XAI_API_KEY")
    else:
        world.w.down = {GROK: 402}
        # enough of the share for one call's worst case, so that Grok is asked at all
        monkeypatch.setattr(outside_models, "MAX_OUTPUT_TOKENS", 100)
    stats = world.night()
    want, got = _dealt(world), _got(world)
    a = stats.arms[GROK]
    assert (a["delegated"], a["deferred"], a["sent"]) == (keep, arm["dealt"] - keep, 0)
    mine = sorted((rs[0]["unit"], t) for t, rs in _by_text(world).items() if want[t] == GROK)
    assert [t in got for _, t in mine] == [True] * keep + [False] * (len(mine) - keep)
    assert all("used up" in _by_text(world)[t][0]["ends"][0][1] for _, t in mine[keep:])
    _adds_up(stats)


def test_a_handed_over_units_finding_says_so(world) -> None:
    world.w.down = {GROK: 402}
    stats = world.night()
    llm = LLMClient()
    llm.cache_only, llm.reviewers = True, stats.reviewers
    found = [f for r in world.repos for f in run_repo_audit(r, llm=llm)[1]]
    want, got = _dealt(world), _got(world)
    assert len(found) == 120 and sum(m == GROK for m in want.values()) > 0
    for f in found:
        t = Path(f.file_path).read_text(encoding="utf-8").strip()
        assert f.found_by["model"] == got[t]
        assert (f.found_by["reason"] == "exhausted") == (want[t] == GROK)
        if want[t] == GROK:
            assert f.found_by["first"] == GROK


def test_a_short_share_goes_to_risky_units_first_and_then_by_the_hash(world) -> None:
    """What ``finder_report`` assumes of a model short of budget: it compares such a pair within risk groups."""
    for i in range(0, 60, 2):
        (world.root / "open" / f"m{i}.py").write_text(f"password_{i} = {i}\n", encoding="utf-8")
    arm = world.night(dry_run=True).arms[GROK]
    risky = sum("password" in t for t, m in _dealt(world).items() if m == GROK)
    keep = risky + 2
    assert 0 < risky and keep < arm["dealt"]
    world.limits({"spend.finder_night_usd.xai": arm["dealt_usd"] / arm["dealt"] * (keep + 0.5)})
    stats = world.night()
    got = _got(world)
    mine = sorted((not r["risky"], r["unit"], t) for t, rs in _by_text(world).items() for r in rs if r["model"] == GROK)
    assert [t in got for *_, t in mine] == [True] * keep + [False] * (len(mine) - keep)
    assert stats.arms[GROK]["delegated"] == 0


@pytest.mark.parametrize(("model", "status", "says", "reason"), [
    (GROK, 401, "", "offline"), (GROK, 429, "Your team has used all available credits", "exhausted"),
    (GROK, 402, "", "exhausted"), (HELIUM, 429, "Your prepayment credits are depleted", "exhausted"),
    (NEON, 400, "FAILED_PRECONDITION: please enable billing on your project", "exhausted"),
    (GROK, 429, "You exceeded your current quota, check your plan and billing details", "offline"),
    (GROK, 503, "", "offline"), (GROK, requests.ConnectTimeout("no route"), "", "offline"),
    (GROK, 400, DEAD[1], "offline"), (NEON, 400, DEAD[0], "offline"),
    (NEON, 503, "", "offline"), (HELIUM, 429, "You exceeded your current quota", "offline"),
    (CLAUDE[0], 529, "", "offline"), ])
def test_a_model_found_out_while_sending_hands_its_units_over_the_same_night(
        world, model: str, status: Any, says: str, reason: str) -> None:
    world.w.down, world.w.says = {model: status}, says
    stats = world.night()
    want, got = _dealt(world), _got(world)
    lost = {t for t, m in want.items() if m == model}
    assert lost and set(got) == set(want) and stats.cached_new == 120 and len(world.w.sent) == 120
    # a refused key or credit is the provider's, so none of its models takes or keeps anything
    provider = {m for m in MODELS if br.Reviewer(m, "").provider == br.Reviewer(model, "").provider}
    refused = reason == "exhausted" or status in (400, 401)
    assert not {got[t] for t in lost} & (provider if refused else {model})
    assert all(got[t] in CLAUDE for t in got if t.startswith("closed_"))
    _adds_up(stats)
    assert stats.arms[model]["sent"] == stats.arms[model]["failed"] == 0 == stats.errored
    for t in lost:
        own, *_, taker = _by_text(world)[t]
        assert own["ends"][0][0] == "delegated" and own["ends"][0][1].startswith(f"{reason}: ")
        assert (taker["reason"], taker["model"]) == (reason, got[t])
    before = len(world.w.sent)
    world.w.down = {}
    assert world.night().candidates == 0 and len(world.w.sent) == before


@pytest.mark.parametrize(("status", "says"), [(503, ""), (429, "You exceeded your current quota, see billing")])
def test_one_failed_reply_is_not_an_outage_and_waits_for_its_own_model(world, status: int, says: str) -> None:
    n = br.model_outage.FAILURES_IN_A_ROW - 1
    world.w.once, world.w.says = {GROK: [status] * n}, says
    want = _dealt(world)
    assert sum(m == GROK for m in want.values()) > n
    stats = world.night()
    assert stats.arms[GROK]["failed"] == n and all(a["delegated"] == 0 for a in stats.arms.values())
    assert all(want[t] == m for t, m in _got(world).items()) and stats.cached_new == 120 - n
    world.night()
    assert _got(world) == want


@pytest.mark.parametrize(("model", "exc"), [
    (GROK, requests.ReadTimeout("slow")), (NEON, 500), (CLAUDE[1], 500), (CLAUDE[1], 503)])
def test_a_unit_that_may_have_been_sent_is_never_handed_over(world, model: str, exc: Any) -> None:
    """The provider may have taken it, and then it would be paid for twice."""
    world.w.down = {model: exc}
    stats = world.night()
    rows = _by_text(world)
    want, got = _dealt(world), _got(world)
    states = {t: rs[0]["ends"][0][0] for t, rs in rows.items() if want[t] == model}
    if model == GROK:  # the ones it was asked wait; five in a row are an outage, so the rest go to others
        tried = {t for t, s in states.items() if s == "failed"}
        assert br.model_outage.FAILURES_IN_A_ROW <= len(tried) == stats.arms[GROK]["failed"]
        assert not tried & set(got) and set(states.values()) <= {"failed", "delegated"}
        assert get_ledger().spent(br.LANE) > 0.09 * len(tried)  # each charged at its worst case
    else:
        # Google's batch may exist, and is looked for by its name; Anthropic's list is asked at once, and has none
        assert set(states.values()) == {"sent" if model == NEON else "deferred"} and not set(states) & set(got)
    _adds_up(stats)


def test_a_running_batch_is_not_handed_over_when_its_model_goes_down(world) -> None:
    world.w.gemini_running = True
    world.limits({"scan.outside_batch_max_wait_s": 1})
    first = world.night()
    waiting = sum(first.arms[m]["running"] for m in (NEON, HELIUM))
    n = len(world.w.sent)
    world.w.down = {NEON: 503, HELIUM: 503}
    stats = world.night()
    assert (stats.in_flight, stats.candidates, len(world.w.sent)) == (waiting, 0, n) and waiting > 0


@pytest.fixture
def later(world, monkeypatch) -> Any:
    """Move the clock on by hours."""
    import time

    real, ahead = time.time, [0.0]
    monkeypatch.setattr(time, "time", lambda: real() + ahead[0])

    def move(hours: float) -> None:
        ahead[0] += hours * 3600

    return move


def _change(world: SimpleNamespace, n: int) -> None:
    for i in range(60):
        (world.root / "open" / f"m{i}.py").write_text(f"open_{i} = {i + n}\n", encoding="utf-8")


def test_last_nights_running_batch_does_not_use_up_tonights_share(world, later) -> None:
    """M1 of #1643's review."""
    dry = world.night(dry_run=True)
    need = sum(dry.arms[m]["dealt_usd"] for m in (NEON, HELIUM))
    world.limits({"spend.finder_night_usd.gemini": need * 1.6, "scan.outside_batch_max_wait_s": 1})
    world.w.gemini_running = True
    first = world.night()
    assert get_ledger().reserved(br.LANE, provider="gemini") == pytest.approx(need, abs=1e-3)
    later(24)
    _change(world, 1000)
    stats = world.night()
    for m in (NEON, HELIUM):
        assert first.arms[m]["sent"] > 0
        assert stats.arms[m]["sent"] == stats.arms[m]["dealt"] > 0 == stats.arms[m]["delegated"], m
    # the same night's own holds do count: a third run now has only what is left of tonight's share
    _change(world, 2000)
    left = need * 1.6 - sum(stats.arms[m]["estimated_usd"] for m in (NEON, HELIUM))
    third = world.night(dry_run=True)
    assert 0 < sum(third.arms[m]["estimated_usd"] for m in (NEON, HELIUM)) <= left + 1e-3
    assert third.arms[NEON]["deferred"] + third.arms[HELIUM]["deferred"] > 0


@pytest.mark.parametrize("listed", [True, False])
def test_a_batch_whose_send_got_no_answer_is_found_by_its_name_and_never_sent_again(world, later, listed: bool) -> None:
    """M2: Google took it, and it will be billed."""
    world.w.lose, world.w.listed = {NEON, HELIUM}, listed
    stats = world.night()
    ours = [(m, p) for m, p, _ in world.w.sent if m in (NEON, HELIUM)]
    held = get_ledger().reserved(br.LANE, provider="gemini")
    if not listed:
        assert held == pytest.approx(sum(stats.arms[m]["estimated_usd"] for m in (NEON, HELIUM)), abs=1e-3)
        assert all(stats.arms[m]["running"] == stats.arms[m]["sent"] == stats.arms[m]["dealt"] > 0 for m in (NEON, HELIUM))
        assert {r["state"] for r in _rows("deal_nights")} == {"reviewed", "sent"}
        world.w.listed = True
        later(24)
        assert world.night().candidates == 0
    assert [(m, p) for m, p, _ in world.w.sent if m in (NEON, HELIUM)] == ours and len(world.w.gemini) == 2
    assert _got(world) == _dealt(world) and world.night().already_cached == 120
    assert get_ledger().reserved(br.LANE, provider="gemini") == 0
    assert get_ledger().spent_by_provider()["gemini"] == pytest.approx(sum(
        r[7] for r in get_ledger().rows_since(0) if r[2] in (NEON, HELIUM))) and get_ledger().spent_by_provider()["gemini"] > 0


def test_a_batch_that_was_never_made_is_forgotten_and_its_units_sent_once_that_is_certain(world, later) -> None:
    world.w.down = {NEON: 500}  # no clear answer, and Google lists no such batch
    n = world.night().arms[NEON]["sent"]
    assert n > 0 and world.night().in_flight == n  # it might still turn up
    world.w.down = {}
    later(24)
    stats = world.night()
    assert stats.arms[NEON]["dealt"] == stats.arms[NEON]["reviewed"] == n and _got(world) == _dealt(world)
    assert get_ledger().reserved(br.LANE, provider="gemini") == 0


def test_a_run_that_dies_between_the_send_and_its_answer_loses_no_batch(world, later, monkeypatch) -> None:
    from auditor.llm_cache import ReviewCache

    with monkeypatch.context() as m:
        def die(*a: Any) -> None:
            raise KeyboardInterrupt

        m.setattr(ReviewCache, "rename_batch", die)
        with pytest.raises(KeyboardInterrupt):
            world.night()
    taken = len(world.w.gemini)
    assert taken == 1 and get_ledger().reserved(br.LANE, provider="gemini") > 0
    ours = {p for m, p, _ in world.w.sent if m in (NEON, HELIUM)}
    later(24)
    world.night()
    texts = [p for m, p, _ in world.w.sent if m in (NEON, HELIUM)]
    assert ours and len(texts) == len(set(texts)) and set(_got(world)) == set(_dealt(world))


@pytest.mark.parametrize("fails", ["the record", "the holds"])
def test_a_batch_google_took_is_sent_whatever_fails_after(world, monkeypatch, fails: str) -> None:
    """pack-ai-code-auditor-0be40807bb: a locked database after the send read as a failed send, so the night never read
    back a batch it pays for."""
    import sqlite3

    from auditor.llm_cache import ReviewCache
    from auditor.spend_ledger import SpendLedger

    owner, name = (ReviewCache, "rename_batch") if fails == "the record" else (SpendLedger, "rename_holds")
    real, failed = getattr(owner, name), []

    def locked_once(self: Any, *a: Any) -> None:
        if not failed:
            failed.append(a)
            raise sqlite3.OperationalError("database is locked")
        real(self, *a)

    monkeypatch.setattr(owner, name, locked_once)
    stats = world.night()
    assert failed and len(world.w.gemini) == 2 and _got(world) == _dealt(world)
    for m in (NEON, HELIUM):
        a = stats.arms[m]
        assert a["dealt"] == a["sent"] == a["reviewed"] > 0 == a["deferred"], m
    assert get_ledger().reserved(br.LANE, provider="gemini") == 0
    assert world.night().already_cached == 120


def _no_reply(out: list[Any]) -> list[Any]:
    return []


def _nonsense(out: list[Any]) -> list[Any]:
    for r in out:
        r["response"]["candidates"][0]["content"]["parts"] = [{"text": "sorry"}]
    return out


def _unmetered(out: list[Any]) -> list[Any]:
    for r in out:
        del r["response"]["usageMetadata"]
    return out


@pytest.mark.parametrize("replies", [_no_reply, _nonsense])
def test_a_batch_with_nothing_readable_is_charged_and_stops_its_provider_for_the_night(
        world, later, caplog, replies: Any) -> None:
    """M3: it cost $0 and was sent again every night."""
    world.w.gemini_running = True
    world.limits({"scan.outside_batch_max_wait_s": 1})
    first = world.night()
    world.w.gemini_running, world.w.replies = False, replies
    n = len(world.w.gemini)
    later(24)
    (world.root / "open" / "new.py").write_text("\n\n".join(f"def new_{i}():\n    return {i}" for i in range(40)),
                                                encoding="utf-8")
    stats = world.night()
    gemini = get_ledger().spent_by_provider()["gemini"]
    estimate = sum(first.arms[m]["estimated_usd"] for m in (NEON, HELIUM))
    assert gemini == pytest.approx(estimate, rel=0.01) if replies is _no_reply else gemini > 0
    assert any(r.levelname == "ERROR" and "gets nothing tonight" in r.getMessage() for r in caplog.records)
    assert len(world.w.gemini) == n and get_ledger().reserved(br.LANE, provider="gemini") == 0
    # the units it was paid for wait for it; the ones never sent go to the others
    paid = {r["key"] for r in _rows("deal_nights") if r["state"] == "running"}
    last = {r["key"]: r for r in _rows("deal_nights")}
    assert paid and {last[k]["state"] for k in paid} == {"deferred"}
    new = [d for d in _rows("deals") if d["first"] in (NEON, HELIUM) and d["opted_in"] and d["key"] not in paid]
    assert {d["reason"] for d in new} == {"", "offline"} and all(d["model"] not in (NEON, HELIUM) for d in new if d["reason"])
    _adds_up(stats)


def test_a_reply_without_its_usage_is_kept_and_charged_at_its_estimate(world, caplog) -> None:
    world.w.replies = lambda out: _unmetered(out[:-1])  # and one reply missing
    stats = world.night()
    assert stats.cached_new == 118 and sum(stats.arms[m]["failed"] for m in (NEON, HELIUM)) == 2
    assert get_ledger().spent_by_provider()["gemini"] == pytest.approx(
        sum(stats.arms[m]["estimated_usd"] for m in (NEON, HELIUM)), rel=0.01)
    assert any(r.levelname == "ERROR" and "are missing" in r.getMessage() for r in caplog.records)


def test_a_free_tier_reply_without_its_usage_can_be_read(world, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_FREE_TIER_PROVIDERS", "gemini")
    world.w.replies = _unmetered
    stats = world.night()
    assert stats.cached_new == 120 and get_ledger().spent_by_provider().get("gemini", 0) == 0


@pytest.mark.parametrize("one_model", [False, True])
def test_all_the_batches_share_one_deadline(world, monkeypatch, one_model: bool) -> None:
    """M4: six hours each, one after another, is longer than the run's service may take."""
    import time

    clock = [0.0]
    monkeypatch.setattr(br, "time", SimpleNamespace(
        time=time.time, monotonic=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + 60)))
    monkeypatch.setattr(br, "MAX_REQUESTS_PER_BATCH", 10)
    world.w.claude_running = world.w.gemini_running = True
    world.limits({"scan.batch_max_wait_s": 3600, "scan.outside_batch_max_wait_s": 600})
    run = (lambda: br.prefetch_reviews(world.repos, poll_s=0)) if one_model else world.night
    stats = run()
    assert len(stats.batch_ids) >= 5 and 3600 <= clock[0] <= 3600 + 120
    clock[0] = 0.0
    run()  # the next run waits for the same batches first, inside its own deadline
    assert clock[0] <= 3600 + 120


def test_units_left_when_the_runs_time_is_up_wait_and_a_second_send_stays_inside_it(world, monkeypatch) -> None:
    import time

    clock = [0.0]
    monkeypatch.setattr(br, "time", SimpleNamespace(
        time=time.time, monotonic=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + 60)))
    world.limits({"scan.batch_max_wait_s": 3600})
    post = world.w.post

    def slow(url: str, **kw: Any) -> Any:
        if "x.ai" in url:
            clock[0] = 7200.0
        return post(url, **kw)

    monkeypatch.setattr(requests, "post", slow)
    world.w.down = {GROK: 401}
    stats = world.night()
    assert stats.arms[GROK]["deferred"] == stats.arms[GROK]["dealt"] > 0 and stats.arms[GROK]["why"] == "the run's time is up"
    _adds_up(stats)


@pytest.mark.parametrize("tight", ["spend.providers.xai_usd", "spend.finder_night_usd.xai"])
def test_groks_parallel_holds_do_not_end_its_night_early(world, monkeypatch, tight: str) -> None:
    """Each call holds its worst case, many times its cost. A budget is spent when it refuses a call on its own."""
    import time

    dealt = world.night(dry_run=True).arms[GROK]
    worst = outside_models.MAX_OUTPUT_TOKENS * 6 / 1e6
    # room for the worst case of two or three calls beside what they all cost, not of eight
    room = max(dealt["dealt_usd"], dealt["dealt"] * 0.005 + 2.5 * worst)
    assert room < 5 * worst and dealt["dealt"] > 5
    world.limits({tight: room})
    post = world.w.post

    def slow(url: str, **kw: Any) -> Any:
        if "x.ai" in url:
            time.sleep(0.1)  # so that calls overlap
        return post(url, **kw)

    monkeypatch.setattr(requests, "post", slow)
    stats = world.night()
    a = stats.arms[GROK]
    assert (a["reviewed"], a["delegated"], a["failed"], a["why"]) == (a["dealt"], 0, 0, "") and stats.errored == 0


def test_with_no_model_left_the_units_wait(world) -> None:
    world.w.down = dict.fromkeys(CLAUDE, 529)
    stats = world.night()
    want, got = _dealt(world), _got(world)
    assert set(got) == {t for t in want if t.startswith("open_")} and set(got.values()) <= {GROK, NEON, HELIUM}
    closed = [rs[0]["ends"] for t, rs in _by_text(world).items() if t.startswith("closed_")]
    assert len(closed) == 60 and all(e[0][0] == "deferred" and e[0][1] for e in closed)
    assert stats.deferred_for_budget == 60
    _adds_up(stats)
    world.w.down = {}
    world.night()
    assert {t: m for t, m in _got(world).items() if t.startswith("closed_")} == {
        t: m for t, m in want.items() if t.startswith("closed_")}  # each its own model, as if nothing had happened


def test_a_night_stays_inside_the_lanes_budget_with_the_units_handed_over(world, monkeypatch) -> None:
    for i in range(0, 60, 4):
        (world.root / "open" / f"m{i}.py").write_text(f"password_{i} = {i}\n", encoding="utf-8")
    monkeypatch.delenv("AI_AUDIT_XAI_API_KEY", raising=False)
    whole = world.night(dry_run=True)
    cap = whole.estimated_usd / 2
    world.limits({"spend.lanes.audit_batch_usd": cap})
    dry = world.night(dry_run=True)
    assert 0 < dry.estimated_usd <= cap and dry.deferred_for_budget > 0
    stats = world.night()
    got = _got(world)
    assert sum("password" in t for t in got) == 15 and len(got) == 120 - stats.deferred_for_budget  # risky ones first
    _adds_up(stats)
    states = [e[0][0] for rs in _by_text(world).values() for e in [rs[0]["ends"]]]
    assert states.count("deferred") == stats.deferred_for_budget  # not "delegated": nobody did them


def _rows(table: str) -> list[dict[str, Any]]:
    import sqlite3

    with sqlite3.connect(LLMClient().cache.path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(f"SELECT rowid, * FROM {table} ORDER BY rowid")]


def test_every_unit_dealt_is_recorded_with_how_each_night_ended_for_it(world) -> None:
    """What the models' comparison is read from. Without the units a model left, and who did them instead, it would be
    judged on a different set than the others."""
    for i in range(0, 60, 4):
        (world.root / "open" / f"m{i}.py").write_text(f"password_{i} = {i}\n", encoding="utf-8")
    world.night(dry_run=True)
    assert _rows("deals") == _rows("deal_nights") == []
    # requests it won't take; maybe sent; its provider overloaded
    world.w.down, world.w.gemini_running = {GROK: 400, CLAUDE[1]: 500, CLAUDE[2]: 529}, True
    world.limits({"scan.outside_batch_max_wait_s": 1, "spend.finder_night_usd.gemini": 0.2})
    stats = world.night()
    deals, first = {d["key"]: d for d in _rows("deals")}, _rows("deal_nights")
    own = {k: d for k, d in deals.items() if d["reason"] in ("", "not_opted_in")}
    texts = {t: m for t, m in _dealt(world).items()}
    assert len(own) == 120 and len(deals) == len(first) == len({r["key"] for r in first}) > 120  # sent or not
    assert sorted(d["model"] for d in own.values()) == sorted(texts.values())
    assert sum(d["risky"] for d in own.values()) == 15 == sum(t.startswith("password") for t in texts)
    assert sorted(d["chars"] for d in own.values()) == sorted(
        len(u.raw_text) for r in world.repos for f in br.scan_repo(r) for u in br.extract_code_units(r.name, f))
    _adds_up(stats)
    for m, a in stats.arms.items():
        ends = [r for r in first if deals[r["key"]]["model"] == m]
        for state in ("deferred", "delegated", "reviewed", "failed", "running"):
            assert sum(r["state"] == state for r in ends) == a[state], (m, state)
        assert all(r["why"] for r in ends if r["state"] in ("deferred", "delegated", "failed")), m
    assert {r["state"] for r in first} == {"deferred", "delegated", "reviewed", "failed", "running"}
    handed = {d["unit"] for k, d in deals.items() if k not in own}
    assert handed == {deals[r["key"]]["unit"] for r in first if r["state"] == "delegated"}

    world.w.down, world.w.gemini_running = {}, False
    world.limits({"spend.finder_night_usd.gemini": 50})
    world.night()
    rows = _rows("deal_nights")
    n = len(first)
    assert rows[:n] == first  # append-only
    done = {deals[r["key"]]["unit"] for r in first if r["state"] == "reviewed"}
    later = {r["key"]: r["state"] for r in rows[n:]}
    assert len(later) == len(rows) - n and set(later.values()) == {"reviewed"}
    assert {deals[k]["unit"] for k in later} == {d["unit"] for d in own.values()} - done
    # what was still running is read under the model that has it; the rest go to their own
    running = {r["key"] for r in first if r["state"] == "running"}
    assert set(later) - running <= set(own)
    again = {d["key"]: d for d in _rows("deals")}
    assert {k: d["dealt_at"] for k, d in again.items()} == {k: d["dealt_at"] for k, d in deals.items()}


@pytest.mark.parametrize("table", ["deals", "deal_nights"])
def test_a_record_that_cannot_be_written_is_reported_and_stops_no_review(world, caplog, table: str) -> None:
    import sqlite3

    with sqlite3.connect(LLMClient().cache.path) as conn:
        if table == "deals":
            conn.execute("CREATE TRIGGER t BEFORE INSERT ON deals BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        else:
            assert table == "deal_nights"
            conn.execute("CREATE TRIGGER t BEFORE INSERT ON deal_nights BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    stats = world.night()
    assert stats.cached_new == 120 and len(stats.unrecorded) == 1 and "disk full" in stats.unrecorded[0]
    assert any(r.levelname == "ERROR" and "not recorded" in r.getMessage() for r in caplog.records)


def test_a_budget_is_cut_at_the_first_unit_that_does_not_fit(world) -> None:
    """Letting the small ones past a big one would give the model that ran out the easy units."""
    arm = world.night(dry_run=True).arms[GROK]
    small = arm["dealt_usd"] / arm["dealt"]
    for i in range(60):  # one in three costs about half as much again as the others
        (world.root / "open" / f"m{i}.py").write_text(f'open_{i} = "{"word " * (6000 if i % 3 == 0 else 1)}"\n',
                                                      encoding="utf-8")
    mix, open_ = job_models.plan(PLAN).mix, world.repos[0].path
    order = sorted((br.unit_key(u, open_), len(u.raw_text)) for f in br.scan_repo(world.repos[0])
                   for u in br.extract_code_units("open", f) if job_models.deal(mix, br.unit_key(u, open_), lambda m: "").model == GROK)
    big = next(i for i, (_, n) in enumerate(order) if n > 1000)
    assert any(n < 1000 for _, n in order[big:])  # a cheap one waits behind it
    # what is left at the big one would pay for a small one, and not for it
    world.limits({"spend.finder_night_usd.xai": small * (big + 1.2)})
    arm = world.night(dry_run=True).arms[GROK]
    assert arm["dealt"] == len(order) and arm["dealt"] - arm["deferred"] == big


def test_a_gemini_batch_still_running_is_read_the_next_night_and_not_sent_twice(world) -> None:
    world.w.gemini_running = True
    world.limits({"scan.outside_batch_max_wait_s": 1})
    stats = world.night()
    waiting = sum(stats.arms[m]["running"] for m in (NEON, HELIUM))
    assert waiting == sum(m in (NEON, HELIUM) for m in _dealt(world).values()) > 0
    assert get_ledger().reserved(br.LANE, provider="gemini") > 0  # owed, though not billed yet
    n = len(world.w.sent)
    stats = world.night()
    assert stats.in_flight == waiting and stats.candidates == 0 and len(world.w.sent) == n
    world.w.gemini_running = False
    stats = world.night()
    assert stats.cached_new == waiting and len(world.w.sent) == n
    assert get_ledger().reserved(br.LANE, provider="gemini") == 0
    assert world.night().already_cached == 120


def test_a_wait_limit_of_zero_looks_at_each_batch_once(world) -> None:
    world.w.claude_running = True
    world.limits({"scan.batch_max_wait_s": 2})  # what a falsy 0 used to fall back to, kept short
    world.night(max_wait_s=0)
    assert world.w.looks and len(world.w.looks) == len(set(world.w.looks))


def _leave_claude_running(world: SimpleNamespace) -> list[str]:
    """A night whose Claude batches still run at its end, then new code in ``open``. Returns the batches' ids."""
    world.w.claude_running = True
    world.night(max_wait_s=1)
    world.w.claude_running = False
    _change(world, 1000)
    world.w.looks.clear()
    world.w.options.clear()
    left = LLMClient().cache.pending_batches(lane=br.LANE)
    assert len(left) == len(CLAUDE)
    return left


def _unchanged(world: SimpleNamespace, bid: str) -> int:
    """How many units of a Claude batch are of ``closed``, whose code stays the same."""
    return sum("closed_" in r["params"]["messages"][0]["content"][-1]["text"] for r in world.w.claude[bid])


@pytest.mark.parametrize("nights", [1, 3])  # after three, the batch is older than any that could still be running
@pytest.mark.parametrize("status", [0, 401])
def test_a_leftover_claude_batch_that_cannot_be_read_does_not_stop_the_night(
        world, later, status: int, nights: int) -> None:
    left = _leave_claude_running(world)
    waiting = sum(len(world.w.claude[b]) for b in left)
    before = len(world.w.sent)
    later(24 * nights)
    world.w.unreadable = dict.fromkeys(left, _status_error(status) if status else _no_connection())
    if status:
        world.w.down = dict.fromkeys(CLAUDE, status)
    stats = world.night()
    sent = world.w.sent[before:]
    assert stats.in_flight == sum(_unchanged(world, b) for b in left) == 60
    assert len(sent) == stats.cached_new == 60 and all("open_" in p for _, p, _ in sent)  # the new code, all of it
    assert {GROK, NEON, HELIUM} <= {m for m, _, _ in sent}
    # the send decides whether Anthropic is out: its key works, or its new units go to the others
    assert bool({m for m, _, _ in sent} & set(CLAUDE)) == (not status)
    # two are enough, the second on a short timeout: the rest would only cost theirs too
    assert [b for b in world.w.looks if b in left] == left[:2]
    assert world.w.options[0] == {"timeout": 60, "max_retries": 1}
    assert LLMClient().cache.pending_batches(lane=br.LANE) == left

    world.w.unreadable, world.w.down = {}, {}
    stats = world.night()
    assert stats.cached_new == waiting and stats.candidates == 0 and len(world.w.sent) == before + 60
    assert len(_got(world)) == len(world.w.sent)  # nothing went twice
    assert LLMClient().cache.pending_batches(lane=br.LANE) == []


@pytest.mark.parametrize("status", [500, 404, 0])
def test_one_unreadable_leftover_batch_does_not_keep_the_others_from_being_read(world, later, status: int) -> None:
    left = _leave_claude_running(world)
    world.w.unreadable = {left[0]: _status_error(status) if status else _no_connection()}
    before = len(world.w.sent)
    stats = world.night()
    assert stats.in_flight == _unchanged(world, left[0]) > 0 and len(world.w.sent) == before + 60
    assert LLMClient().cache.pending_batches(lane=br.LANE) == left[:1]
    # one Anthropic doesn't have any more can't be read another night either, so its units are reviewed again
    later(72)
    stats = world.night()
    gone = _unchanged(world, left[0]) if status == 404 else 0
    assert stats.candidates == gone and len(world.w.sent) == before + 60 + gone
    # nor is one whose results Anthropic no longer keeps waited for
    if status != 404:
        later(29 * 24)
        assert world.night().candidates > 0


def test_one_model_alone_reads_the_batches_it_can(world, monkeypatch) -> None:
    monkeypatch.setattr(br, "MAX_REQUESTS_PER_BATCH", 50)
    world.w.unreadable = {"msgbatch_0": _no_connection()}
    stats = br.prefetch_reviews(world.repos, poll_s=0)
    assert len(stats.batch_ids) == 3 and stats.cached_new == 70 and len(world.w.sent) == 120
    world.w.unreadable = {}
    stats = br.prefetch_reviews(world.repos, poll_s=0)
    assert stats.cached_new == 50 and stats.candidates == 0 and len(world.w.sent) == 120


@pytest.fixture
def unreached() -> Exception:
    """The error the installed SDK really raises. Asked for before *world*, which replaces the SDK."""
    return refused_connection()


def test_when_anthropic_cannot_be_reached_its_units_go_to_the_others_the_same_night(unreached, world) -> None:
    """With the real SDK's error, and batches left from the night before."""
    left = _leave_claude_running(world)
    before = len(world.w.sent)
    exc = unreached
    world.w.down, world.w.unreadable = dict.fromkeys(CLAUDE, exc), dict.fromkeys(left, exc)
    ours = {t for t, m in _dealt(world).items() if m in CLAUDE and t.startswith("open_")}
    (world.root / "closed" / "m0.py").write_text("closed_new = 1\n", encoding="utf-8")  # only Claude may see it
    stats = world.night()
    sent = {p.rsplit("```\n", 1)[-1].removesuffix("\n```").strip(): m for m, p, _ in world.w.sent[before:]}
    assert ours and set(sent.values()) == {GROK, NEON, HELIUM} and ours <= set(sent)
    assert len(sent) == len(world.w.sent) - before == stats.cached_new == 60
    assert sum(stats.arms[m]["delegated"] for m in CLAUDE) == len(ours) and stats.deferred_for_budget == 1
    _adds_up(stats)

    world.w.down, world.w.unreadable = {}, {}
    world.night()
    assert len(world.w.sent) == before + 61 == len(_got(world))  # the closed unit, and nothing twice


@pytest.mark.parametrize("one_model", [False, True])
def test_one_brief_server_error_costs_no_model_its_night(world, one_model: bool) -> None:
    world.w.once = {CLAUDE[0]: [503]}
    stats = br.prefetch_reviews(world.repos, poll_s=0) if one_model else world.night()
    assert stats.cached_new == 120 == len(world.w.sent) == len(_got(world))


def test_outside_spend_is_recorded_at_what_each_provider_bills(world) -> None:
    world.night()
    rows = get_ledger().rows_since(0)
    assert {r[1] for r in rows} == {br.LANE} and len(rows) == 120
    by = {r[2]: (r[4], r[5], r[6], round(r[7], 6)) for r in rows}
    assert by[GROK] == (1000, 500, 0, round((1000 * 2 + 500 * 6) / 1e6, 6))
    assert by[NEON] == (1000, 500, 1, round((1000 * 3 + 500 * 15) / 1e6 / 2, 6))


def test_a_reply_is_kept_without_the_models_thinking(world) -> None:
    world.night()
    with LLMClient().cache._conn as conn:
        assert {r[0] for r in conn.execute("SELECT response FROM reviews")} == {REPLY}


def test_a_dry_run_calls_no_model_and_prices_each_arm(world) -> None:
    stats = world.night(dry_run=True)
    assert world.w.sent == [] and stats.submitted == 0 and get_ledger().rows_since(0) == []
    assert set(stats.arms) == MODELS
    # Google's at the batch rate, xAI's at the full one: the output alone sets the least a unit can cost
    for m, usd in ((GROK, 5700 * 6 / 1e6), (HELIUM, 3600 * 7.5 / 1e6 / 2), (CLAUDE[0], 240 * 20 / 1e6 / 2)):
        assert usd < stats.arms[m]["dealt_usd"] / stats.arms[m]["dealt"] < usd * 1.9, m
    want = list(_dealt(world).values())
    for m, a in stats.arms.items():
        assert a["dealt"] == want.count(m) and a["estimated_usd"] == a["dealt_usd"] > 0 and a["sent"] == 0
        assert a["repos"] == (2 if m in CLAUDE and a["closed"] < a["dealt"] and a["closed"] else 1), m


def test_a_credential_in_the_code_is_screened_for_every_provider(world) -> None:
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    for i in range(60):
        (world.root / "open" / f"m{i}.py").write_text(f'open_{i} = "{secret}"\n', encoding="utf-8")
    world.night()
    assert {m for m, p, _ in world.w.sent if "open_" in p} >= {GROK, NEON, HELIUM}
    assert not any(secret in json.dumps(req) for _, _, req in world.w.sent)


def test_a_timed_out_xai_call_is_charged_and_not_repeated(world, monkeypatch) -> None:
    calls = []

    def slow(*a: Any, **k: Any) -> Any:
        calls.append(1)
        raise requests.ReadTimeout("slow")

    from auditor.retry import with_retries

    monkeypatch.setattr(outside_models, "with_retries", with_retries)
    with pytest.raises(requests.ReadTimeout):
        outside_models.xai_review(GROK, "medium", "open", "p" * 350, lane=br.LANE, note="n", post=slow,
                                  review_key="the-unit", readable=bool)
    assert len(calls) == 1
    assert get_ledger().rows_since(0)[0][7] == pytest.approx((100 * 2 + outside_models.MAX_OUTPUT_TOKENS * 6) / 1e6)
    assert _keys()[0].startswith("xai:") and _keys()[0].endswith(":the-unit")


def test_an_xai_reply_that_names_no_usage_is_charged_as_held(world) -> None:
    """Answered, so billed: a reply with no usage block (or a null one) is never a $0 row."""
    held = (100 * 2 + outside_models.MAX_OUTPUT_TOKENS * 6) / 1e6
    for n, usage in enumerate(({}, {"usage": None}, {"usage": {}}), 1):
        reply = {"choices": [{"message": {"content": "[]"}, "finish_reason": "stop"}], **usage}
        got = outside_models.xai_review(GROK, "medium", "open", "p" * 350, lane=br.LANE, note="n", review_key=f"u{n}",
                                        post=lambda *a, reply=reply, **k: _Resp(reply), readable=bool)
        assert got.text == "[]" and got.usd == pytest.approx(held)
        assert get_ledger().spent(br.LANE) == pytest.approx(n * held)
    assert all(k.startswith("xai:") for k in _keys()) and [k.rsplit(":", 1)[-1] for k in _keys()] == ["u1", "u2", "u3"]


def _keys() -> list[str]:
    with get_ledger()._conn as conn:
        return [r[0] for r in conn.execute("SELECT request_key FROM spend ORDER BY rowid")]


EARLY = "I'll inspect the helper and this test so I can judge whether the change is safe."


def _early_stop(req: dict[str, Any]) -> tuple[str, str]:
    return (EARLY if len(req["messages"]) == 1 else REPLY), "stop"


def _grok_ends(world: SimpleNamespace) -> list[tuple[str, str]]:
    mine = {d["key"] for d in _rows("deals") if d["model"] == GROK}
    return [(r["state"], r["why"]) for r in _rows("deal_nights") if r["key"] in mine]


def test_a_grok_reply_without_findings_is_asked_for_once_more(world) -> None:
    """It ends about one review in three with a sentence on what it would open next, as if it had tools."""
    world.w.grok = _early_stop
    stats = world.night()
    a = stats.arms[GROK]
    asked = [req["messages"] for m, _, req in world.w.sent if m == GROK]
    assert (a["reviewed"], a["failed"], a["asked_again"], a["sent"]) == (a["dealt"], 0, a["dealt"], a["dealt"]) and a["dealt"]
    assert [len(m) for m in asked].count(1) == [len(m) for m in asked].count(3) == a["dealt"]
    prompts = {m[0]["content"] for m in asked if len(m) == 1}
    for m in asked:
        if len(m) == 3:
            assert m[0]["content"] in prompts and m[1:] == [{"role": "assistant", "content": EARLY},
                                                            {"role": "user", "content": outside_models.ASK_AGAIN}]
    assert not any("response_format" in req for m, _, req in world.w.sent if m == GROK)
    assert set(_grok_ends(world)) == {("reviewed", "asked again")} and stats.arms[NEON]["asked_again"] == 0
    # both calls are charged to the unit, each on its own row
    keys = [k.split(":") for k in _keys() if k and k.startswith("xai:")]
    units = [k for _, _, k in keys]
    assert len({u for _, u, _ in keys}) == len(keys) == 2 * a["dealt"] and all(units.count(k) == 2 for k in units)
    assert a["cost_usd"] == pytest.approx(get_ledger().spent_by_provider()["xai"], abs=1e-3)
    assert world.night().already_cached == 120


@pytest.mark.parametrize(("reply", "answered"), [
    ("I'll open items[0] first", False), ("I'd return [] unless the helper checks it.", False),
    ("[]", True), ("```json\n[]\n```", True), (f"Here is what I found: {REPLY}", True)])
def test_brackets_in_a_sentence_are_no_answer_from_grok(world, reply: str, answered: bool) -> None:
    """The parser reads them as an array with no findings, and the unit would pass for clean."""
    world.w.grok = lambda req: (reply, "stop")
    a = world.night().arms[GROK]
    assert (a["reviewed"], a["failed"], a["asked_again"]) == ((a["dealt"], 0, 0) if answered else (0, a["dealt"], a["dealt"]))
    assert a["dealt"] > 0
    world.w.grok = lambda req: ((reply, "stop") if len(req["messages"]) == 1 else ("[]", "stop"))
    assert world.night().arms[GROK]["reviewed"] == (0 if answered else a["dealt"])  # a second ask that answers counts


@pytest.mark.parametrize(("grok", "calls", "why"), [
    (lambda req: (EARLY, "stop"), 2, "its answer couldn't be read, asked again"),
    (lambda req: (EARLY, "length"), 1, "its answer couldn't be read"),
])
def test_a_unit_is_asked_twice_at_most_and_never_after_a_reply_cut_off_by_length(
        world, grok: Any, calls: int, why: str) -> None:
    world.w.grok = grok
    stats = world.night()
    a = stats.arms[GROK]
    assert a["failed"] == a["dealt"] > 0 == a["delegated"] and set(_grok_ends(world)) == {("failed", why)}
    assert sum(m == GROK for m, _, _ in world.w.sent) == calls * a["dealt"]


@pytest.mark.parametrize("second", [401, 503, 500, requests.ReadTimeout("slow"), requests.ConnectTimeout("no"), "budget"])
def test_a_second_ask_that_fails_leaves_the_unit_failed_and_hands_nothing_over(world, monkeypatch, second: Any) -> None:
    """Its first call was sent and paid for."""
    monkeypatch.setattr(br, "XAI_WORKERS", 1)
    n = world.night(dry_run=True).arms[GROK]["dealt"]
    asked = [0]

    def grok(req: dict[str, Any]) -> tuple[str, str]:
        asked[0] += 1
        if asked[0] > 1:
            return REPLY, "stop"
        if second == "budget":
            world.limits({"spend.providers.xai_usd": 0})
        else:
            world.w.once = {GROK: [second]}
        return EARLY, "stop"

    world.w.grok = grok
    stats = world.night()
    a = stats.arms[GROK]
    ends = _grok_ends(world)
    assert sum(s == "failed" for s, _ in ends) == a["failed"] == 1 and n > 1
    if second == "budget":  # and the budget then stops the others, which were never sent
        assert (a["deferred"], a["delegated"]) == (n - 1, 0)
    else:
        assert a["reviewed"] == n - 1 and a["delegated"] == 0
    why = next(w for s, w in ends if s == "failed")  # not only in the log
    assert "no second answer: " in why and a["why"]
    assert ("the provider refused its API key (HTTP 401)" in why) == (second == 401)
    assert a["asked_again"] == (second in (500,) or isinstance(second, requests.ReadTimeout))
    _adds_up(stats)
    tried = next(d for d in _rows("deals") for r in _rows("deal_nights")
                 if r["key"] == d["key"] and d["model"] == GROK and r["state"] == "failed")
    assert [d["model"] for d in _rows("deals") if d["unit"] == tried["unit"]] == [GROK]


def test_one_review_that_cannot_be_stored_does_not_end_the_night(world, monkeypatch) -> None:
    from auditor.llm_cache import ReviewCache

    put, broken = ReviewCache.put, [1]

    def once(self: Any, key: str, model: str, text: str) -> None:
        if model == GROK and broken:
            broken.pop()
            raise OSError("disk full")
        put(self, key, model, text)

    monkeypatch.setattr(ReviewCache, "put", once)
    stats = world.night()
    a = stats.arms[GROK]
    assert (stats.cached_new, a["failed"], a["reviewed"], stats.errored) == (119, 1, a["dealt"] - 1, 1)
    assert [w for s, w in _grok_ends(world) if s == "failed"] == ["its answer couldn't be stored: OSError: disk full"]
    _adds_up(stats)


def test_what_grok_said_is_screened_before_it_is_sent_back(world) -> None:
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    world.w.grok = lambda req: ((f"I'll check {secret} first", "stop") if len(req["messages"]) == 1 else (REPLY, "stop"))
    assert world.night().arms[GROK]["asked_again"] > 0
    assert not any(secret in json.dumps(req) for _, _, req in world.w.sent)


def test_a_dead_key_is_named_in_the_record_without_the_key(world) -> None:
    world.w.down, world.w.says = {GROK: 400, NEON: 400}, "Incorrect API key provided: xai-ab***yz"
    stats = world.night()
    whys = {r["why"] for r in _rows("deal_nights") if r["state"] == "delegated"}
    assert len(whys) == 2 and all("the provider refused its API key (HTTP 400)" in w for w in whys)
    assert "refused its API key" in stats.arms[GROK]["why"] and "xai-ab" not in json.dumps([*whys, stats.arms])


def test_every_xai_charge_names_its_unit_and_a_unit_asked_twice_is_charged_twice(world) -> None:
    """What splits Grok's cost between its own units and the ones it took over."""
    world.w.down = {NEON: 503, HELIUM: 503}
    stats = world.night()
    assert stats.arms[GROK]["taken"] > 0
    charged = [k.split(":") for k in _keys() if k and k.startswith("xai:")]
    assert sorted(k for _, _, k in charged) == sorted(d["key"] for d in _rows("deals") if d["model"] == GROK)
    assert len({u for _, u, _ in charged}) == len(charged) == stats.arms[GROK]["sent"]
    before = get_ledger().spent(br.LANE)
    for _ in range(2):
        outside_models.xai_review(GROK, "medium", "open", "p", lane=br.LANE, note="n", review_key="same", readable=bool)
    each = (1000 * 2 + 500 * 6) / 1e6
    assert get_ledger().spent(br.LANE) - before == pytest.approx(2 * each)


class _Recorded(Exception):
    """The run is recorded: what follows (pack GC, metrics, GitHub lookups) isn't under test."""


def test_the_nightly_run_stores_findings_and_packs_that_name_their_model(world, monkeypatch) -> None:
    import auditor.agent_pack as ap
    import pipelines.nightly_repo_audit as nightly
    from tests.test_nightly_repo_audit_batch4 import _harness

    emit = ap.emit_packs_from_findings
    seen = _harness(world.root, monkeypatch, run_repo_audit)
    packs: list[Any] = []
    monkeypatch.setattr(ap, "emit_packs_from_findings", lambda f, **kw: packs.extend(emit(f, **kw)) or packs)
    monkeypatch.setattr("auditor.repo_resolver.resolve_repo_path", lambda r: Path(r.path))

    def recorded(*a: Any, **k: Any) -> None:
        raise _Recorded

    monkeypatch.setattr(nightly, "write_run_metadata", recorded)
    monkeypatch.setenv("AI_AUDIT_LLM_BATCH", "1")
    client = LLMClient()
    monkeypatch.setattr(client, "health_check", lambda: (True, ""))
    monkeypatch.setattr(nightly, "LLMClient", lambda *a, **k: client)
    nightly.load_ecosystem_config().repos = world.repos
    monkeypatch.setattr(br.time, "sleep", lambda s: None)
    with pytest.raises(_Recorded):
        nightly.run(job_models.plan(PLAN))

    meta = seen["meta"]
    assert meta.extra["review_mix"]["mix"] == "finders" and set(meta.extra["review_mix"]["arms"]) == MODELS
    assert "unreviewed_files" not in meta.extra and client.reviewers == ()
    want = _dealt(world)
    assert len(packs) == len(seen["stored"]) == 120
    for p in packs:
        path = Path(p.repo["path"]) / p.location["file_path"]
        assert p.provenance["found_by"]["model"] == want[path.read_text(encoding="utf-8").strip()]
    assert {p.provenance["found_by"]["model"] for p in packs} == MODELS
    assert {p.provenance["found_by"]["key"] for p in packs} == {r["key"] for r in _rows("deals")}
    assert meta.extra["review_mix"]["unrecorded"] == []


def test_a_pack_keeps_the_model_that_found_it_first(tmp_path: Path) -> None:
    from auditor.agent_pack import build_pack_from_finding, load_pack, write_pack
    from auditor.contracts import Finding

    def report(by: dict[str, Any] | None) -> dict[str, Any]:
        f = Finding(id="i", type="bug", severity="LOW", repo="r", file_path="a.py", line=1, title="t", description="d",
                    evidence="e", recommendation="x", source="llm", found_by=by)
        pack = build_pack_from_finding(f, run_id="1")
        write_pack(pack, tmp_path)
        return load_pack(tmp_path, pack.work_item_id)["provenance"]

    assert report({"model": GROK})["found_by"] == {"model": GROK}
    assert report({"model": NEON})["found_by"] == {"model": GROK}
    path = next(tmp_path.rglob("pack-*.y*ml"))
    old = yaml.safe_load(path.read_text(encoding="utf-8"))
    del old["provenance"]["found_by"]  # a pack from before findings named a model
    path.write_text(yaml.safe_dump(old), encoding="utf-8")
    assert "found_by" not in report({"model": NEON})  # not Neon's find: who made it is unknown


def test_the_cli_runs_the_jobs_mix_unless_a_model_is_named(world, monkeypatch, capsys) -> None:
    import cli

    def plan(*args: str) -> Any:
        return cli._batch_review_plan(cli._build_parser().parse_args(["repo-run", "--batch", *args]))

    monkeypatch.setenv("AI_AUDIT_LLM_MODEL", "claude-haiku-5-5")  # the merge audit's: it must not decide this job
    assert plan().mix.name == "finders" and "doesn't set this job's model" in capsys.readouterr().err
    assert (br.os.environ["AI_AUDIT_LLM_MODEL"], br.os.environ["AI_AUDIT_LLM_EFFORT"]) == (CLAUDE[0], "medium")
    p = plan("--model", CLAUDE[1], "--effort", "low")
    assert (p.mix, p.models, p.effort) == (None, (CLAUDE[1],), "low")
    assert "the finders mix is off" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="needs a Claude model"):
        plan("--model", GROK)
    monkeypatch.setenv("AI_AUDIT_LLM_PROVIDER", "ollama")
    assert plan() is None


@pytest.mark.parametrize("env", [
    {}, {"AI_AUDIT_BATCH_REVIEW_MODEL": CLAUDE[1]}, {"AI_AUDIT_BATCH_REVIEW_EFFORT": "low"},
    {"AI_AUDIT_LLM_MODEL": "claude-haiku-5-5", "AI_AUDIT_LLM_EFFORT": "high"},
    {"AI_AUDIT_BATCH_REVIEW_MODEL": GROK}, {"AI_AUDIT_LLM_PROVIDER": "ollama"},
])
def test_mix_show_and_the_batch_review_agree(world, monkeypatch, capsys, env: dict[str, str]) -> None:
    """What ``ai-audit mix show`` says runs is what ``repo-run --batch`` hands the review, whatever the environment."""
    import cli

    for k, v in {"AI_AUDIT_LLM_BATCH": "", "AI_AUDIT_SPEND_LANE": "audit_batch", **env}.items():  # the CLI sets these
        monkeypatch.setenv(k, v)

    def ai_audit(*argv: str) -> str:
        monkeypatch.setattr("sys.argv", ["ai-audit", *argv])
        cli.main()
        return capsys.readouterr().out

    shown = next(j for j in json.loads(ai_audit("mix", "show", "--json"))["jobs"] if j["job"] == PLAN)
    ran: list[Any] = []
    monkeypatch.setattr(cli, "run_repo_audit", lambda review_plan=None: ran.append(review_plan))
    if env.get("AI_AUDIT_BATCH_REVIEW_MODEL") == GROK:
        with pytest.raises(SystemExit) as stop:
            ai_audit("repo-run", "--batch")
        assert shown["refused"] and shown["refused"] in str(stop.value) and ran == []
        return
    ai_audit("repo-run", "--batch")
    if "AI_AUDIT_LLM_PROVIDER" in env:
        assert "nothing is batched" in shown["refused"] and ran == [None]
        return
    assert [str(p) for p in ran] == [shown["runs"]] and shown["refused"] == ""
    assert (ran[0].mix.name if ran[0].mix else None, ran[0].model or None) == (shown["mix"], shown["model"])
    got = json.loads(ai_audit("repo-run", "--batch", "--estimate"))
    assert got["runs"] == shown["runs"] and set(got["arms"]) == (set(ran[0].models) if ran[0].mix else set())


def test_mix_assign_names_the_model_the_night_sends_the_unit_to(world, monkeypatch, capsys) -> None:
    import cli

    world.night()
    got = _got(world)
    for i in range(12):
        monkeypatch.setattr("sys.argv", ["ai-audit", "mix", "assign", "finders", "open", f"x/../m{i}.py", "--json"])
        cli.main()
        assert [r["model"] for r in json.loads(capsys.readouterr().out)] == [got[f"open_{i} = {i}"]]
