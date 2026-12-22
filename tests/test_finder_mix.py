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

PLAN = "batch_review"
REPLY = '[{"title": "found it", "severity": "LOW", "description": "d", "line": 1}]'
CLAUDE = ("claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5", "claude-sonnet-5-6")
GROK, NEON, HELIUM = "grok-4.7", "gemini-4-neon", "gemini-helium"
MODELS = {*CLAUDE, GROK, NEON, HELIUM}


class _Resp:
    def __init__(self, body: dict[str, Any], status: int = 200) -> None:
        self.body, self.status_code = body, status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self) -> dict[str, Any]:
        return self.body


class _World:
    """The providers. ``sent``: (model, prompt, the request) of every review asked of any of them."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict[str, Any]]] = []
        self.claude: dict[str, list[dict[str, Any]]] = {}
        self.gemini: dict[str, list[dict[str, Any]]] = {}
        self.gemini_running = False
        self.down: set[str] = set()  # models that refuse every request
        self.messages = SimpleNamespace(batches=self, create=self._no_sync)

    def _no_sync(self, **kw: Any) -> Any:
        raise AssertionError("a sync Claude call")

    # Anthropic
    def create(self, *, requests: list[dict[str, Any]]) -> Any:
        model = requests[0]["params"]["model"]
        if model in self.down:
            raise RuntimeError("overloaded")
        for r in requests:
            text = "".join(b["text"] for b in r["params"]["messages"][0]["content"])
            self.sent.append((r["params"]["model"], text, r["params"]))
        bid = f"msgbatch_{len(self.claude)}"
        self.claude[bid] = requests
        return SimpleNamespace(id=bid)

    def retrieve(self, bid: str) -> Any:
        assert bid in self.claude, f"{bid} asked of the wrong provider"
        return SimpleNamespace(processing_status="ended", request_counts=SimpleNamespace(processing=0))

    def results(self, bid: str) -> Any:
        for r in self.claude[bid]:
            yield SimpleNamespace(custom_id=r["custom_id"], result=SimpleNamespace(
                type="succeeded", message=SimpleNamespace(
                    model=r["params"]["model"], content=[SimpleNamespace(type="text", text=REPLY)],
                    usage=SimpleNamespace(input_tokens=1000, output_tokens=100))))

    # xAI and Google
    def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float) -> _Resp:
        if "x.ai" in url:
            if json["model"] in self.down:
                return _Resp({}, 400)
            self.sent.append((json["model"], json["messages"][0]["content"], json))
            return _Resp({"id": f"r{len(self.sent)}", "choices": [{"message": {"content": REPLY}}],
                          "usage": {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1500}})
        model = url.rsplit("/", 1)[-1].removesuffix(":batchGenerateContent")
        if model in self.down:
            return _Resp({}, 400)
        reqs = json["batch"]["inputConfig"]["requests"]["requests"]
        for r in reqs:
            self.sent.append((model, r["request"]["contents"][0]["parts"][0]["text"], r["request"]))
        bid = f"batches/{len(self.gemini)}"
        self.gemini[bid] = reqs
        return _Resp({"name": bid, "metadata": {"state": "BATCH_STATE_PENDING"}})

    def get(self, url: str, *, headers: dict[str, str], timeout: float) -> _Resp:
        bid = "batches/" + url.rsplit("/", 1)[-1]
        if self.gemini_running:
            return _Resp({"name": bid, "metadata": {"state": "BATCH_STATE_RUNNING",
                                                    "batchStats": {"pendingRequestCount": "3"}}})
        out = [{"metadata": r["metadata"], "response": {
            "candidates": [{"content": {"parts": [{"text": "thinking", "thought": True}, {"text": REPLY}]}}],
            "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 50, "thoughtsTokenCount": 450,
                              "totalTokenCount": 1500}}} for r in self.gemini[bid]]
        return _Resp({"name": bid, "done": True, "metadata": {"state": "BATCH_STATE_SUCCEEDED"},
                      "response": {"inlinedResponses": {"inlinedResponses": out}}})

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

    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: SimpleNamespace(messages=w.messages))
    monkeypatch.setattr(requests, "post", w.post)
    monkeypatch.setattr(requests, "get", w.get)
    monkeypatch.setattr(outside_models, "with_retries", lambda f, **kw: f())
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
        outside_models.xai_review(GROK, "medium", "closed", "p", lane=br.LANE, note="n")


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


def test_a_second_run_the_same_night_deals_a_failed_unit_the_same_way(world) -> None:
    world.w.down = {GROK, NEON, CLAUDE[1]}
    stats = world.night()
    want = _dealt(world)
    lost = {t for t, m in want.items() if m in world.w.down}
    assert set(_got(world)) == set(want) - lost  # nobody else was handed them
    for m in world.w.down:
        a = stats.arms[m]
        assert a["dealt"] > 0 and a["reviewed"] == 0 and a["why"], m
        assert a["deferred"] + a["failed"] == a["dealt"], m
    assert stats.arms[GROK]["failed"] < stats.arms[GROK]["dealt"] or stats.arms[GROK]["dealt"] <= br.XAI_WORKERS + br.XAI_MAX_FAILURES
    world.w.down, before = set(), len(world.w.sent)
    world.night()
    again = {p.rsplit("```\n", 1)[-1].removesuffix("\n```").strip(): m for m, p, _ in world.w.sent[before:]}
    assert again == {t: want[t] for t in lost}


@pytest.mark.parametrize(("limit", "models"), [
    ({"spend.finder_night_usd.gemini": 0.06}, {NEON, HELIUM}),
    ({"spend.finder_night_usd.xai": None}, {GROK}),
    ({"spend.providers.xai_usd": 0}, {GROK}),
])
def test_a_model_out_of_budget_leaves_its_units_for_another_night(world, limit: dict[str, Any], models: set[str]) -> None:
    world.limits(limit)
    stats = world.night()
    want, got = _dealt(world), _got(world)
    assert all(got[t] == want[t] for t in got)
    missing = set(want) - set(got)
    assert missing and {want[t] for t in missing} <= models
    for m in models:
        assert stats.arms[m]["deferred"] > 0 and "used up" in stats.arms[m]["why"]
    assert all(stats.arms[m]["deferred"] == 0 for m in MODELS - models)
    world.limits(dict.fromkeys(limit, 50))
    world.night()
    assert _got(world) == want


def _rows(table: str) -> list[dict[str, Any]]:
    import sqlite3

    with sqlite3.connect(LLMClient().cache.path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(f"SELECT rowid, * FROM {table} ORDER BY rowid")]


def test_every_unit_dealt_is_recorded_with_how_each_night_ended_for_it(world) -> None:
    """What the models' comparison is read from. An arm that runs out reviews the risky units first, so without the
    units it left, and which were risky, it would be judged on a different set than the others."""
    for i in range(0, 60, 4):
        (world.root / "open" / f"m{i}.py").write_text(f"password_{i} = {i}\n", encoding="utf-8")
    world.night(dry_run=True)
    assert _rows("deals") == _rows("deal_nights") == []
    world.w.down, world.w.gemini_running = {GROK, CLAUDE[1]}, True
    world.limits({"scan.outside_batch_max_wait_s": 1, "spend.finder_night_usd.gemini": 0.2})
    stats = world.night()
    deals, first = {d["key"]: d for d in _rows("deals")}, _rows("deal_nights")
    texts = {t: m for t, m in _dealt(world).items()}
    assert len(deals) == len(first) == len({r["key"] for r in first}) == 120  # sent or not, one row each
    assert sorted(d["model"] for d in deals.values()) == sorted(texts.values())
    assert sum(d["risky"] for d in deals.values()) == 15 == sum(t.startswith("password") for t in texts)
    assert sorted(d["chars"] for d in deals.values()) == sorted(
        len(u.raw_text) for r in world.repos for f in br.scan_repo(r) for u in br.extract_code_units(r.name, f))
    for m, a in stats.arms.items():
        ends = [r for r in first if deals[r["key"]]["model"] == m]
        for state in ("deferred", "reviewed", "failed", "running"):
            assert sum(r["state"] == state for r in ends) == a[state], (m, state)
        assert all(r["why"] for r in ends if r["state"] in ("deferred", "failed")), m
    assert {r["state"] for r in first} == {"deferred", "reviewed", "failed", "running"}

    world.w.down, world.w.gemini_running = set(), False
    world.limits({"spend.finder_night_usd.gemini": 50})
    world.night()
    rows = _rows("deal_nights")
    assert rows[:120] == first  # append-only
    owed = {r["key"] for r in first if r["state"] != "reviewed"}
    assert {r["key"] for r in rows[120:]} == owed and len(rows) == 120 + len(owed)
    assert {r["state"] for r in rows[120:]} == {"reviewed"}
    again = {d["key"]: d for d in _rows("deals")}
    assert {k: d["dealt_at"] for k, d in again.items()} == {k: d["dealt_at"] for k, d in deals.items()}


@pytest.mark.parametrize("table", ["deals", "deal_nights"])
def test_a_record_that_cannot_be_written_is_reported_and_stops_no_review(world, caplog, table: str) -> None:
    import sqlite3

    with sqlite3.connect(LLMClient().cache.path) as conn:
        conn.execute(f"CREATE TRIGGER t BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'disk full'); END")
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
        outside_models.xai_review(GROK, "medium", "open", "p" * 350, lane=br.LANE, note="n", post=slow)
    assert len(calls) == 1
    assert get_ledger().rows_since(0)[0][7] == pytest.approx((100 * 2 + outside_models.MAX_OUTPUT_TOKENS * 6) / 1e6)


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
