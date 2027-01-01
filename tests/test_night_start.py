"""When the nightly pack loop starts (auditor/night_start.py): once the night's packs exist, beside the batch review's
tail; when the batch review fails; once a night; and the comparison sample's window from the loop's own start."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from argparse import Namespace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import pipelines.nightly_repo_audit as nightly
from auditor import comparison_sample, merge_enforcement, night_start, pack_loop, revalidate, timers, watchdog
from tests.test_nightly_repo_audit_batch4 import _harness
from tests.test_pack_loop import _checkout, _e, _index

ROOT = Path(__file__).resolve().parents[1]
UNITS = ROOT / "contrib/systemd/user"
AWST = timezone(timedelta(hours=8))


def _at(day: int, hh: int, mm: int = 0) -> datetime:
    return datetime(2026, 12, day, hh, mm, tzinfo=AWST)


def test_naive_night_start_recomputes_offset_across_dst(monkeypatch) -> None:
    old_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        began = night_start.night_began(datetime(2026, 3, 8, 3, 30), 22)
    finally:
        if old_tz is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", old_tz)
        time.tzset()

    assert began == datetime(2026, 3, 7, 22, tzinfo=timezone(timedelta(hours=-5)))


# ── the pipeline: the loop starts once the packs exist, before the tail ─────────

TAIL = (("auditor.revalidate", "run_quietly", "revalidate"),
        ("auditor.awaiting_evidence", "run_quietly", "awaiting_evidence"),
        ("auditor.merge_enforcement", "reconcile_quietly", "reconcile"),
        ("auditor.trust_metrics", "refresh_quietly", "trust_metrics"),
        ("auditor.comparison_report", "refresh_quietly", "comparisons"),
        ("auditor.autonomy", "refresh_quietly", "autonomy"),
        ("auditor.trust_eval", "evaluate_quietly", "trust_eval"),
        ("auditor.suspension", "auto_suspend_quietly", "suspension"),
        ("auditor.suspension_issues", "sync_quietly", "suspension_issues"))
PACK_STAGES = (("auditor.pack_gc", "run_quietly", "pack_gc"),
               ("auditor.release_stuck", "run_quietly", "release_stuck"),
               ("auditor.pack_classes", "run_quietly", "pack_classes"),
               ("auditor.class_packs", "run_quietly", "class_packs"),
               ("auditor.structure", "run_quietly", "structure"),
               ("auditor.structure_packs", "sync_packs", "cycle_packs"))


def _record_stages(monkeypatch, order: list[str]) -> None:
    import importlib

    for mod, fn, name in TAIL + PACK_STAGES + (("auditor.night_start", "packs_ready", "packs_ready"),):
        monkeypatch.setattr(importlib.import_module(mod), fn,
                            lambda *a, _n=name, **k: order.append(_n) or ({"repos": 1} if _n == "structure" else {}))


def test_the_pipeline_starts_the_loop_after_the_pack_stages_and_before_its_tail(tmp_path, monkeypatch) -> None:
    _harness(tmp_path, monkeypatch, lambda repo, llm=None, unreviewed=None, lease_events=None: ([], []))
    order: list[str] = []
    _record_stages(monkeypatch, order)
    nightly.run()
    ready = order.index("packs_ready")
    assert all(order.index(n) < ready for _m, _f, n in PACK_STAGES), order  # the packs the loop works exist
    # nothing the loop reads is written after it: the tail (71 + 80 minutes on 2026-12-11) runs beside it
    assert all(order.index(n) > ready for _m, _f, n in TAIL), order


def test_a_batch_review_that_fails_never_signals_but_its_unit_still_starts_the_loop(tmp_path, monkeypatch) -> None:
    _harness(tmp_path, monkeypatch, lambda repo, llm=None, unreviewed=None, lease_events=None: ([], []))
    monkeypatch.setattr(nightly, "LLMClient", lambda *a, **k: SimpleNamespace(health_check=lambda: (False, "credit")))
    monkeypatch.setattr(nightly, "get_settings", lambda: SimpleNamespace(llm_healthcheck_required=True))
    order: list[str] = []
    _record_stages(monkeypatch, order)
    with pytest.raises(RuntimeError, match="health check"):
        nightly.run()
    assert order == []
    unit = (UNITS / "ai-audit-batch-review.service").read_text()
    # a failed batch review (a provider out of credit) starts the loop when it ends; the loop then works the packs
    # it has, on every provider whose night budget allows
    assert "OnFailure=ai-audit-pack-loop.service" in unit.splitlines()
    assert "OnSuccess=ai-audit-pack-loop.service" in unit.splitlines()
    assert f"Environment={night_start.UNIT_VAR}=ai-audit-pack-loop.service" in unit.splitlines()


def test_packs_ready_reserves_revalidates_batch_then_starts_the_unit(tmp_path, monkeypatch) -> None:
    from tests.test_revalidate import _pack

    _pack(tmp_path, "pack-a", "unverified")
    calls: list[tuple[list[str], bool]] = []

    def runner(cmd, **_kw):
        calls.append((cmd, (tmp_path / revalidate.PENDING_NAME).exists()))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.delenv(night_start.UNIT_VAR, raising=False)
    got = night_start.packs_ready(tmp_path, runner=runner)
    assert calls == [] and "unset" in got["loop"]  # a repo-run by hand starts nothing
    monkeypatch.setenv(night_start.UNIT_VAR, "ai-audit-pack-loop.service")
    got = night_start.packs_ready(tmp_path, runner=runner)
    assert calls == [(["systemctl", "--user", "start", "--no-block", "ai-audit-pack-loop.service"], True)]
    assert got == {"revalidate_reserved": {"packs": 1}, "loop": "started ai-audit-pack-loop.service"}
    monkeypatch.setenv(night_start.UNIT_VAR, "sshd.service")
    assert "isn't an ai-audit" in night_start.start_loop(runner=runner) and len(calls) == 1
    monkeypatch.setenv(night_start.UNIT_VAR, "ai-audit-pack-loop.service")
    failing = lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, "", "Unit not found")
    assert night_start.start_loop(runner=failing).startswith("not started: systemctl exited 1")
    # no reservation, no early start: the loop waits for the batch review's end, as before
    monkeypatch.setattr(revalidate, "reserve", lambda *a, **k: (_ for _ in ()).throw(OSError("index rewritten")))
    got = night_start.packs_ready(tmp_path, runner=runner)
    assert len(calls) == 1 and got["loop"].startswith("not started early")


# ── once a night ─────────────────────────────────────────────────────────────

def _start(out, when) -> bool:
    """One start of the unit: its ExecCondition, then (when it runs) `pack-loop --nightly` reaching its work."""
    first, _row = night_start.claim(out, now=when, hour=1)
    if first:
        night_start.mark_worked(out, now=when)
    return first


def test_only_the_nights_first_start_runs(tmp_path) -> None:
    assert _start(tmp_path, _at(11, 2, 22))  # packs ready
    # the batch review ending (OnSuccess/OnFailure) after the early start: skipped, whether the loop still runs or not
    again, had = night_start.claim(tmp_path, now=_at(11, 4, 57), hour=1)
    assert not again and had["at"].startswith("2026-12-11T02:22")
    assert _start(tmp_path, _at(12, 0, 59)) is False  # still the night of the 11th
    assert _start(tmp_path, _at(12, 2, 10)) is True   # the next night
    # a start by day (a person starting the unit) doesn't take the next night from it
    assert _start(tmp_path, _at(12, 13, 0)) is False
    assert _start(tmp_path, _at(13, 1, 45)) is True
    assert [r["at"][:16] for r in night_start.starts(tmp_path)] == ["2026-12-11T02:22", "2026-12-12T02:10",
                                                                    "2026-12-13T01:45"]


def test_mark_worked_does_not_stamp_another_process_start(tmp_path) -> None:
    import os

    path = tmp_path / "pack_loop" / night_start.STARTS_NAME
    path.parent.mkdir(parents=True)
    stale = {"at": "2026-12-17T02:00:00+00:00", "pid": os.getpid() + 1}
    path.write_text(json.dumps(stale) + "\n", encoding="utf-8")
    night_start.mark_worked(tmp_path, now=_at(17, 3, 0))
    rows = night_start.starts(tmp_path)
    assert "worked" not in rows[0]
    assert rows[-1]["pid"] == os.getpid() and rows[-1].get("worked")


def test_mark_worked_stamps_its_own_unit_starts_claim_from_another_process(tmp_path, monkeypatch) -> None:
    """The unit's ExecCondition (claim) and ExecStart (mark_worked) are two processes of one invocation."""
    import os

    monkeypatch.setenv("INVOCATION_ID", "inv-1")
    path = tmp_path / "pack_loop" / night_start.STARTS_NAME
    path.parent.mkdir(parents=True)
    claimed = {"at": "2026-12-17T02:00:00+00:00", "pid": os.getpid() + 1, "invocation": "inv-1"}
    path.write_text(json.dumps(claimed) + "\n", encoding="utf-8")
    night_start.mark_worked(tmp_path, now=_at(17, 3, 0))
    rows = night_start.starts(tmp_path)
    assert len(rows) == 1 and rows[0]["worked"]
    # another invocation's unworked row stays unworked
    monkeypatch.setenv("INVOCATION_ID", "inv-2")
    path.write_text(json.dumps(claimed) + "\n", encoding="utf-8")
    night_start.mark_worked(tmp_path, now=_at(17, 3, 0))
    rows = night_start.starts(tmp_path)
    assert "worked" not in rows[0] and rows[-1]["invocation"] == "inv-2" and rows[-1]["worked"]


def test_a_start_that_failed_before_its_work_leaves_the_night_to_the_next(tmp_path) -> None:
    # the early start's ExecStart failed (claude missing, a broken env) before pack-loop got to its work
    assert night_start.claim(tmp_path, now=_at(11, 2, 22), hour=1)[0] is True
    # so the batch review's end starts it again, and that run holds the night
    assert _start(tmp_path, _at(11, 4, 57)) is True
    assert _start(tmp_path, _at(11, 5, 30)) is False
    rows = night_start.starts(tmp_path)
    assert [bool(r.get("worked")) for r in rows] == [False, True]
    assert night_start.started_tonight(tmp_path, now=_at(11, 6), hour=1)["at"].startswith("2026-12-11T04:57")


def test_the_units_condition_runs_skips_or_fails_loudly(tmp_path, monkeypatch, capsys) -> None:
    import cli

    cli._claim_night(str(tmp_path))  # the night's first: returns, the unit runs
    night_start.mark_worked(tmp_path)  # and pack-loop --nightly got to its work
    with pytest.raises(SystemExit) as skip:
        cli._claim_night(str(tmp_path))
    assert skip.value.code == 1 and "already started tonight" in capsys.readouterr().out  # 1-254: skipped
    monkeypatch.setattr(night_start, "claim", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(SystemExit) as broken:
        cli._claim_night(str(tmp_path))
    assert broken.value.code == 255  # a broken check fails the unit (seen on /ui/timers), never a quiet skip
    unit = (UNITS / "ai-audit-pack-loop.service").read_text().splitlines()
    assert [ln for ln in unit if ln.startswith("ExecCondition=")] == [
        "ExecCondition=%h/ai-code-auditor/.venv/bin/ai-audit pack-loop --claim-night"]


# ── revalidate and the loop never validate one pack ──────────────────────────

def test_the_loop_leaves_revalidates_reserved_packs_to_it(tmp_path) -> None:
    from tests.test_pack_loop import NOW

    out = tmp_path / "out"
    _index(out, [_e("mine", status="unverified"), _e("free", status="unverified"), _e("open")])
    pending = out / revalidate.PENDING_NAME
    pending.write_text(json.dumps({"at": NOW.isoformat(), "ids": ["mine"]}))
    picks, skipped = pack_loop.select(out, now=NOW, checkout_map=_checkout(tmp_path), failed_attempts=lambda *_: 0)
    assert [p.id for p in picks] == ["free", "open"]
    assert [s["id"] for s in skipped] == ["mine"] and "revalidate" in skipped[0]["why"]
    # a reservation a dead pipeline left behind holds nothing past PENDING_HOURS
    later = NOW + timedelta(hours=revalidate.PENDING_HOURS + 1)
    assert "mine" in [p.id for p in pack_loop.select(out, now=later, checkout_map=_checkout(tmp_path),
                                                     failed_attempts=lambda *_: 0)[0]]


def test_revalidate_rechecks_the_reserved_batch_and_lets_it_go(tmp_path, monkeypatch) -> None:
    from tests.test_revalidate import _pack

    for pid in ("pack-a", "pack-b"):
        _pack(tmp_path, pid, "unverified")
    assert revalidate.reserve(tmp_path, limit=1, retry_days=0) == ["pack-a"]
    _pack(tmp_path, "pack-c", "unverified")  # made unverified tonight, after the loop started: not this batch
    assert revalidate.reserved(tmp_path) == {"pack-a"}
    seen: list[list[str]] = []
    monkeypatch.setattr(revalidate, "_run", lambda out, **kw: seen.append(kw["ids"]) or {"candidates": 1,
                                                                                         "skipped_recent": 0,
                                                                                         "counts": {}})
    revalidate.run(tmp_path, repo="r")  # a run by hand meanwhile leaves tonight's reservation alone
    assert revalidate.reserved(tmp_path) == {"pack-a"}
    seen.clear()
    revalidate.run_quietly(tmp_path)
    assert seen == [["pack-a"]] and revalidate.reserved(tmp_path) == set()
    assert not (tmp_path / revalidate.PENDING_NAME).exists()
    # an empty batch re-checks nothing, rather than whatever became a candidate since
    revalidate.reserve(tmp_path, limit=0, retry_days=0)
    (tmp_path / revalidate.PENDING_NAME).write_text(json.dumps({"at": datetime.now(UTC).isoformat(), "ids": []}))
    revalidate.run_quietly(tmp_path)
    assert seen[-1] == []


# ── the comparison sample's window ───────────────────────────────────────────

def test_a_late_start_still_gives_the_test_its_window(set_limits) -> None:
    until = _at(11, 8, 0)
    # 2026-12-11 the loop started at 05:00 and every lane logged "0 sessions, stopped: deadline" (04:30)
    assert comparison_sample.window_deadline(_at(11, 5, 0), minutes=150, until=until) == _at(11, 7, 30)
    assert comparison_sample.window_deadline(_at(11, 2, 22), minutes=150, until=until) == _at(11, 4, 52)
    assert comparison_sample.window_deadline(_at(11, 6, 30), minutes=150, until=until) == until  # the hard stop
    assert comparison_sample.window_deadline(_at(11, 2, 0), minutes=None, until=None) is None
    import cli

    set_limits({"pack_loop.compare_window_minutes": 90})
    args = Namespace(until="08:00", window_minutes=None, nightly=True)
    start = datetime.now().astimezone().replace(hour=5, minute=0, second=0, microsecond=0)
    assert cli._compare_deadline(args, now=start) == start + timedelta(minutes=90)
    assert cli._compare_deadline(Namespace(until="08:00", window_minutes=None, nightly=False), now=start) == \
        start.replace(hour=8)  # by hand: --until alone, as before
    late = start.replace(hour=23, minute=30)
    assert cli._compare_deadline(Namespace(until="06:00", window_minutes=None, nightly=False), now=late) == \
        late.replace(hour=6, minute=0) + timedelta(days=1)
    unit = (UNITS / "ai-audit-pack-loop.service").read_text()
    # one line per running comparison, each serial with its own window: every one keeps the night's hard stop
    pres = [ln for ln in unit.splitlines() if ln.startswith("ExecStartPre=")]
    assert pres
    for pre in pres:
        assert " compare run " in pre and " --nightly" in pre and pre.endswith("--until 08:00")


def test_the_checked_in_window_and_night_start() -> None:
    raw = yaml.safe_load((ROOT / "config/limits.yaml").read_text())["pack_loop"]
    assert raw["compare_window_minutes"] >= 60
    timer = (UNITS / "ai-audit-batch-review.timer").read_text()
    match = re.search(r'OnCalendar=.*?(\d{1,2}):\d{2}', timer)
    assert match, f"No OnCalendar hour found in timer: {timer}"
    hh = int(match.group(1))
    assert raw["night_start_hour"] <= hh  # the night begins at or before the batch review that starts the loop


# ── merge reconciliation: a night reads only new merges ──────────────────────

def test_a_night_looks_up_only_the_merges_it_has_not_read(tmp_path) -> None:
    from tests.test_server_merge import ReadHub

    now = datetime.now(UTC)

    def prs(numbers):
        return [{"number": n, "html_url": f"u{n}", "merged_at": now.isoformat(), "merge_commit_sha": f"{n:040d}",
                 "updated_at": now.isoformat()} for n in numbers]

    answers: dict = {"/repos/o/a/pulls?": (200, prs(range(1, 41))), "/repos/o/b/pulls?": (200, prs(range(41, 61)))}
    for n in range(1, 61):
        answers[f"/repos/o/{'a' if n <= 40 else 'b'}/pulls/{n}"] = (200, {"merged_by": {"login": "owner-login"}})
    answers["/repos/o/b/pulls/60"] = (0, {})  # a transport error, as the URLErrors of 2026-12-11
    hub = ReadHub(answers)
    kw = {"targets": [("a", "o/a"), ("b", "o/b")], "identity": "audit-merge-bot", "owners": {"owner-login"}}
    first = merge_enforcement.reconcile(tmp_path, hub=hub, now=now, **kw)
    assert (first["lookups"], first["cached"], first["counts"]["unread"]) == (60, 0, 1)
    # the next night: one new merge in a; the failed read is asked again, never kept as a verdict
    hub.answers["/repos/o/a/pulls?"] = (200, prs([*range(1, 41), 99]))
    hub.answers["/repos/o/a/pulls/99"] = (200, {"merged_by": {"login": "owner-login"}})
    hub.answers["/repos/o/b/pulls/60"] = (200, {"merged_by": {"login": "owner-login"}})
    hub.paths.clear()
    second = merge_enforcement.reconcile(tmp_path, hub=hub, now=now, **kw)
    assert sorted(p for p in hub.paths if "/pulls/" in p) == ["/repos/o/a/pulls/99", "/repos/o/b/pulls/60"]
    assert (second["lookups"], second["cached"], second["counts"]["unread"]) == (2, 59, 0)
    assert second["repos"]["a"]["merged"] == 41 and second["repos"]["b"]["merged"] == 20


# ── /ui/timers and the watchdog ──────────────────────────────────────────────

def test_the_timers_page_says_what_starts_the_loop_and_when(tmp_path) -> None:
    assert timers._started_by("ai-audit-pack-loop", UNITS) == (
        "ai-audit-batch-review", "when its packs are ready, when it succeeds, when it fails")
    assert timers._started_by("ai-audit-watchdog", UNITS) == ("", "")
    # systemd allows quotes and several assignments on one line
    (tmp_path / "ai-audit-a.service").write_text(f'Environment="X=1" "{night_start.UNIT_VAR}=ai-audit-b.service"\n')
    assert timers._started_by("ai-audit-b", tmp_path) == ("ai-audit-a", "when its packs are ready")


def test_the_watchdog_warns_when_a_night_had_no_loop(tmp_path) -> None:
    now = datetime(2026, 12, 12, 1, 0, tzinfo=UTC)
    [none] = watchdog.check_night(output_dir=tmp_path, now=now, budgeted=True)
    assert none.status == "warn" and "no recorded start" in none.detail
    night_start.claim(tmp_path, now=now - timedelta(hours=20), hour=1)
    [claimed_only] = watchdog.check_night(output_dir=tmp_path, now=now, budgeted=True)
    assert claimed_only.status == "warn"  # started, but never got to its work: no night's loop
    night_start.mark_worked(tmp_path, now=now - timedelta(hours=20))
    [fresh] = watchdog.check_night(output_dir=tmp_path, now=now, budgeted=True)
    assert fresh.status == "ok"
    [stale] = watchdog.check_night(output_dir=tmp_path, now=now + timedelta(hours=11), budgeted=True)
    assert stale.status == "warn" and "hasn't started since" in stale.detail
    assert watchdog.check_night(output_dir=tmp_path, now=now + timedelta(days=5), budgeted=False)[0].status == "ok"
    assert "night" in watchdog.CHECKS
