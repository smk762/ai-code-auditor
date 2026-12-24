"""A comparison's fixed sample (auditor/comparison_sample.py): drawn from what the loop would pick, balanced over
repos, each arm from the same packs, held to the hash deal on load, worked each pack once inside tonight's budgets."""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor import comparison_report, comparison_sample, comparisons, pack_loop

NOW = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
NAME = "low-test-1"
HAIKU, SONNET = "claude-code:claude-haiku-5.5", "claude-code:claude-sonnet-5.5"
TRIAL = "low-haiku-vs-sonnet-1"
ARMS = f"""    arms:
      - {{agent: "{HAIKU}", model: claude-haiku-5-5}}
      - {{agent: "{SONNET}", model: claude-sonnet-5-5}}
"""
OPEN = f"comparisons:\n  - name: {NAME}\n    tier: LOW\n{ARMS}  - name: {TRIAL}\n    tier: LOW\n{ARMS}"
SAMPLED = (f"comparisons:\n  - name: {NAME}\n    tier: LOW\n    sample: samples/{NAME}.json\n{ARMS}"
           f"  - name: {TRIAL}\n    tier: LOW\n{ARMS}")
REPOS = ("big", "mid", "small")


def _pick(pid: str, repo: str, **kw) -> pack_loop.Pick:
    return pack_loop.Pick(id=pid, repo=repo, severity="LOW", score=0.5, status="open", checkout=f"/x/{repo}",
                          title="Off-by-one in the page count", **kw)


def _queue(tmp_path: Path, monkeypatch, sizes: dict[str, int], extra: list[dict] = ()) -> list[pack_loop.Pick]:
    """An index and the loop's selection over it: *sizes* packs per repo (one repo far bigger than the rest)."""
    entries = [{"id": f"pack-{r}-{i:03d}", "repo": r, "kind": "nightly", "status": "open", "severity": "LOW",
                "score": 0.5, "title": "Off-by-one in the page count", "file_path": f"/host/{r}/m.py"}
               for r, n in sizes.items() for i in range(n)] + list(extra)
    (tmp_path / "agent_packs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": entries}))
    picks = [_pick(e["id"], e["repo"], finding_class=e.get("finding_class", "")) for e in entries]

    def select(out, *, now=None, severities=None, ids=None, **kw):
        return [p for p in picks if ids is None or p.id in ids], []

    monkeypatch.setattr(pack_loop, "select", select)
    return picks


def _write_sample(set_comparisons, doc: dict) -> None:
    set_comparisons(OPEN)
    d = comparisons.config_file().parent / "samples"
    d.mkdir(exist_ok=True)
    (d / f"{NAME}.json").write_text(json.dumps(doc))
    set_comparisons(SAMPLED)


def test_a_draw_is_deterministic_balanced_over_repos_and_follows_the_hash(tmp_path, monkeypatch, set_comparisons):
    set_comparisons(OPEN)
    _queue(tmp_path, monkeypatch, {"big": 300, "mid": 20, "small": 8})
    doc = comparison_sample.draw(tmp_path, NAME, 10, now=NOW)
    assert doc == comparison_sample.draw(tmp_path, NAME, 10, now=NOW)  # the queue alone decides it
    c = comparisons.by_name(NAME)
    for agent, ids in doc["arms"].items():
        assert len(ids) == 10 and all(comparisons.deal(c, pid).agent == agent for pid in ids)
    # one repo with ~90% of the queue doesn't make up most of an arm, and every arm has the same repo mix
    mixes = list(doc["by_repo"].values())
    assert all(m == mixes[0] for m in mixes) and max(mixes[0].values()) <= 4 and set(mixes[0]) == set(REPOS)
    assert doc["short"] == {}
    # the file it writes loads, and the comparison then deals only its packs
    _write_sample(set_comparisons, doc)
    c = comparisons.by_name(NAME)
    assert len(c.sample_ids) == 20 and "fixed sample" in c.as_dict()["rule"]
    inside, outside = doc["arms"][HAIKU][0], "pack-big-299"
    assert outside not in {p for p, _ in c.sample_ids}
    assert comparisons.walk(inside, "LOW", today=NOW.date()).comparison.name == NAME
    assert comparisons.walk(outside, "LOW", today=NOW.date()).comparison.name == TRIAL  # falls through as before


def test_a_draw_leaves_out_what_any_arm_cant_take_so_no_arm_is_skewed(tmp_path, monkeypatch, set_comparisons,
                                                                     set_limits):
    """An outside arm can't take a repo without allow_outside_models: the draw drops that repo for every arm, not
    for the outside arm alone. A security pack and a pack a fix-loop session already failed are dropped too."""
    set_comparisons(f"comparisons:\n  - name: {NAME}\n    tier: LOW\n{ARMS}"
                    "      - {agent: \"fix-loop:grok-4.7\", model: xai/grok-4.7}\n")
    set_limits({"spend.pack_loop_night_usd.anthropic": 10, "spend.pack_loop_night_usd.xai": 5})
    monkeypatch.setattr("auditor.model_scope.opted_in", lambda repo: repo != "closed")
    sec = {"id": "pack-big-sec", "repo": "big", "kind": "nightly", "status": "open", "severity": "LOW",
           "score": 0.5, "title": "Token leaks into the log", "finding_class": "secret-exposure",
           "file_path": "/host/big/m.py"}
    picks = _queue(tmp_path, monkeypatch, {"big": 60, "closed": 60}, [sec])
    failed = next(p for p in picks if p.repo == "big" and p.id != "pack-big-sec")
    failed.outside_failed = 1
    doc = comparison_sample.draw(tmp_path, NAME, 5, now=NOW)
    drawn = {pid for ids in doc["arms"].values() for pid in ids}
    assert not any(pid.startswith("pack-closed-") for pid in drawn)  # for the Claude arms too
    assert "pack-big-sec" not in drawn and failed.id not in drawn
    assert doc["population"]["dropped"]["an arm can't take it: a repo without allow_outside_models"] == 60
    assert doc["population"]["dropped"]["a fix-loop session already failed it"] == 1
    assert any(k.startswith("a security or sensitive pack") for k in doc["population"]["dropped"])


def test_a_short_draw_says_so(tmp_path, monkeypatch, set_comparisons):
    set_comparisons(OPEN)
    _queue(tmp_path, monkeypatch, {"big": 6})
    doc = comparison_sample.draw(tmp_path, NAME, 10, now=NOW)
    assert doc["short"] and all(n > 0 for n in doc["short"].values())
    assert "SHORT" in comparison_sample.render_draw(doc)


@pytest.mark.parametrize("edit, says", [
    (lambda d: d["arms"].update({HAIKU: d["arms"][HAIKU] + [d["arms"][SONNET][0]]}), "the hash deals it"),
    (lambda d: d.update({"comparison": "another"}), "isn't a sample of"),
    (lambda d: d["arms"].update({"claude-code:claude-opus-5.5": []}), "not an arm of"),
    (lambda d: d["arms"][HAIKU].append(d["arms"][HAIKU][0]), "lists a pack twice"),
])
def test_a_sample_file_that_moves_a_pack_or_isnt_this_comparisons_is_refused(tmp_path, monkeypatch,
                                                                            set_comparisons, edit, says):
    set_comparisons(OPEN)
    _queue(tmp_path, monkeypatch, {"big": 40})
    doc = comparison_sample.draw(tmp_path, NAME, 4, now=NOW)
    edit(doc)
    with pytest.raises(comparisons.ComparisonsError, match=says):
        _write_sample(set_comparisons, doc)
        comparisons.load()


def test_a_missing_sample_file_is_refused_with_how_to_draw_it(set_comparisons):
    set_comparisons(SAMPLED)
    with pytest.raises(comparisons.ComparisonsError, match="compare draw"):
        comparisons.load()


def _session(pid: str, model: str, comparison: str = NAME) -> dict:
    return {"pick": {"id": pid, "repo": "big", "severity": "LOW"}, "model": model, "comparison": comparison,
            "tier": "compare", "started_at": "2026-12-10T00:30:00+00:00", "status_after": "open", "cost_usd": 0.2,
            "billing": "api"}


def test_run_works_each_sampled_pack_once_within_tonights_budgets(tmp_path, monkeypatch, set_comparisons,
                                                                 set_limits):
    """What sessions already worked under the comparison is never sent again; what is left goes to pack_loop.run with
    the Claude budget capped by Anthropic's night budget, and the run's spend is written so the nightly loop takes it
    off its own night."""
    set_comparisons(OPEN)
    set_limits({"spend.pack_loop_night_usd.anthropic": 10, "spend.pack_loop_night_usd.xai": 5})
    _queue(tmp_path, monkeypatch, {"big": 40, "mid": 40})
    doc = comparison_sample.draw(tmp_path, NAME, 3, now=NOW)
    _write_sample(set_comparisons, doc)
    worked = doc["arms"][HAIKU][0]
    (tmp_path / "pack_loop").mkdir()
    (tmp_path / "pack_loop" / "2026-12-10.jsonl").write_text(json.dumps(_session(worked, pack_loop.HAIKU)) + "\n")
    calls = []

    def runner(out, **kw):
        calls.append(kw)
        o = SimpleNamespace(model=pack_loop.SONNET, agent="", cost_usd=1.25)
        return SimpleNamespace(outcomes=[o], ci=[], stopped="no packs left to try")

    got = comparison_sample.run(tmp_path, NAME, budget_usd=20.0, runner=runner, now=NOW,
                                recover_map={}, ci=lambda *a, **k: [])
    (kw,) = calls  # both arms are Claude's: one lane, Haiku and Sonnet alternating
    assert sorted(kw["ids"]) == sorted(p for ids in doc["arms"].values() for p in ids if p != worked)
    assert kw["ids"][:2] == [doc["arms"][HAIKU][1], doc["arms"][SONNET][0]]
    assert kw["budget_usd"] == 10.0  # capped by Anthropic's night budget
    assert kw["locked"] and kw["provider_budgets"] == {}
    assert kw["per_severity"] == {"anthropic": 20, "xai": 20, "gemini": 20, "openai": 20, "openrouter": 20}
    assert got["arms"][HAIKU]["attempted"] == 1 and got["spent"] == {"anthropic": 1.25}
    # the nightly loop now has that much less tonight; a run from yesterday doesn't count
    assert comparison_sample.night_budgets(tmp_path, anthropic=None, now=NOW + timedelta(hours=1))["anthropic"] == 8.75
    assert comparison_sample.night_budgets(tmp_path, anthropic=None, now=NOW + timedelta(days=1))["anthropic"] == 10.0


def test_run_that_raises_still_records_what_its_sessions_spent(tmp_path, monkeypatch, set_comparisons, set_limits):
    """A loop that raises after a billed session still writes the runs row, so the nightly loop takes that spend
    off its night, and the error still reaches the caller."""
    set_comparisons(OPEN)
    set_limits({"spend.pack_loop_night_usd.anthropic": 10})
    _queue(tmp_path, monkeypatch, {"big": 40, "mid": 40})
    _write_sample(set_comparisons, comparison_sample.draw(tmp_path, NAME, 3, now=NOW))

    def runner(out, **kw):
        kw["report"].outcomes.append(SimpleNamespace(model=pack_loop.SONNET, agent="", cost_usd=2.5))
        raise RuntimeError("provider went away")

    with pytest.raises(RuntimeError, match="provider went away"):
        comparison_sample.run(tmp_path, NAME, budget_usd=20.0, runner=runner, now=NOW,
                              recover_map={}, ci=lambda *a, **k: [])
    assert comparison_sample.night_budgets(tmp_path, anthropic=None, now=NOW + timedelta(hours=1))["anthropic"] == 7.5


def test_run_on_a_finished_sample_says_so_and_starts_nothing(tmp_path, monkeypatch, set_comparisons):
    set_comparisons(OPEN)
    _queue(tmp_path, monkeypatch, {"big": 20})
    doc = comparison_sample.draw(tmp_path, NAME, 2, now=NOW)
    _write_sample(set_comparisons, doc)
    (tmp_path / "pack_loop").mkdir()
    (tmp_path / "pack_loop" / "2026-12-10.jsonl").write_text("".join(
        json.dumps(_session(p, pack_loop.HAIKU if g == HAIKU else pack_loop.SONNET)) + "\n"
        for g, ids in doc["arms"].items() for p in ids))
    got = comparison_sample.run(tmp_path, NAME, budget_usd=5.0, now=NOW,
                                runner=lambda *a, **k: pytest.fail("a finished sample started a run"))
    assert got["complete"] and "the sample is done" in got["stopped"]


def test_a_sampled_pack_the_loop_would_send_elsewhere_is_blocked_with_why(tmp_path, monkeypatch, set_comparisons):
    """Before its start date nothing runs: plan says so per arm, and run starts no session."""
    set_comparisons(OPEN)
    _queue(tmp_path, monkeypatch, {"big": 20})
    doc = comparison_sample.draw(tmp_path, NAME, 2, now=NOW)
    d = comparisons.config_file().parent / "samples"
    d.mkdir(exist_ok=True)
    (d / f"{NAME}.json").write_text(json.dumps(doc))
    set_comparisons(SAMPLED.replace("    tier: LOW\n    sample:", "    tier: LOW\n    start: 2099-01-01\n    sample:", 1))
    pl = comparison_sample.plan(tmp_path, NAME, now=NOW)
    assert not pl["started"] and pl["runnable"] == []
    assert all(a["blocked"] == {"the comparison starts 2099-01-01": 2} for a in pl["arms"].values())
    got = comparison_sample.run(tmp_path, NAME, budget_usd=5.0, now=NOW,
                                runner=lambda *a, **k: pytest.fail("ran before the start date"))
    assert "nothing in the sample can run now" in got["stopped"]


def test_a_fixed_sample_is_priced_exactly(tmp_path, monkeypatch, set_comparisons):
    set_comparisons(OPEN)
    _queue(tmp_path, monkeypatch, {"big": 40, "mid": 40})
    doc = comparison_sample.draw(tmp_path, NAME, 4, now=NOW)
    _write_sample(set_comparisons, doc)
    s = comparison_report.sample(tmp_path, NAME, 99, now=NOW)
    assert {a["agent"]: a["packs"] for a in s["arms"]} == doc["arms"]
    assert s["run"] == f"ai-audit compare run {NAME} --budget-usd <dollars>"


def _sampled(tmp_path, monkeypatch, set_comparisons, start: str = "") -> dict:
    """A fixed sample of 3 per arm (6 in all), optionally not started yet."""
    set_comparisons(OPEN)
    _queue(tmp_path, monkeypatch, {"big": 40, "mid": 40})
    doc = comparison_sample.draw(tmp_path, NAME, 3, now=NOW)
    _write_sample(set_comparisons, doc)
    if start:
        set_comparisons(SAMPLED.replace("    tier: LOW\n    sample:", f"    tier: LOW\n    start: {start}\n    sample:", 1))
    return doc


def test_a_fixed_samples_price_says_its_per_arm_n_not_the_total(tmp_path, monkeypatch, set_comparisons):
    """`compare run --dry-run` passes the whole sample's size: the price still counts per arm (3), not the total (6)."""
    _sampled(tmp_path, monkeypatch, set_comparisons)
    s = comparison_report.sample(tmp_path, NAME, 6, now=NOW)
    assert s["per_arm"] == 3
    assert "3 packs per arm (6 in all)" in comparison_report.render_sample(s)


def test_a_fixed_samples_detectable_gap_is_from_its_per_arm_n(tmp_path, monkeypatch, set_comparisons):
    _sampled(tmp_path, monkeypatch, set_comparisons)
    s = comparison_report.sample(tmp_path, NAME, 6, now=NOW)
    assert s["detectable_gap_at_per_arm"] == comparison_report.detectable_gap(3, 3)
    assert comparison_report.detectable_gap(3, 3) != comparison_report.detectable_gap(6, 6)


def test_a_fixed_samples_arms_say_what_is_left_and_what_the_loop_would_pick(tmp_path, monkeypatch, set_comparisons):
    """Before its start nothing is dealt, but the sample's packs are still there for the loop: not "3 of 0"."""
    _sampled(tmp_path, monkeypatch, set_comparisons, start="2099-01-01")
    s = comparison_report.sample(tmp_path, NAME, 6, now=NOW)
    assert all(a["available"] == 3 and a["sample_size"] == 3 for a in s["arms"])
    text = comparison_report.render_sample(s)
    assert "of 0 available" not in text and "3 left of 3, 3 the loop would pick now" in text


def test_the_nightly_loop_gets_what_tonights_compare_run_left(tmp_path, monkeypatch, set_limits):
    """`pack-loop --nightly` takes tonight's compare-run spend off its night budgets: the two share one."""
    import cli

    set_limits({"spend.pack_loop_night_usd.anthropic": 10, "spend.pack_loop_night_usd.xai": 5})
    d = tmp_path / "pack_loop"
    d.mkdir()
    (d / comparison_sample.RUNS_NAME).write_text(json.dumps({
        "comparison": NAME, "ended_at": datetime.now(UTC).isoformat(), "spent": {"anthropic": 2.5, "xai": 1.0}}) + "\n")
    seen = {}

    def fake_run(out, **kw):
        seen.update(kw)
        return pack_loop.Report(started_at="x", stopped="dry run")

    monkeypatch.setattr(pack_loop, "run", fake_run)
    monkeypatch.setattr("conductor.publish.public_base_url", lambda: "")
    args = SimpleNamespace(nightly=True, budget_usd=None, per_pack_usd=None, limit=None, dry_run=True, until="",
                           claude="", stale_days=7, severity=[], repo=[], ids="", ci_only=False, model="", json=False)
    cli._run_pack_loop(args, str(tmp_path))
    assert seen["budget_usd"] == 7.5 and seen["provider_budgets"]["xai"] == 4.0


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", '"nan"', "-5.0", '"$3"', "[3]",
                                  '{"usd": 3}'])
def test_spent_tonight_skips_an_amount_that_cant_be_dollars(tmp_path, bad):
    # json.loads and float() take NaN/Infinity, and float() raises on "$3" or a list: either used to spoil the night
    log = tmp_path / pack_loop.REPORT_DIR / comparison_sample.RUNS_NAME
    log.parent.mkdir()
    good = json.dumps({"ended_at": NOW.isoformat(), "spent": {"anthropic": 3.5}})
    line = f'{{"ended_at": "{NOW.isoformat()}", "spent": {{"anthropic": {bad}, "xai": 1.0}}}}'
    log.write_text(f"{good}\n{line}\n{good}\n")
    assert comparison_sample.spent_tonight(tmp_path, now=NOW) == {"anthropic": 7.0, "xai": 1.0}
    assert comparison_sample.night_budgets(tmp_path, anthropic=10.0, now=NOW)["anthropic"] == 3.0


def test_spent_tonight_skips_an_int_too_large_for_float(tmp_path):
    """A JSON number too big for a double is an int; float() raises OverflowError, not ValueError."""
    log = tmp_path / pack_loop.REPORT_DIR / comparison_sample.RUNS_NAME
    log.parent.mkdir()
    good = json.dumps({"ended_at": NOW.isoformat(), "spent": {"anthropic": 3.5}})
    huge = json.dumps({"ended_at": NOW.isoformat(), "spent": {"anthropic": 10**400, "xai": 1.0}})
    log.write_text(f"{good}\n{huge}\n{good}\n")
    assert comparison_sample.spent_tonight(tmp_path, now=NOW) == {"anthropic": 7.0, "xai": 1.0}


def test_spent_tonight_skips_a_naive_timestamp_and_keeps_the_other_rows(tmp_path):
    """A naive ended_at parses, then aware-minus-naive used to raise and drop the whole night."""
    log = tmp_path / pack_loop.REPORT_DIR / comparison_sample.RUNS_NAME
    log.parent.mkdir()
    good = json.dumps({"ended_at": NOW.isoformat(), "spent": {"anthropic": 3.5}})
    naive = json.dumps({"ended_at": "2026-12-10T00:30:00", "spent": {"anthropic": 99}})
    log.write_text(f"{good}\n{naive}\n{good}\n")
    assert comparison_sample.spent_tonight(tmp_path, now=NOW) == {"anthropic": 7.0}


def test_spent_tonight_counts_a_numeric_string(tmp_path):
    """A numeric string is dollars; only a string float() can't read is skipped."""
    log = tmp_path / pack_loop.REPORT_DIR / comparison_sample.RUNS_NAME
    log.parent.mkdir()
    log.write_text(json.dumps({"ended_at": NOW.isoformat(), "spent": {"anthropic": "3.5", "xai": "1"}}) + "\n")
    assert comparison_sample.spent_tonight(tmp_path, now=NOW) == {"anthropic": 3.5, "xai": 1.0}


@pytest.mark.parametrize("spent", ["[9]", '"$9"', "9", "true"])
def test_spent_tonight_skips_a_row_whose_spend_is_not_an_object(tmp_path, spent):
    """A spend value that isn't an object used to raise and drop the night; the rows around it still count."""
    log = tmp_path / pack_loop.REPORT_DIR / comparison_sample.RUNS_NAME
    log.parent.mkdir()
    good = json.dumps({"ended_at": NOW.isoformat(), "spent": {"anthropic": 3.5}})
    bad = f'{{"ended_at": "{NOW.isoformat()}", "spent": {spent}}}'
    log.write_text(f"{good}\n{bad}\n{good}\n")
    assert comparison_sample.spent_tonight(tmp_path, now=NOW) == {"anthropic": 7.0}
    assert comparison_sample.night_budgets(tmp_path, anthropic=10.0, now=NOW)["anthropic"] == 3.0


def test_spent_tonight_keeps_good_rows_past_a_damaged_byte_and_fails_closed_when_unreadable(tmp_path):
    # one bad byte in the runs log spoils only its own line, never tonight's whole spend (fail_open pack)
    log = tmp_path / pack_loop.REPORT_DIR / comparison_sample.RUNS_NAME
    log.parent.mkdir()
    row = json.dumps({"ended_at": NOW.isoformat(), "spent": {"anthropic": 3.5}}).encode()
    log.write_bytes(row + b"\n\xff\xfe garbage\n" + row + b"\n")
    assert comparison_sample.spent_tonight(tmp_path, now=NOW) == {"anthropic": 7.0}
    assert comparison_sample.night_budgets(tmp_path, anthropic=10.0, now=NOW)["anthropic"] == 3.0
    # no log at all is "nothing spent"; a log that exists but can't be read is not
    assert comparison_sample.spent_tonight(tmp_path / "none", now=NOW) == {}
    log.unlink()
    log.mkdir()
    with pytest.raises(OSError):
        comparison_sample.spent_tonight(tmp_path, now=NOW)


def test_premint_never_logs_the_session_store_it_could_not_parse(tmp_path: Path, monkeypatch, caplog) -> None:
    """pack-ai-code-auditor-9489069d39: a YAML error quotes the line it choked on, and the session store holds raw
    tokens: the log names the error's class, never its text."""
    import logging

    from auditor import agent_tokens

    store = tmp_path / "sessions.yaml"
    store.write_text("sessions:\n  claude-code:claude-opus-5.5: aat_SECRETSECRET: x\n", encoding="utf-8")
    monkeypatch.setenv("AI_AUDIT_AGENT_SESSION_TOKENS", str(store))
    monkeypatch.setattr(agent_tokens, "host_path", lambda p: p, raising=False)
    with caplog.at_level(logging.WARNING):
        pack_loop.premint(["claude-code:claude-opus-5.5"])
    assert "no session for" in caplog.text
    assert "SECRETSECRET" not in caplog.text


def test_a_stopped_arm_leaves_a_running_sample_without_moving_a_pack(tmp_path, monkeypatch, set_comparisons):
    """An arm stopped mid-sample (Gemini off LOW, 2026-12-13): the sample file still loads, the stopped arm has
    nothing runnable and nothing waits on it, the other arm's packs run as drawn, and interactive agents may take
    the stopped arm's packs again."""
    from auditor import clear_packs

    set_comparisons(OPEN)
    _queue(tmp_path, monkeypatch, {"big": 40, "mid": 40})
    doc = comparison_sample.draw(tmp_path, NAME, 3, now=NOW)
    _write_sample(set_comparisons, doc)
    set_comparisons(SAMPLED.replace(f'model: claude-haiku-5-5}}', f'model: claude-haiku-5-5, stop: 2026-12-01}}', 1))
    pl = comparison_sample.plan(tmp_path, NAME, now=NOW)
    haiku, sonnet = pl["arms"][HAIKU], pl["arms"][SONNET]
    assert haiku["stopped"] == "2026-12-01" and haiku["runnable"] == [] and haiku["n_at_most"] == 0
    assert all("the arm stopped on 2026-12-01" in why for why in haiku["never"])
    assert sorted(sonnet["runnable"]) == sorted(doc["arms"][SONNET]) and sonnet["stopped"] is None
    assert sorted(pl["runnable"]) == sorted(doc["arms"][SONNET])
    s = comparison_report.sample(tmp_path, NAME, 3, now=NOW)
    assert {a["agent"]: a["packs"] for a in s["arms"]} == {HAIKU: [], SONNET: doc["arms"][SONNET]}
    assert set(clear_packs.awaiting_sample(tmp_path)) == set(doc["arms"][SONNET])


def test_plan_never_marks_an_opus_tier_route_runnable_even_if_it_names_the_comparison(
    tmp_path: Path, monkeypatch, set_comparisons,
) -> None:
    """pack-ai-code-auditor-191a83a0f9: the tiers rule (r.tier == 'opus') must win even if route() returns
    r.comparison == name."""
    set_comparisons(OPEN)
    _queue(tmp_path, monkeypatch, {"big": 40, "mid": 40})
    doc = comparison_sample.draw(tmp_path, NAME, 2, now=NOW)
    _write_sample(set_comparisons, doc)
    target = doc["arms"][HAIKU][0]
    real_route = pack_loop.route

    def fake_route(p: pack_loop.Pick):
        if p.id == target:
            return pack_loop.Route(pack_loop.MODEL, "opus", "security: secret_exposure", NAME)
        return real_route(p)

    monkeypatch.setattr(pack_loop, "route", fake_route)
    pl = comparison_sample.plan(tmp_path, NAME, now=NOW)
    assert target not in pl["runnable"]
    assert target not in pl["arms"][HAIKU]["runnable"]
    assert any("Opus" in why for why in pl["arms"][HAIKU]["never"])


def test_the_config_digest_covers_the_sample_and_survives_a_missing_file(tmp_path, monkeypatch, set_comparisons):
    """#1139 reads a deal against the config that made it: a sample is part of that config, and a moment with no
    config file doesn't leave the digest blank once the file is back."""
    set_comparisons(OPEN)
    _queue(tmp_path, monkeypatch, {"big": 30, "mid": 20, "small": 8})
    doc = comparison_sample.draw(tmp_path, NAME, 5, now=NOW)
    _write_sample(set_comparisons, doc)
    first = comparisons.digest()
    assert len(first) == 12
    assert comparisons.walk(doc["arms"][HAIKU][0], "LOW", today=NOW.date()).config == first
    doc["arms"][HAIKU] = doc["arms"][HAIKU][1:]  # one pack fewer: the same config text, another population
    sample = comparisons.config_file().parent / "samples" / f"{NAME}.json"
    sample.write_text(json.dumps(doc))
    st = sample.stat()
    os.utime(sample, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))  # a later edit, on a coarse clock too
    second = comparisons.digest()
    assert second not in ("", first)
    path = comparisons.config_file()
    monkeypatch.setenv(comparisons.ENV, str(tmp_path / "none.yaml"))
    assert comparisons.digest() == "" and comparisons.walk("p", "LOW").config == ""
    monkeypatch.setenv(comparisons.ENV, str(path))
    assert comparisons.digest() == second


def test_a_routers_model_is_priced_by_its_own_name() -> None:
    """``openrouter/<maker>/<model>`` has two prefixes: the dry run must price it before the arm has any session."""
    from auditor import cost_efficiency

    ran = [{"model": "claude-haiku-5-5", "billing": "api", "cost_usd": 0.03}] * cost_efficiency.MIN_ESTIMATE_N
    est = comparison_report.session_estimate("openrouter/openai/gpt-5.6-luna", ran)
    assert est["usd"] and "scaled" in est["basis"]
