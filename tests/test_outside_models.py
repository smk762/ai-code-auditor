"""Outside models (Gemini, Grok): public repos only, opsec-gated, a control with no vote,
recorded in the ledger, and a usage panel per provider whose key is set. Never calls an API."""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from auditor import finding_class_council as council
from auditor import finding_class_review as review
from auditor import outside_models as om
from auditor import public_scope
from auditor.providers import PROVIDERS, provider_of
from auditor.spend_ledger import BudgetExceeded, cost_usd, get_ledger
from wiki.batch import Result, StageStats

PUBLIC, PRIVATE = "argus-open", "argus-secret"


@pytest.fixture(autouse=True)
def _no_provider_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for p in PROVIDERS:
        monkeypatch.delenv(p.key_env, raising=False)
    monkeypatch.delenv("AI_AUDIT_FREE_TIER_PROVIDERS", raising=False)
    monkeypatch.delenv("AI_AUDIT_OUTSIDE_MODELS", raising=False)


@pytest.mark.parametrize("model,provider", [
    ("gemini/gemini-2.5-flash", "gemini"), ("gemini-2.5-pro", "gemini"), ("xai/grok-4", "xai"),
    ("grok-code-fast-1", "xai"), ("claude-opus-5-5", "anthropic"), ("anthropic/claude-haiku-5-5", "anthropic"),
    ("openai/gpt-4o", "openai"), ("ollama/qwen2.5-coder:7b", "local"), ("manual", "manual"), ("mystery", ""),
])
def test_provider_of(model: str, provider: str) -> None:
    assert provider_of(model) == provider


def test_free_tier_is_zero_and_paid_gemini_is_priced(monkeypatch: pytest.MonkeyPatch) -> None:
    paid = cost_usd("gemini-2.5-flash", 1_000_000, 1_000_000)
    assert paid == pytest.approx(0.30 + 2.50)
    monkeypatch.setenv("AI_AUDIT_FREE_TIER_PROVIDERS", "gemini")
    assert cost_usd("gemini-2.5-flash", 1_000_000, 1_000_000) == 0
    assert cost_usd("claude-haiku-5-5", 1_000_000, 0) == pytest.approx(0.10)  # only the listed provider


def scope(**kw) -> public_scope.PublicScope:
    vis = {PUBLIC: "public", PRIVATE: "private", "argus-unknown": None}
    return public_scope.PublicScope(visibility=vis.get, denylist=kw.pop("denylist", ["gandalf-box"]),
                          repos=list(vis), opted_in=kw.pop("opted_in", lambda r: True), **kw)


def test_scope_sends_only_clean_text_from_public_repos() -> None:
    s = scope()
    assert s.refusal(PUBLIC, "a plain finding") is None
    assert s.refusal(PRIVATE, "a plain finding") == "repo not public"
    assert s.refusal("argus-unknown", "x") == "repo not public"      # a failed lookup is private
    assert s.refusal("", "x") == "repo not public"
    assert s.refusal(PUBLIC, f"calls {PRIVATE} over http") == "opsec gate: private repo named"
    assert s.refusal(PUBLIC, "runs on gandalf-box") == "opsec gate: deny-listed term"
    assert s.refusal(PUBLIC, "reads /home/alice/.env") == "opsec gate: home or mount path"


def test_scope_fails_closed_without_a_denylist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for blank in ([], [""], [" ", "\t"]):
        with pytest.raises(ValueError):
            scope(denylist=blank)
    monkeypatch.setenv("AI_AUDIT_OPSEC_DENYLIST", str(tmp_path / "missing"))
    with pytest.raises(FileNotFoundError):
        public_scope.PublicScope(visibility=lambda r: "public", repos=[])


class FakePost:
    def __init__(self, text: str = "answer", status: int = 200, finish_reason: str | None = None):
        self.calls: list[dict] = []
        self.text, self.status, self.finish_reason = text, status, finish_reason

    def __call__(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "body": json, "headers": headers})
        resp = requests.Response()
        resp.status_code = self.status
        choice = {"message": {"content": self.text}}
        if self.finish_reason is not None:
            choice["finish_reason"] = self.finish_reason
        resp._content = (__import__("json").dumps({
            "choices": [choice],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 100}}).encode())
        return resp


def test_truncated_reply_is_not_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reply cut off at max_tokens (finish_reason "length") is returned but never cached: the next call asks again."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    post = FakePost(text='{"partial": ', finish_reason="length")
    c = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    assert c.complete("S", "U", max_tokens=100) == '{"partial": '
    assert c.complete("S", "U", max_tokens=100) == '{"partial": '
    assert len(post.calls) == 2 and c.cached == 0
    again = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    again.complete("S", "U", max_tokens=100)
    assert len(post.calls) == 3                      # nothing truncated reached the cache file
    assert not (tmp_path / "outside-gemini-gemini-2.5-flash.json").exists()


def test_complete_reply_is_still_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    post = FakePost(text="whole answer", finish_reason="stop")
    c = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    assert c.complete("S", "U") == "whole answer" and c.complete("S", "U") == "whole answer"
    assert len(post.calls) == 1 and c.cached == 1


def test_client_records_caches_and_skips_the_budget_on_a_free_tier(monkeypatch, tmp_path, set_limits) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("AI_AUDIT_FREE_TIER_PROVIDERS", "gemini")
    set_limits({"spend.lanes.classes_usd": 0})           # a spent lane
    post = FakePost()
    c = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    assert c.complete("S", "U", note="n") == "answer"
    assert c.complete("S", "U") == "answer"                            # cached: one call
    assert len(post.calls) == 1 and c.sent == 1 and c.cached == 1
    call = post.calls[0]
    assert call["url"] == om.ENDPOINTS["gemini"] and call["body"]["model"] == "gemini-2.5-flash"
    assert call["headers"]["Authorization"] == "Bearer k"
    rows = get_ledger().rows_since(0)
    assert [(r[1], r[2], r[4], r[5], r[7]) for r in rows] == [("classes", "gemini-2.5-flash", 1000, 100, 0.0)]
    # a fresh client reads the cache from disk
    again = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    assert again.complete("S", "U") == "answer" and len(post.calls) == 1


def test_a_paid_outside_call_respects_the_lane_budget(monkeypatch, tmp_path, set_limits) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    set_limits({"spend.lanes.classes_usd": 0})
    post = FakePost()
    c = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    with pytest.raises(BudgetExceeded):
        c.complete("S", "U")
    assert post.calls == []


def test_no_key_no_call_and_an_empty_reply_is_not_cached(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)  # a host running outside models exports it
    post = FakePost(text="")
    c = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        c.complete("S", "U")
    assert post.calls == []
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    c.complete("S", "U")
    c.complete("S", "U")
    assert len(post.calls) == 2


def test_configured_models_need_their_key(monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_OUTSIDE_MODELS", "gemini/gemini-2.5-flash, xai/grok-4, openai/gpt-4o")
    assert om.configured_models() == []
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("OPENAI_API_KEY", "k")                           # no outside endpoint for it
    assert om.configured_models() == ["gemini/gemini-2.5-flash"]


# ── the council control ──────────────────────────────────────────────────────

class AgreeRunner:
    def run(self, stage, requests):
        out = {}
        for req in requests:
            n = req.params["messages"][0]["content"].count("## Finding")
            out[req.custom_id] = Result(req.custom_id, stop_reason="end_turn", text=json.dumps(
                {"verdicts": [{"i": i, "verdict": "agree"} for i in range(n)]}))
        return out, StageStats(requested=len(requests), cost_usd=0.0)


class FakeOutside:
    model = "gemini/gemini-2.5-flash"

    def __init__(self):
        self.seen: list[str] = []
        self.sent = self.cached = 0

    def complete(self, system, user, *, note=""):
        self.seen.append(user)
        self.sent += 1
        n = user.count("## Finding")
        return json.dumps({"verdicts": [{"i": i, "verdict": "disagree", "better": "ssrf"} for i in range(n)]})


def _pack(d: Path, pid: str, repo: str, snippet: str = "x = 1") -> None:
    root = f"/home/someone/mirrors/{repo}"                              # packs cite mirror paths
    (d / f"{pid}.yaml").write_text(json.dumps({
        "repo": {"name": repo, "path": root},
        "location": {"file_path": f"{root}/src/a.py", "code_snippet": snippet},
        "narrative": {"description": f"finding {pid}"}}))


def test_outside_sees_public_clean_items_only_and_never_votes(tmp_path: Path) -> None:
    _pack(tmp_path, "pub", PUBLIC)
    _pack(tmp_path, "priv", PRIVATE)
    _pack(tmp_path, "leaky", PUBLIC, snippet=f"requests.get(f'http://{PRIVATE}/x')")
    gold = [{"id": i, "title": i.upper(), "label": "logic_error", "set": "test"} for i in ("pub", "priv", "leaky")]
    outside = FakeOutside()
    out = council.run(gold, tmp_path, tmp_path, runner_factory=AgreeRunner, directory=tmp_path,
                      outside=[outside], scope=scope())
    # the council's decisions and the review log are the Claude members' alone
    assert out["outcomes"] == {"confirmed": 3}
    assert {k: r["council"] for k, r in review.load_reviews(tmp_path).items()} == {
        "pub": "confirmed", "priv": "confirmed", "leaky": "confirmed"}
    # only the clean public finding was sent
    assert len(outside.seen) == 1
    sent = outside.seen[0]
    assert "finding pub" in sent and "finding priv" not in sent and PRIVATE not in sent
    assert "Code (src/a.py)" in sent and "/home/" not in sent           # made repo-relative, then gated
    o = out["outside"]["gemini/gemini-2.5-flash"]
    assert o["eligible"] == 1 and o["skipped"] == {"repo not public": 1, "opsec gate: private repo named": 1}
    assert o["agreement"] == 0.0 and o["decisions"][0]["final"] == "ssrf"


def test_duplicate_outside_model_fails_before_either_client_is_sent(tmp_path: Path, monkeypatch) -> None:
    """``eval classes --council --outside`` builds one client per ``AI_AUDIT_OUTSIDE_MODELS`` name.

    The same model twice (two endpoints, or the name repeated) must not be billed and then dropped
    when ``run_outside`` keys its summary by ``client.model``.
    """
    import cli

    monkeypatch.setenv("AI_AUDIT_EVAL_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_OUTSIDE_MODELS", "gemini/gemini-2.5-flash,gemini/gemini-2.5-flash")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(cli, "_output_dir_default", lambda: str(tmp_path))
    (tmp_path / "finding_classes_test.jsonl").write_text(
        json.dumps({"id": "pub", "title": "PUB", "label": "logic_error", "set": "test"}) + "\n",
        encoding="utf-8")
    packs = tmp_path / "agent_packs"
    packs.mkdir()
    _pack(packs, "pub", PUBLIC)

    sent: list[FakeOutside] = []

    class _RecordingClient(FakeOutside):
        def __init__(self, model, cache_dir, *, lane, pace_s=None, post=None):
            super().__init__()
            self.model = model
            sent.append(self)

    class _CouncilRunner:
        def __init__(self, *args, **kwargs):
            pass

        def run(self, stage, requests):
            return AgreeRunner().run(stage, requests)

    monkeypatch.setattr(om, "OutsideClient", _RecordingClient)
    # scope() builds a real PublicScope; patching the class to call scope() recurses.
    real_scope = public_scope.PublicScope
    monkeypatch.setattr(public_scope, "PublicScope", lambda *a, **k: real_scope(
        visibility={PUBLIC: "public", PRIVATE: "private", "argus-unknown": None}.get,
        denylist=["gandalf-box"], repos=[PUBLIC, PRIVATE, "argus-unknown"], opted_in=lambda r: True))
    monkeypatch.setattr("wiki.batch.Runner", _CouncilRunner)

    with pytest.raises(ValueError, match="duplicate outside model"):
        cli._run_eval_classes(cli._build_parser().parse_args(["eval", "classes", "--council", "--outside"]))
    assert sent and all(c.sent == 0 for c in sent)


def test_outside_final() -> None:
    assert council.outside_final("ssrf", {"verdict": "agree", "better": "", "why": ""}) == "ssrf"
    assert council.outside_final("ssrf", {"verdict": "disagree", "better": "injection", "why": ""}) == "injection"
    assert council.outside_final("ssrf", {"verdict": "disagree", "better": "", "why": ""}) is None
    assert council.outside_final("ssrf", {"verdict": "unclear", "better": "", "why": ""}) is None
    assert council.outside_final("ssrf", None) is None


# ── usage panels ─────────────────────────────────────────────────────────────

def test_a_provider_panel_shows_only_with_a_key_or_spend(monkeypatch) -> None:
    from auditor.usage_dashboard import usage_data

    get_ledger().record("audit", "claude-haiku-5-5", 1000, 10)
    assert [p["id"] for p in usage_data("7d")["providers"]] == ["anthropic"]   # spend, no key: still shown
    assert usage_data("7d")["providers"][0]["key_set"] is False

    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("AI_AUDIT_FREE_TIER_PROVIDERS", "gemini")
    ids = [p["id"] for p in usage_data("7d")["providers"]]
    assert ids == ["anthropic", "gemini"]                                       # key set, no calls yet
    get_ledger().record("classes", "gemini-2.5-flash", 2000, 200, note="classes:council-outside:v1")
    gem = usage_data("7d")["providers"][1]
    assert gem["free_tier"] and gem["month"]["calls"] == 1 and gem["month"]["cost"] == 0
    assert gem["today_calls"] == 1 and gem["models"][0]["model"] == "gemini-2.5-flash"
    assert "xai" not in ids and "openai" not in ids


def test_a_path_outside_the_packs_own_repo_is_still_refused(tmp_path: Path) -> None:
    _pack(tmp_path, "pub", PUBLIC, snippet="open('/home/someone/mirrors/argus-other/x')")
    gold = [{"id": "pub", "title": "T", "label": "logic_error", "set": "test"}]
    out = council.run(gold, tmp_path, tmp_path, runner_factory=AgreeRunner, directory=tmp_path,
                      outside=[FakeOutside()], scope=scope())
    assert out["outside"]["gemini/gemini-2.5-flash"]["skipped"] == {"opsec gate: home or mount path": 1}


@pytest.mark.parametrize("usage,billed", [
    ({"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}, (100, 50)),   # reasoning included
    ({"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 450}, (100, 350)),  # reasoning outside it
    ({"prompt_tokens": 100, "completion_tokens": 50}, (100, 50)),
    ({}, (0, 0)),
])
def test_reasoning_tokens_are_billed_once(usage, billed) -> None:
    assert om.billed_tokens(usage) == billed


def test_the_trialled_grok_models_are_priced() -> None:
    assert cost_usd("grok-4.7", 1_000_000, 1_000_000) == pytest.approx(8.00)
    assert cost_usd("xai/grok-4.20-0309-reasoning", 1_000_000, 1_000_000) == pytest.approx(3.75)


def test_a_scheduled_price_change_applies_from_its_date() -> None:
    from datetime import date

    from auditor.spend_ledger import model_rates

    assert model_rates("gemini/gemini-3.8-flash", date(2026, 12, 31)) == (0.75, 3.75)
    assert model_rates("gemini-3.8-flash", date(2027, 1, 1)) == (1.50, 7.50)


def test_a_paid_outside_call_holds_its_worst_case_until_recorded(monkeypatch, tmp_path) -> None:
    """#411: while the call runs, its max_tokens worst case is reserved, so another process can't spend it."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    seen: list[float] = []

    class Watching(FakePost):
        def __call__(self, *a, **k):
            seen.append(get_ledger().reserved("classes", provider="gemini"))
            return super().__call__(*a, **k)

    c = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=Watching())
    c.complete("S", "U", max_tokens=8000)
    assert seen and seen[0] > 0
    assert get_ledger().reserved("classes") == 0


def test_a_timed_out_paid_attempt_is_charged_its_worst_case(monkeypatch, tmp_path) -> None:
    """A read timeout may still be billed: the ledger gets the worst case for it, and the retry's real usage."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr("auditor.retry.time.sleep", lambda s: None)

    class Flaky(FakePost):
        def __call__(self, *a, **k):
            if not self.calls:
                self.calls.append({})
                raise requests.ReadTimeout("slow")
            return super().__call__(*a, **k)

    c = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=Flaky())
    assert c.complete("S", "U", max_tokens=8000) == "answer"
    rows = get_ledger().rows_since(0)
    assert sorted((r[4], r[5]) for r in rows) == [(0, 8000), (1000, 100)]


def test_an_unreadable_cache_reads_as_empty(monkeypatch, tmp_path) -> None:
    """pack fd580aa2b1: a corrupt cache file must not make every client construction raise."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("AI_AUDIT_FREE_TIER_PROVIDERS", "gemini")
    (tmp_path / "outside-gemini-gemini-2.5-flash.json").write_text('{"half": ', encoding="utf-8")
    post = FakePost()
    c = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    assert c.complete("S", "U") == "answer" and len(post.calls) == 1
    again = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    assert again.complete("S", "U") == "answer" and len(post.calls) == 1  # the rewritten cache is whole


def test_two_clients_on_one_cache_keep_each_others_replies(monkeypatch, tmp_path) -> None:
    """pack fd580aa2b1: the last writer must not drop what another process cached since it read the file."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("AI_AUDIT_FREE_TIER_PROVIDERS", "gemini")
    post = FakePost()
    a = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    b = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    a.complete("S", "from a")
    b.complete("S", "from b")
    assert len(post.calls) == 2
    fresh = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    assert fresh.complete("S", "from a") == "answer" and fresh.complete("S", "from b") == "answer"
    assert len(post.calls) == 2 and fresh.cached == 2
    assert not list(tmp_path.glob("*.tmp"))


def test_budget_check_hold_and_record_name_the_same_model(monkeypatch, tmp_path) -> None:
    """pack f9e1e56d3d: the ledger is checked, held and charged for one model id, the full one."""
    seen: dict[str, list[str]] = {"check": [], "hold": [], "record": []}
    costs: list[float] = []

    class Ledger:
        def check(self, lane, model=None):
            seen["check"].append(model)

        @__import__("contextlib").contextmanager
        def hold(self, lane, usd, *, model=None):
            seen["hold"].append(model)
            yield

        def record_usage_or_refuse(self, lane, model, usage, **kw):
            seen["record"].append(model)
            costs.append(cost_usd(model, usage["input_tokens"], usage["output_tokens"]))

    monkeypatch.setattr(om, "get_ledger", Ledger)
    monkeypatch.setenv("XAI_API_KEY", "k")
    c = om.OutsideClient("xai/mystery-1", tmp_path, lane="classes", pace_s=0, post=FakePost())
    c.complete("S", "U")
    assert seen == {"check": ["xai/mystery-1"], "hold": ["xai/mystery-1"], "record": ["xai/mystery-1"]}
    # on a free tier, a model whose bare name doesn't say its provider is still charged $0
    monkeypatch.setenv("AI_AUDIT_FREE_TIER_PROVIDERS", "xai")
    free = om.OutsideClient("xai/mystery-1", tmp_path / "free", lane="classes", pace_s=0, post=FakePost())
    free.complete("S", "U")
    assert costs[-1] == 0.0 and free.last["cost"] == 0.0


def test_a_model_name_with_a_slash_caches_and_a_failed_save_keeps_the_reply(monkeypatch, tmp_path) -> None:
    """pack 037c70daad: a '/' in the name must not point the cache into a missing directory, and a cache
    write that fails must not lose a reply already paid for."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("AI_AUDIT_FREE_TIER_PROVIDERS", "gemini")
    post = FakePost()
    c = om.OutsideClient("gemini/models/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    assert c.complete("S", "U") == "answer" and len(post.calls) == 1
    assert c._cache_path.parent == tmp_path
    again = om.OutsideClient("gemini/models/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    assert again.complete("S", "U") == "answer" and len(post.calls) == 1

    writes = {"n": 0}

    def broken(*a, **k):
        writes["n"] += 1
        raise OSError("disk full")

    monkeypatch.setattr(om, "atomic_write_text", broken)
    reply = again.complete("S", "other")
    # the patch must actually run: a save through another name would still return the reply
    assert writes["n"] == 1
    assert reply == "answer" and len(post.calls) == 2


# ── a call that was paid for but couldn't be recorded ────────────────────────

def _unwritable(monkeypatch: pytest.MonkeyPatch) -> None:
    def record(*_: object, **__: object) -> float:
        raise OSError("disk full")

    monkeypatch.setattr(type(get_ledger()), "record", record)


def test_an_unrecorded_outside_call_keeps_its_answer_and_stops_the_next(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    _unwritable(monkeypatch)
    post = FakePost(finish_reason="stop")
    c = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    assert c.complete("S", "one") == "answer"
    with pytest.raises(BudgetExceeded, match="couldn't record"):
        c.complete("S", "two")
    assert len(post.calls) == 1


def test_an_unrecorded_timeout_stops_the_next_call(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr("auditor.retry.time.sleep", lambda s: None)
    _unwritable(monkeypatch)

    def post(*_: object, **__: object) -> None:
        raise requests.ReadTimeout("slow")

    c = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    with pytest.raises(requests.ReadTimeout):
        c.complete("S", "one")
    with pytest.raises(BudgetExceeded, match="couldn't record"):
        c.complete("S", "two")


def test_the_next_page_of_batches_is_asked_for_by_its_exact_token(monkeypatch) -> None:
    """Else a batch on a later page isn't found, and is sent and paid for again."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    token = "a+b/c=&pageSize=1#d"
    pages = {"": {"operations": [{"name": "batches/1", "metadata": {"displayName": "other"}}], "nextPageToken": token},
             token: {"operations": [{"name": "batches/2", "metadata": {"displayName": "mine"}}]}}

    def get(url: str, **_: object) -> requests.Response:
        asked = parse_qs(urlsplit(url).query).get("pageToken", [""])[0]
        resp = requests.Response()
        resp.status_code = 200 if asked in pages else 400
        resp._content = json.dumps(pages.get(asked, {})).encode()
        return resp

    assert om.GeminiBatches(get=get).find("mine") == "batches/2"
