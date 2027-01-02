"""The Haiku ``audit`` lane on Message Batches.

A background audit (the merge refresh, ``POST /audit/diff`` with ``background``) sends its review-cache misses as
one batch under the sync call's own request and key, reserves it in the ``audit`` lane, and reports itself waiting;
a later refresh harvests the replies into the cache at the batch rate. A merge waiting on its batch never uses up
``merge_retry_max`` and never trips the watchdog; a unit a batch already tried gets one sync call."""
from __future__ import annotations

import logging
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import auditor.batch_review as br
from auditor import diff_auditor, merge_state, watchdog
from auditor.config import ModelProviderConfig
from auditor.contracts import CodeUnit
from auditor.llm_client import BatchQueue, LLMClient
from auditor.spend_ledger import SpendLedger, get_ledger
from tests.api_config import patch_api_config

MODEL = "claude-haiku-5-5"


def _unit(path: str = "/m/r/a.py", sym: str = "f") -> CodeUnit:
    return CodeUnit(id=f"r:{path}:{sym}", repo="r", file_path=path, symbol=sym, kind="function",
                    language="python", start_line=1, end_line=2, raw_text=f"def {sym}():\n    return 1\n")


class _SDK:
    """The Anthropic SDK's surface the audit lane uses: one sync call, and Message Batches."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []  # sync calls
        self.batches_sent: list[list[dict[str, Any]]] = []
        self.status = "in_progress"
        self.replies: dict[str, str] = {}  # custom_id -> text; a request without one errored
        self.stop = "end_turn"  # why each batched reply ended
        self.create_error: Exception | None = None
        self.held_at_send = 0.0  # what the audit lane had on hold when a batch was sent
        self.messages = SimpleNamespace(create=self._create, batches=self)
        self.with_options = lambda **kw: self

    def _create(self, **kw: Any) -> Any:
        self.sent.append(kw)
        return SimpleNamespace(usage=SimpleNamespace(input_tokens=100, output_tokens=10), stop_reason="end_turn",
                               model=kw["model"], content=[SimpleNamespace(type="text", text="[]")])

    def create(self, *, requests: list[dict[str, Any]]) -> Any:
        self.held_at_send = get_ledger().reserved("audit")
        if self.create_error is not None:
            raise self.create_error
        self.batches_sent.append(requests)
        return SimpleNamespace(id=f"msgbatch_{len(self.batches_sent)}")

    def retrieve(self, batch_id: str) -> Any:
        n = int(batch_id.rsplit("_", 1)[1])
        reqs = self.batches_sent[n - 1] if 0 < n <= len(self.batches_sent) else []
        if self.status == "ended":  # an ended batch has nothing left processing, and every request accounted for
            succeeded = sum(1 for r in reqs if r["custom_id"] in self.replies)
            counts = SimpleNamespace(processing=0, succeeded=succeeded, errored=len(reqs) - succeeded,
                                     canceled=0, expired=0)
        else:  # still running: every request is in flight
            counts = SimpleNamespace(processing=len(reqs), succeeded=0, errored=0, canceled=0, expired=0)
        return SimpleNamespace(processing_status=self.status, request_counts=counts)

    def results(self, batch_id: str):
        for r in self.batches_sent[int(batch_id.rsplit("_", 1)[1]) - 1]:
            text = self.replies.get(r["custom_id"])
            if text is None:
                yield SimpleNamespace(custom_id=r["custom_id"], result=SimpleNamespace(type="errored"))
                continue
            msg = SimpleNamespace(model=MODEL, stop_reason=self.stop, content=[SimpleNamespace(type="text", text=text)],
                                  usage=SimpleNamespace(input_tokens=100, output_tokens=10))
            yield SimpleNamespace(custom_id=r["custom_id"], result=SimpleNamespace(type="succeeded", message=msg))


def test_the_fake_batch_reports_its_counts_the_way_the_api_does() -> None:
    """A batch the fake calls ended has nothing processing: counts follow the status, as the real API's do."""
    sdk = _SDK()
    sdk.create(requests=[{"custom_id": "a", "params": {}}, {"custom_id": "b", "params": {}}])

    running = sdk.retrieve("msgbatch_1")  # still in_progress
    assert running.request_counts.processing == 2 and running.request_counts.succeeded == 0

    sdk.status, sdk.replies = "ended", {"a": "[]"}  # one answered, one errored
    ended = sdk.retrieve("msgbatch_1")
    assert ended.request_counts.processing == 0
    assert (ended.request_counts.succeeded, ended.request_counts.errored) == (1, 1)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE", "1")
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("AI_AUDIT_LLM_EFFORT", "low")
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "spend.db"))
    monkeypatch.setattr("auditor.model_outage.pause", lambda s: None)
    return tmp_path


def _client(sdk: _SDK) -> LLMClient:
    c = LLMClient(provider_config=ModelProviderConfig(provider="anthropic", model=MODEL, endpoint=""),
                  repo_briefing="## Repo Context\n**r**")
    c._anthropic = sdk
    return c


def _spend(env: Path) -> list[tuple[Any, ...]]:
    return SpendLedger(env / "spend.db")._conn.execute("SELECT lane, model, batch, note FROM spend").fetchall()


def test_a_batched_review_is_the_sync_request_under_the_sync_key(env: Path) -> None:
    sdk = _SDK()
    queued = _client(sdk)
    queued.batch_queue = BatchQueue()
    assert queued.analyze_code(_unit(), "/m/r") == []
    assert sdk.sent == []  # nothing called now
    ((key, params),) = queued.batch_queue.items.items()

    sync = _client(sdk)
    sync.analyze_code(_unit(), "/m/r")
    assert sdk.sent == [params]  # the same request, sent now or in a batch
    assert key == sync.cache_key(_unit())
    assert sync.cache is not None and sync.cache.get(key) == "[]"  # the sync call caches under the batched key


@pytest.mark.parametrize(("stop", "reviewed"), [("max_tokens", False), ("end_turn", True)])
def test_a_batched_reply_cut_off_at_its_limit_is_billed_and_no_review(env: Path, stop: str, reviewed: bool) -> None:
    sdk = _SDK()
    first = _client(sdk)
    q = first.batch_queue = br.audit_queue(first)
    first.analyze_code(_unit(), "/m/r")
    br.submit_queue(first, q)
    (req,) = sdk.batches_sent[0]
    # it reads as a clean review, so only the stop reason tells
    sdk.status, sdk.stop, sdk.replies = "ended", stop, {req["custom_id"]: "Checked it all: []"}
    later = _client(sdk)
    br.audit_queue(later)  # harvests what has ended
    assert later.cache is not None
    assert (later.cache.get(req["custom_id"]) is not None) is reviewed
    assert _spend(env) == [("audit", MODEL, 1, "r")]


def test_a_batch_is_reserved_in_the_audit_lane_and_harvested_at_the_batch_rate(env: Path) -> None:
    sdk = _SDK()
    c = _client(sdk)
    q = c.batch_queue = br.audit_queue(c)
    c.analyze_code(_unit(), "/m/r")
    assert c.unreviewed_files == {"/m/r/a.py"}
    bid = br.submit_queue(c, q)
    assert bid == "msgbatch_1" and q.waiting == {bid} and q.pending_files == {"/m/r/a.py"}
    assert get_ledger().reserved("audit") > 0  # held before anything is charged
    assert c.cache is not None and c.cache.pending_batches(lane="audit") == [bid]
    assert c.cache.pending_batches(lane="audit_batch") == []  # the nightly prefetch never harvests it

    # Still running: the next refresh's unit waits on it, and sends nothing new.
    again = _client(sdk)
    q2 = again.batch_queue = br.audit_queue(again)
    again.analyze_code(_unit(), "/m/r")
    assert not q2.items and q2.waiting == {bid} and _spend(env) == []

    # Ended: the next refresh harvests it into the cache, charged in the audit lane at the batch rate.
    (req,) = sdk.batches_sent[0]
    sdk.status, sdk.replies = "ended", {req["custom_id"]: "[]"}
    third = _client(sdk)
    third.batch_queue = br.audit_queue(third)
    assert third.analyze_code(_unit(), "/m/r") == [] and third.cache_hits == 1
    assert not third.batch_queue.items and not third.unreviewed_files
    assert _spend(env) == [("audit", MODEL, 1, "r")]
    assert get_ledger().reserved("audit") == 0
    assert sdk.sent == []  # never a sync call


@pytest.mark.parametrize("why", ["errored", "stale"])
def test_a_unit_a_batch_already_tried_gets_one_sync_call(env: Path, why: str) -> None:
    sdk = _SDK()
    c = _client(sdk)
    q = c.batch_queue = br.audit_queue(c)
    c.analyze_code(_unit(), "/m/r")
    bid = br.submit_queue(c, q)
    assert c.cache is not None
    assert sdk.sent == []  # the batch went out (sdk.batches_sent), not a sync call
    if why == "errored":
        sdk.status = "ended"  # no reply: the request errored
    else:  # the batch is older than Message Batches live, and still unharvested
        c.cache._conn.execute("UPDATE batches SET created_at = ? WHERE batch_id = ?",
                              (time.time() - br.BATCH_STALE_S - 60, bid))
        c.cache._conn.commit()

    retry = _client(sdk)
    retry.batch_queue = br.audit_queue(retry)
    retry.analyze_code(_unit(), "/m/r")
    # The retry itself made exactly one sync call, with the unit's own request; nothing new was queued.
    (batched,) = sdk.batches_sent[0]
    assert len(sdk.sent) == 1 and sdk.sent[0] == batched["params"]
    assert not retry.batch_queue.items and not retry.batch_queue.waiting
    assert not retry.unreviewed_files


def test_a_batch_the_api_refused_leaves_the_files_unreviewed_and_the_retry_sync(env: Path) -> None:
    sdk = _SDK()
    sdk.create_error = RuntimeError("400 invalid request")
    c = _client(sdk)
    q = diff_auditor._batch_queue(c)
    assert q is not None
    c.analyze_code(_unit(), "/m/r")
    diff_auditor._submit(c, q)
    assert c.batch_queue is None and not q.waiting and c.unreviewed_files == {"/m/r/a.py"}
    assert get_ledger().reserved("audit") == 0  # the hold went with it

    sdk.create_error = None  # the API is healthy again: the retry must not be sparing the failed call
    retry = _client(sdk)
    retry.batch_queue = br.audit_queue(retry)
    retry.analyze_code(_unit(), "/m/r")
    assert sdk.batches_sent == []  # never a second batch, even with batches working
    assert len(sdk.sent) == 1
    # The one sync call carries the unit the refused batch left behind, and its review lands in the cache,
    # so the file is no longer unreviewed.
    assert "/m/r/a.py" in str(sdk.sent[0]["messages"])
    assert retry.cache is not None and retry.cache.get(retry.cache_key(_unit())) == "[]"
    assert not retry.unreviewed_files


def test_no_batch_without_a_cache_or_for_another_provider(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert diff_auditor._batch_queue(SimpleNamespace(provider="ollama", cache=object(), cache_only=False)) is None
    assert diff_auditor._batch_queue(SimpleNamespace(provider="anthropic", cache=None, cache_only=False)) is None
    assert diff_auditor._batch_queue(SimpleNamespace(provider="anthropic", cache=object(), cache_only=True)) is None


# ── the merge waits, uncounted ───────────────────────────────────────────────────────────────────────────────────

def _entry(path: Path) -> dict[str, Any]:
    return merge_state.load_state(path)["pending"]["r"]


def test_a_merge_waiting_on_its_batch_counts_no_attempt(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    rec = dict(before="a" * 40, after="b" * 40, covered=None)
    out = merge_state.record_outcome(path, "r", audited=False, error="pending batch x", batch=["x"], **rec)
    assert "waiting on batch x" in out
    first = _entry(path)
    assert first["attempts"] == 0 and first["batch"]["ids"] == ["x"]

    merge_state.record_outcome(path, "r", audited=False, error="pending batch y", batch=["y"], **rec)
    assert _entry(path)["attempts"] == 0
    assert _entry(path)["batch"] == {"ids": ["y"], "since": first["batch"]["since"]}  # waiting since the first

    # A real failure afterwards counts as an ordinary attempt, and the entry no longer waits.
    merge_state.record_outcome(path, "r", audited=False, error="the model couldn't review 1", **rec)
    assert _entry(path)["attempts"] == 1 and "batch" not in _entry(path)
    merge_state.record_outcome(path, "r", audited=False, error="pending batch z", batch=["z"], **rec)
    assert _entry(path)["attempts"] == 1  # kept, not reset, not counted

    merge_state.record_outcome(path, "r", audited=True, before="a" * 40, after="b" * 40, covered=_entry(path))
    assert "r" not in merge_state.load_state(path)["pending"]


def test_the_watchdog_reads_a_young_batch_as_waiting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "state.json"
    monkeypatch.setattr(merge_state, "merge_retry_max", lambda: 1)
    now = time.time()
    since = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now - 3600))
    long_ago = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now - 3 * 86400))
    entry = {"before": "a", "after": "b", "attempts": 1, "error": "pending batch x", "first_failed_at": long_ago,
             "batch": {"ids": ["x"], "since": since}}
    merge_state.save_state(path, {"pending": {"r": entry}})
    (check,) = watchdog.check_retries(state_path=path, now=now)
    assert check.status == "ok" and "1 waiting on a batch review" in check.detail

    entry["batch"]["since"] = long_ago  # past Message Batches' 24 h: no longer waiting
    merge_state.save_state(path, {"pending": {"r": entry}})
    assert {c.name for c in watchdog.check_retries(state_path=path, now=now)} == {"retries:exhausted"}


# ── the callers: merge refresh and POST /audit/diff ──────────────────────────────────────────────────────────────

def _git(repo: Path, *args: str) -> str:
    import subprocess

    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def test_a_merge_refresh_waiting_on_its_batch_is_pending_uncounted(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    import auditor.agent_pack as ap
    import auditor.config as config
    import auditor.repo_resolver as rr
    from auditor import merge_hook
    from auditor.contracts import DiffAuditResult, ImpactResult
    from auditor.diff_parser import parse_diff

    repo = tmp_path / "r"
    repo.mkdir()
    for args in (("init", "-q"), ("config", "user.email", "t@example.com"), ("config", "user.name", "t")):
        _git(repo, *args)
    (repo / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-q", "-m", "c0")
    before = _git(repo, "rev-parse", "HEAD")
    (repo / "a.py").write_text("def f():\n    return 2\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "c1")
    after = _git(repo, "rev-parse", "HEAD")

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    monkeypatch.setattr(config, "load_ecosystem_config",
                        lambda: SimpleNamespace(repos=[SimpleNamespace(name="r")], output_dir=str(out_dir)))
    monkeypatch.setattr(rr, "resolve_repo_path", lambda _cfg: repo)
    monkeypatch.setattr(ap, "pack_rag_ingest_enabled", lambda _x=None: False)
    monkeypatch.setattr(ap, "emit_world_model_packs", lambda **kw: [])
    emitted: list[Any] = []
    monkeypatch.setattr(ap, "emit_packs_from_findings", lambda findings, **kw: emitted.append(1) or [])
    monkeypatch.setattr(merge_hook, "model_unhealthy", lambda *_a, **_kw: "")
    changed = str(repo / "a.py")
    seen: dict[str, Any] = {}
    pending = {"batches": ["msgbatch_1"]}

    def fake_audit(cfg: Any, diff_text: str, **kw: Any) -> DiffAuditResult:
        seen.update(kw)
        files = [changed] if pending["batches"] else []
        return DiffAuditResult(repo="r", file_diffs=parse_diff(diff_text),
                               impact=ImpactResult(directly_changed=frozenset({"a.py"}),
                                                   transitively_affected=frozenset()),
                               units_analyzed=[_unit(changed)], findings=[], unreviewed_files=files,
                               pending_batches=list(pending["batches"]), pending_files=files)

    monkeypatch.setattr(diff_auditor, "run_diff_audit", fake_audit)
    state = tmp_path / "state.json"
    event = merge_hook.MergeEvent(repo="r", before=before, after=after)
    res = merge_hook.refresh_and_record(event, state_path=state, sync_mirror=False)
    assert seen["background"] is True  # AI_AUDIT_MERGE_AUDIT_BATCH is on by default
    assert res["audited"] is False and res["pending_batch"] == ["msgbatch_1"] and emitted == []
    assert res["error"].startswith("pending batch msgbatch_1") and "waiting" in res["message"]
    assert "not counted" in res["retry_state"] and _entry(state)["attempts"] == 0

    pending["batches"] = []  # the next poll finds the reviews cached
    res = merge_hook.refresh_and_record(event, state_path=state, sync_mirror=False)
    assert res["audited"] is True and res["pending_batch"] == []
    assert "r" not in merge_state.load_state(state).get("pending", {})

    monkeypatch.setenv("AI_AUDIT_MERGE_AUDIT_BATCH", "0")
    merge_hook.refresh_and_record(event, state_path=state, sync_mirror=False)
    assert seen["background"] is False


def test_audit_diff_answers_pending_only_when_asked_for_background(monkeypatch: pytest.MonkeyPatch,
                                                                   tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from auditor import agent_pack, api_app, repo_resolver

    cfg = SimpleNamespace(repos=[SimpleNamespace(name="r1", enabled=True)], output_dir=str(tmp_path), auth_mode=False)
    patch_api_config(monkeypatch, lambda: cfg)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(repo_resolver, "resolve_repo_path", lambda repo: tmp_path)
    changed = str(tmp_path / "x.py")
    seen: list[bool] = []

    def fake_audit(repo: Any, diff: str, *, background: bool = False) -> Any:
        seen.append(background)
        return SimpleNamespace(
            repo="r1", findings=[], units_analyzed=[SimpleNamespace(file_path=changed)],
            unreviewed_files={changed} if background else set(),
            pending_batches=["msgbatch_9"] if background else [], pending_files=[changed] if background else [],
            impact=SimpleNamespace(directly_changed={"x.py"}, transitively_affected=set()), generated_at="now")

    monkeypatch.setattr(diff_auditor, "run_diff_audit", fake_audit)
    emitted: list[object] = []
    monkeypatch.setattr(agent_pack, "emit_packs_from_findings", lambda findings, **kw: emitted.append(1) or [])
    client = TestClient(api_app.app)
    body = {"repo": "r1", "diff": "diff --git a/x.py b/x.py\n"}
    out = client.post("/audit/diff", json=body).json()
    assert seen == [False] and out["status"] == "audited" and emitted == [1]

    out = client.post("/audit/diff", json={**body, "background": True}).json()
    assert seen == [False, True] and emitted == [1]
    assert out["status"] == "pending" and out["audited"] is False
    assert out["pending_batches"] == ["msgbatch_9"] and "not audited" not in out["message"]


def test_a_batch_sent_but_not_recorded_is_never_marked_tried(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3

    sdk = _SDK()
    c = _client(sdk)
    q = diff_auditor._batch_queue(c)
    assert q is not None and c.cache is not None
    c.analyze_code(_unit(), "/m/r")
    monkeypatch.setattr(br.time, "sleep", lambda _s: None)

    def locked(*_a: Any, **_kw: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(c.cache, "add_batch", locked)
    diff_auditor._submit(c, q)
    assert len(sdk.batches_sent) == 1 and q.waiting == {"msgbatch_1"}  # sent: it waits, never marked tried
    monkeypatch.undo()
    assert c.cache.batch_keys("audit", stale_after_s=br.BATCH_STALE_S) == ({}, set())


def test_a_file_a_sync_call_failed_on_is_a_failure_even_with_a_unit_in_flight(env: Path) -> None:
    sdk = _SDK()
    c = _client(sdk)
    in_flight, tried = _unit(sym="f"), _unit(sym="g")
    q = c.batch_queue = BatchQueue({c.cache_key(in_flight): "msgbatch_7"}, {c.cache_key(tried)})
    sdk.messages.create = lambda **kw: (_ for _ in ()).throw(RuntimeError("backend down"))
    c.analyze_code(in_flight, "/m/r")
    c.analyze_code(tried, "/m/r")  # its sync call fails
    assert q.pending_files == {"/m/r/a.py"} and q.failed_files == {"/m/r/a.py"}
    assert q.pending_files - q.failed_files == set()  # what run_diff_audit reports as waiting


def test_the_poll_collects_a_waiting_merge_whatever_its_count(monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import merge_poll

    monkeypatch.setattr(merge_poll, "merge_retry_max", lambda: 1)
    now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    sent: list[Any] = []
    result = merge_poll.PollResult(polled_at=now, branch="dev")
    entry = {"before": "a" * 40, "after": "b" * 40, "attempts": 1, "batch": {"ids": ["x"], "since": now}}
    merge_poll._retry_pending("r", entry, "dev", result, dispatch=lambda ev: sent.append(ev) or {"accepted": True},
                              force_queue=True)
    assert len(sent) == 1 and result.retried[0]["attempt"] == 1 and result.retried[0]["waiting_on_batch"] == ["x"]
    del entry["batch"]  # an ordinary failure at the limit is left for the nightly audit
    merge_poll._retry_pending("r", entry, "dev", result, dispatch=lambda ev: sent.append(ev) or {"accepted": True},
                              force_queue=True)
    assert len(sent) == 1


# ── a send that got no answer ────────────────────────────────────────────────────────────────────────────────────

def _api_error(kind: str) -> Exception:
    import anthropic
    import httpx

    req = httpx.Request("POST", "https://api.test/v1/messages/batches")
    if kind == "timeout":
        return anthropic.APITimeoutError(request=req)
    if kind == "never connected":
        err = anthropic.APIConnectionError(request=req)
        err.__cause__ = httpx.ConnectError("refused")
        return err
    return anthropic.APIStatusError(kind, response=httpx.Response(int(kind), request=req), body=None)


def _listed(n: int, age_s: float = 0) -> Any:
    from datetime import UTC, datetime

    return SimpleNamespace(id="msgbatch_1", created_at=datetime.fromtimestamp(time.time() - age_s, UTC),
                           request_counts=SimpleNamespace(processing=n, succeeded=0, errored=0, canceled=0, expired=0))


@pytest.mark.parametrize("kind", ["timeout", "500"])
def test_an_unanswered_send_keeps_its_hold_and_is_never_batched_again(env: Path, kind: str) -> None:
    sdk = _SDK()  # no list(): the API can't say either
    sdk.create_error = _api_error(kind)
    c = _client(sdk)
    q = diff_auditor._batch_queue(c)
    c.analyze_code(_unit(), "/m/r")
    diff_auditor._submit(c, q)
    assert get_ledger().reserved("audit") > 0  # the batch may exist: its money stays held

    sdk.create_error = None
    retry = _client(sdk)
    retry.batch_queue = br.audit_queue(retry)
    retry.analyze_code(_unit(), "/m/r")
    assert len(sdk.sent) == 1 and not retry.batch_queue.items


def test_an_unanswered_send_the_api_lists_is_taken_as_sent(env: Path) -> None:
    sdk = _SDK()
    sdk.create_error = _api_error("timeout")
    sdk.list = lambda **kw: SimpleNamespace(data=[_listed(1), _listed(7), _listed(1, age_s=3600)])
    c = _client(sdk)
    q = c.batch_queue = br.audit_queue(c)
    c.analyze_code(_unit(), "/m/r")
    assert br.submit_queue(c, q) == "msgbatch_1"
    assert c.cache is not None and c.cache.pending_batches(lane="audit") == ["msgbatch_1"]
    assert get_ledger().reserved("audit") > 0


def test_an_unanswered_send_past_the_first_page_is_taken_as_sent(env: Path) -> None:
    sent = _listed(1, age_s=5)
    sent.id = "msgbatch_sent"
    others = [SimpleNamespace(**{**vars(_listed(9)), "id": f"msgbatch_other_{i}"}) for i in range(20)]
    pages = {None: SimpleNamespace(data=others, has_more=True, last_id="msgbatch_other_19"),
             "msgbatch_other_19": SimpleNamespace(data=[sent, _listed(1, age_s=3600)], has_more=True,
                                                  last_id="msgbatch_old")}
    asked: list[Any] = []

    def _list(**kw: Any) -> Any:
        asked.append(kw.get("after_id"))
        return pages[kw.get("after_id")]

    sdk = _SDK()
    sdk.create_error = _api_error("timeout")
    sdk.list = _list
    c = _client(sdk)
    q = c.batch_queue = br.audit_queue(c)
    c.analyze_code(_unit(), "/m/r")
    assert br.submit_queue(c, q) == "msgbatch_sent"
    assert asked == [None, "msgbatch_other_19"]  # stops once the listing is older than the send
    assert get_ledger().reserved("audit") > 0


def test_a_page_capped_listing_is_a_busy_account_not_a_listing_failure(env: Path) -> None:
    """Hitting the page cap must stay the original BatchMaybeSent, not be re-wrapped as an API listing failure."""
    after: Any = None
    pages: dict[Any, Any] = {}
    for i in range(40):  # more recent pages than the listing cap, so the cap is what stops it
        last = f"msgbatch_busy_{i}"
        row = _listed(3)
        row.id = last
        pages[after] = SimpleNamespace(data=[row], has_more=True, last_id=last)
        after = last

    sdk = _SDK()
    sdk.create_error = _api_error("timeout")
    sdk.list = lambda **kw: pages[kw.get("after_id")]
    c = _client(sdk)
    q = c.batch_queue = br.audit_queue(c)
    c.analyze_code(_unit(), "/m/r")
    with pytest.raises(br.BatchMaybeSent, match=r"^more than \d+ pages of batches since the send$") as raised:
        br.submit_queue(c, q)
    assert raised.value.__cause__ is None  # not re-wrapped by the listing except
    assert get_ledger().reserved("audit") > 0


def test_an_unanswered_send_the_api_does_not_list_yet_keeps_its_hold(env: Path) -> None:
    sdk = _SDK()  # the create may still land after the listing is read: an empty list settles nothing
    sdk.create_error = _api_error("timeout")
    sdk.list = lambda **kw: SimpleNamespace(data=[])
    c = _client(sdk)
    q = c.batch_queue = br.audit_queue(c)
    c.analyze_code(_unit(), "/m/r")
    with pytest.raises(br.BatchMaybeSent):
        br.submit_queue(c, q)
    assert get_ledger().reserved("audit") > 0


@pytest.mark.parametrize("kind", ["never connected", "400", "529"])
def test_a_send_that_made_no_batch_frees_its_hold(env: Path, kind: str) -> None:
    sdk = _SDK()
    sdk.create_error = _api_error(kind)
    c = _client(sdk)
    q = c.batch_queue = br.audit_queue(c)
    c.analyze_code(_unit(), "/m/r")
    with pytest.raises(br.BatchNotSent):
        br.submit_queue(c, q)
    assert sdk.held_at_send > 0  # there was a hold to free
    assert get_ledger().reserved("audit") == 0


def test_a_failed_hold_move_keeps_the_original_reservation(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-0f78bc40e2: if re-reserving under the batch id fails, the original send hold must stay."""
    sdk = _SDK()
    c = _client(sdk)
    q = c.batch_queue = br.audit_queue(c)
    c.analyze_code(_unit(), "/m/r")
    ledger = get_ledger()
    real_reserve = ledger.reserve
    calls = 0

    def fail_second(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("sqlite busy")
        real_reserve(*args, **kwargs)

    monkeypatch.setattr(ledger, "reserve", fail_second)
    bid = br.submit_queue(c, q)
    assert bid == "msgbatch_1" and calls == 2
    assert ledger.reserved("audit") > 0


def test_a_non_sqlite_record_failure_after_send_is_not_treated_as_not_sent(
    env: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Once create has succeeded, a TypeError/ValueError from add_batch must not escape as "not sent".

    diff_auditor._submit reads any other exception as the batch never having been sent, so the id is lost and
    the hold stays under the send-token key with nothing to harvest it."""
    sdk = _SDK()
    c = _client(sdk)
    q = c.batch_queue = br.audit_queue(c)
    c.analyze_code(_unit(), "/m/r")
    assert c.cache is not None

    def boom(*_a: Any, **_k: Any) -> None:
        raise ValueError("notes will not serialise")

    monkeypatch.setattr(c.cache, "add_batch", boom)
    with caplog.at_level(logging.DEBUG, logger="auditor.batch_review"):
        bid = br.submit_queue(c, q)
    assert bid == "msgbatch_1" and q.waiting == {bid}  # returned and marked in flight, not dropped
    assert any(bid in r.getMessage() and "could not be recorded" in r.getMessage() for r in caplog.records)
    keys = [row[0] for row in get_ledger()._conn.execute("SELECT key FROM reservation")]
    assert keys and all(str(k).startswith(f"auditq:{bid}:") for k in keys)


def test_an_empty_page_with_more_behind_it_is_maybe_sent_not_none_sent(env: Path) -> None:
    # pack-ai-code-auditor-eb7bbd2611: the walk used to end on an empty page whose has_more was set, and read the
    # listed-so-far as "none made": the caller then resends the batch the API may already hold
    sdk = _SDK()
    sdk.create_error = _api_error("timeout")
    sdk.list = lambda **kw: SimpleNamespace(data=[], has_more=True, last_id="msgbatch_gone")
    c = _client(sdk)
    q = c.batch_queue = br.audit_queue(c)
    c.analyze_code(_unit(), "/m/r")
    with pytest.raises(br.BatchMaybeSent, match="came back empty before its end"):
        br.submit_queue(c, q)
    assert get_ledger().reserved("audit") > 0
