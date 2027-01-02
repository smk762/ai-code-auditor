"""The finder models' report (#1636) on made-up nights with a known answer: a real review cache, ledger and pack files,
no model call."""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from auditor import finder_paired, finder_report, job_models, llm_cache, pack_feedback
from auditor.config import RepoConfig
from auditor.llm_cache import ReviewCache
from auditor.model_registry import REGISTRY
from auditor.spend_ledger import get_ledger
from tests import test_finder_mix
from tests.test_cost_efficiency import _imports

OPUS, OPUS6, GROK, NEON = "claude-opus-5-5", "claude-opus-5-6", "grok-4.7", "gemini-4-neon"
DAY = 86400.0
NIGHT = datetime(2027, 1, 2, 3, tzinfo=UTC).timestamp()
NOW = datetime(2027, 1, 12, tzinfo=UTC)


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat()


class Nights:
    """Made-up nights. ``deal`` adds units of one model; ``packs`` turns the first of them into findings."""

    def __init__(self, root: Path) -> None:
        self.out, self.path = root / "reports", root / "cache.db"
        (self.out / "agent_packs").mkdir(parents=True)
        self.cache = ReviewCache(self.path)
        self.index: list[dict[str, Any]] = []
        self.n = 0

    def deal(self, model: str, n: int, *, state: str = "reviewed", why: str = "", at: float = NIGHT, opted_in: bool = True,
             risky: Any = None, nights: int = 1, usd: float = 0.0,
             first: str = "", reason: str = "") -> list[str]:
        keys = [f"k{self.n + i}" for i in range(n)]
        self.n += n
        if first:  # the model that was out has a row of its own for the unit
            llm_cache.time = SimpleNamespace(time=lambda: at)
            self.cache.add_deals({"key": f"{key}-first", "unit": f"u{key}", "repo": f"repo{i % 3}", "mix": "finders",
                                  "model": first, "effort": "medium", "first": first, "reason": "", "opted_in": 1,
                                  "risky": int(i % 4 == 0 if risky is None else risky), "chars": 100 + i % 50}
                                 for i, key in enumerate(keys))
            self.cache.add_deal_nights({f"{key}-first": ("delegated", f"{reason}: out") for key in keys})
        for night in range(nights):
            llm_cache.time = SimpleNamespace(time=lambda night=night: at + night * DAY)
            self.cache.add_deals({"key": key, "unit": f"u{key}", "repo": f"repo{i % 3}" if opted_in else "closed",
                                  "mix": "finders", "model": model, "effort": "medium", "first": first or model, "reason": reason,
                                  "opted_in": int(opted_in), "risky": int(i % 4 == 0 if risky is None else risky),
                                  "chars": 100 + i % 50} for i, key in enumerate(keys))
            self.cache.add_deal_nights({key: (state, why) for key in keys})
        if state == "reviewed":
            for key in keys:
                self.cache.put(key, model, "[]")
        if usd:
            for key in keys:
                get_ledger()._conn.execute(
                    "INSERT INTO spend (ts, lane, model, input_tokens, output_tokens, cost_usd, note, profile, request_key) "
                    "VALUES (?,?,?,0,0,?,'',?,?)", (at + 60, "audit_batch", model, usd, get_ledger().scope(),
                                                    f"xai:ab12:{key}" if model == GROK else f"batch:batches/1:{key}"))
            get_ledger()._conn.commit()
        return keys

    def packs(self, keys: list[str], what: str, *, days: float = 1.0, agent: str = "claude-code:claude-fable-5.2",
              found_by: dict[str, Any] | None = None, duplicate_of: str = "", severity: str = "MEDIUM") -> None:
        status, kind = {"confirmed": ("resolved", "repro"), "fixed": ("resolved", "tests"), "wrong": ("wontfix", ""),
                        "obsolete": ("obsolete", ""), "undecided": ("open", "")}[what]
        with sqlite3.connect(self.path) as db:
            for key in keys:
                pid = f"pack-r-{len(self.index):010d}"
                at = _iso(NIGHT + days * DAY)
                doc = {"work_item_id": pid, "status": status, "status_updated_at": at,
                       "provenance": {"detected_at": _iso(NIGHT), "source": "llm",
                                      "found_by": {"key": key, "mix": "finders"} if found_by is None else found_by},
                       "verification": {"evidence": {"kind": kind}} if kind else {},
                       "status_history": [] if status == "open" else [{"status": status, "at": at, "agent": agent}]}
                (self.out / "agent_packs" / f"{pid}.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
                self.index.append({"id": pid, "status": status, "severity": severity, "detected_at": _iso(NIGHT),
                                   "duplicate_of": duplicate_of, "path": f"agent_packs/{pid}.yaml"})
                db.execute("UPDATE reviews SET response = ? WHERE key = ?", (json.dumps(
                    [{"title": "t", "severity": severity, "description": "d", "line": 1}]), key))
        (self.out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": self.index}), encoding="utf-8")

    def model(self, model: str, n: int, confirmed: int, wrong: int, **kw: Any) -> list[str]:
        keys = self.deal(model, n, **kw)
        self.packs(keys[:confirmed], "confirmed")
        self.packs(keys[confirmed:confirmed + wrong], "wrong")
        return keys

    def report(self, **kw: Any) -> dict[str, Any]:
        return finder_report.build(self.out, now=NOW, cache_path=self.path, **kw)


@pytest.fixture
def nights(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Nights:
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "spend.db"))
    monkeypatch.setattr(llm_cache, "time", llm_cache.time)  # put the clock back after a made-up night
    return Nights(tmp_path)


def _arm(rep: dict[str, Any], model: str) -> dict[str, Any]:
    return next(a for a in rep["arms"] if a["model"] == model)


def _pair(rep: dict[str, Any], a: str, b: str) -> dict[str, Any]:
    return next(p for p in rep["pairs"] if (p["a"], p["b"]) == (a, b))


def test_a_planted_better_model_is_found_with_its_numbers(nights: Nights) -> None:
    nights.model(OPUS, 1000, confirmed=80, wrong=20, usd=0.01)
    nights.model(OPUS6, 1000, confirmed=20, wrong=60, usd=0.02)
    rep = nights.report()
    p = _pair(rep, OPUS, OPUS6)
    assert rep["missing"] == [] and p["verdict"] == "better" and p["adjusted_for"] == []
    assert {k: m["state"] for k, m in p["measures"].items()} == {
        "confirmed_units": "better", "wrong_share": "better", "usd_per_confirmed": "better"}
    m = p["measures"]
    assert (m["confirmed_units"]["a"], m["confirmed_units"]["b"], m["confirmed_units"]["gap"]) == (0.08, 0.02, 0.06)
    assert (m["wrong_share"]["a"], m["wrong_share"]["b"]) == (0.2, 0.75)
    # $10 for 80 and $20 for 20: a dollar in eight
    assert (m["usd_per_confirmed"]["a"], m["usd_per_confirmed"]["b"], m["usd_per_confirmed"]["gap"]) == (0.125, 1.0, 0.125)
    a = _arm(rep, OPUS)
    assert a["packs"]["confirmed_per_100_units"]["rate"] == 8.0 and a["findings"]["per_100_units"]["rate"] == 10.0
    assert a["findings"]["by_severity"]["MEDIUM"] == 100 and a["packs"]["confirmed_medium_up"] == 80
    assert a["cost"]["usd"] == pytest.approx(10) and a["cost"]["per_unit"] == 0.01
    assert a["cost"]["per_finding"]["usd"] == 0.1 and a["cost"]["per_confirmed"]["usd"] == 0.125
    lo, hi = a["packs"]["confirmed_share"]["interval"]  # exact, 95%: 80 of 100
    assert (a["packs"]["confirmed_share"]["share"], round(lo, 3), round(hi, 3)) == (0.8, 0.708, 0.873)


def test_the_worse_model_first_reads_worse(nights: Nights) -> None:
    nights.model(OPUS, 1000, confirmed=20, wrong=60, usd=0.02)
    nights.model(OPUS6, 1000, confirmed=80, wrong=20, usd=0.01)
    assert {m["state"] for m in _pair(nights.report(), OPUS, OPUS6)["measures"].values()} == {"worse"}


def test_two_equal_models_get_no_verdict(nights: Nights) -> None:
    for m in (OPUS, OPUS6):
        nights.model(m, 1000, confirmed=40, wrong=20, usd=0.01)
    p = _pair(nights.report(), OPUS, OPUS6)
    assert {m["state"] for m in p["measures"].values()} == {"not_enough_data"}
    c = p["measures"]["confirmed_units"]
    assert c["gap"] == 0 and c["interval"][0] < 0 < c["interval"][1] and "no difference" in c["why"]


def test_a_gap_that_one_pair_alone_would_show_is_not_a_verdict_among_all_pairs(nights: Nights) -> None:
    nights.model(OPUS, 1000, confirmed=40, wrong=10)
    nights.model(OPUS6, 1000, confirmed=20, wrong=10)
    c = _pair(nights.report(), OPUS, OPUS6)["measures"]["confirmed_units"]
    assert c["interval"][0] > 0 and c["state"] == "not_enough_data"


def test_too_few_units_get_no_verdict_whatever_the_gap(nights: Nights) -> None:
    nights.model(OPUS, 1000, confirmed=20, wrong=20)
    nights.model(OPUS6, 90, confirmed=45, wrong=0)
    p = _pair(nights.report(), OPUS, OPUS6)
    assert p["verdict"] == "not_enough_data" and "under 100" in p["measures"]["confirmed_units"]["why"]
    assert p["measures"]["confirmed_units"]["interval"][1] < 0  # the numbers would have said worse


def test_a_mostly_deferred_model_is_shown_and_gets_no_verdict(nights: Nights) -> None:
    nights.model(OPUS, 1000, confirmed=20, wrong=20)
    nights.model(GROK, 200, confirmed=60, wrong=5)
    nights.deal(GROK, 700, state="deferred", why="xai's share is used up", nights=3)
    nights.deal(GROK, 10, state="failed", why="timed out")
    rep = nights.report()
    u = _arm(rep, GROK)["units"]
    assert (u["dealt"], u["reviewed"], u["not_reviewed"]) == (910, 200, {"deferred": 700, "failed": 10})
    assert (u["deferred_ever"], u["nights_deferred"], u["why"]) == (700, 2100, {"xai's share is used up": 2100})
    p = _pair(rep, OPUS, GROK)
    assert p["verdict"] == "not_enough_data" and "200 of its 910 units" in p["measures"]["confirmed_units"]["why"]


def test_undecided_findings_are_never_wrong_and_uneven_decision_speed_holds_the_verdict(nights: Nights) -> None:
    nights.model(OPUS, 1000, confirmed=80, wrong=20)
    keys = nights.deal(OPUS6, 1000)
    nights.packs(keys[:20], "confirmed")
    nights.packs(keys[20:100], "undecided")
    nights.packs(keys[100:105], "obsolete")
    nights.packs(keys[105:108], "wrong", duplicate_of="pack-r-1")
    rep = nights.report()
    packs = _arm(rep, OPUS6)["packs"]
    assert (packs["wrong_share"]["k"], packs["wrong_share"]["n"], packs["undecided"], packs["no_verdict"]) == (0, 20, 80, 8)
    assert packs["decided_share"]["share"] == round(28 / 108, 4)
    p = _pair(rep, OPUS, OPUS6)
    assert p["verdict"] == "not_enough_data" and "equally fast" in p["measures"]["confirmed_units"]["why"]


@pytest.mark.parametrize("answer, wrong, no_verdict, false_positive", [
    ("leave", 0, 3, 0), ("not_a_defect", 3, 0, 3), ("fix", 0, 3, 0)])  # fix: an agent closed it later all the same
def test_a_finding_a_person_left_as_real_is_not_wrong(nights: Nights, answer: str, wrong: int, no_verdict: int,
                                                      false_positive: int) -> None:
    keys = nights.deal(OPUS, 100)
    nights.packs(keys[:3], "wrong")
    for e in nights.index:
        pack_feedback.record(nights.out, e["id"], category="needs_human", message="fix it or leave it?")
        pack_feedback.record(nights.out, e["id"], category="false_positive" if answer == "not_a_defect" else "decided", by="token",
                             message="not worth the change", answer={"answer": answer, "was": "open"})
    got = _arm(nights.report(), OPUS)["packs"]
    assert (got["wrong_share"]["k"], got["no_verdict"], got["false_positive"]) == (wrong, no_verdict, false_positive)


def test_closed_repos_the_model_before_the_mix_and_the_hunt_stay_out(nights: Nights) -> None:
    keys = nights.deal(OPUS, 100, usd=0.01)
    nights.packs(keys[:5], "confirmed")
    shut = nights.deal(OPUS, 40, opted_in=False, usd=1.0)
    nights.packs(shut[:30], "wrong")
    nights.packs(["old"] * 3, "wrong", found_by={"model": OPUS, "effort": "medium"})  # before the mix: no key
    nights.packs(["hunt"], "wrong", found_by={"model": OPUS, "mix": "finders", "opted_in": True})
    a = _arm(nights.report(), OPUS)
    assert (a["units"]["dealt"], a["units"]["closed_left_out"]) == (100, 40)
    assert (a["packs"]["new"], a["packs"]["confirmed"], a["findings"]["total"]) == (5, 5, 5)
    assert a["cost"]["usd"] == pytest.approx(1.0)


def test_a_model_that_got_only_risky_units_is_compared_on_risky_units(nights: Nights) -> None:
    """Both models confirm a bug in 12% of risky units and 1% of the others. Grok's budget reached only the risky ones."""
    nights.model(OPUS, 500, confirmed=60, wrong=10, risky=True)
    nights.model(OPUS, 1500, confirmed=15, wrong=10, risky=False)
    nights.model(GROK, 500, confirmed=60, wrong=10, risky=True)
    nights.deal(GROK, 400, state="deferred", why="budget", risky=False)
    rep = nights.report()
    assert _arm(rep, GROK)["balance"]["risk"]["off"] is True
    p = _pair(rep, OPUS, GROK)
    c = p["measures"]["confirmed_units"]
    assert "risk" in p["adjusted_for"] and c["gap"] == 0 and c["state"] == "not_enough_data" and c["n_a"] == 500

    # the same units without the adjustment: Grok would look three times as good
    units, _ = finder_report.read_units(nights.path, "finders")
    done = {u.key: u for u in units if u.reviewed_at is not None}
    packs = finder_report.read_packs(nights.out, done)
    sides = [finder_report.Side({**_arm(rep, m), "balance": {}}, [u for u in done.values() if u.model == m],
                                [k for k in packs if done[k.unit].model == m]) for m in (OPUS, GROK)]
    raw = finder_report.pair(*sides, pairs=21, factors={}, missing=[], now=NOW.timestamp())
    assert raw["verdict"] == "worse"


def test_an_uneven_deal_is_adjusted_for_though_nothing_waits(nights: Nights) -> None:
    nights.model(OPUS, 500, confirmed=60, wrong=10, risky=True)
    nights.model(OPUS, 1500, confirmed=15, wrong=10, risky=False)
    nights.model(OPUS6, 500, confirmed=60, wrong=10, risky=True)
    p = _pair(nights.report(), OPUS, OPUS6)
    assert "risk" in p["adjusted_for"] and p["measures"]["confirmed_units"]["gap"] == 0


def test_units_reviewed_for_a_model_that_was_out_are_shown_apart_and_compared_with_nothing(nights: Nights) -> None:
    for m in (OPUS, OPUS6):
        nights.model(m, 1000, confirmed=40, wrong=20, usd=0.01)
    nights.model(GROK, 600, confirmed=24, wrong=12, usd=0.01)
    shut = nights.report()
    grok_takes = nights.deal(GROK, 100, first=NEON, reason="offline", usd=0.5)
    nights.packs(grok_takes[:50], "wrong")
    before = nights.report()
    assert _arm(before, GROK)["cost"] == _arm(shut, GROK)["cost"] and _arm(before, GROK)["cost"]["usd"] == pytest.approx(6)
    taken = nights.deal(OPUS, 300, first=GROK, reason="exhausted", usd=0.05)  # Opus is lucky on Grok's units
    nights.packs(taken[:200], "confirmed")
    nights.deal(OPUS6, 50, first=GROK, reason="offline")
    rep = nights.report()
    for key in ("findings", "packs", "cost", "speed", "judged_by"):
        assert _arm(rep, OPUS)[key] == _arm(before, OPUS)[key], key
    assert _pair(rep, OPUS, OPUS6)["measures"] == _pair(before, OPUS, OPUS6)["measures"]
    assert _arm(rep, OPUS)["delegated"] == {"handed_over": 0, "why": {}, "taken_on": 300, "taken_reviewed": 300,
                                            "taken_new_packs": 200, "taken_confirmed": 200}
    g = _arm(rep, GROK)
    assert (g["delegated"]["handed_over"], g["delegated"]["why"]) == (350, {"exhausted": 300, "offline": 50})
    assert (g["units"]["dealt"], g["units"]["reviewed"], g["units"]["not_reviewed"]) == (950, 600, {})
    assert "risk" in _pair(rep, OPUS, GROK)["adjusted_for"] and "risk" not in _pair(rep, OPUS, OPUS6)["adjusted_for"]
    assert "handed over 350 units" in finder_report.render(rep)


def test_units_asked_twice_are_counted_and_both_calls_charged(nights: Nights, monkeypatch: pytest.MonkeyPatch) -> None:
    nights.deal(GROK, 10, usd=0.01)
    again = nights.deal(GROK, 3, why="asked again", usd=0.01)
    nights.deal(GROK, 2, state="failed", why="its answer couldn't be read, asked again")
    monkeypatch.setattr(llm_cache, "time", SimpleNamespace(time=lambda: NIGHT))
    _charge(f"xai:cd34:{again[0]}", 0.04, GROK)
    rep = nights.report()
    g = _arm(rep, GROK)
    assert (g["units"]["asked_again"], g["units"]["reviewed"], g["units"]["not_reviewed"]) == (5, 13, {"failed": 2})
    assert g["cost"]["usd"] == pytest.approx(0.17)
    assert "5 asked a second time" in finder_report.render(rep)


def test_a_unit_its_first_model_reviewed_later_is_its_own(nights: Nights) -> None:
    """Grok was out and so was the model that took the unit on; the next night Grok reviewed it itself."""
    nights.deal(OPUS6, 5, first=GROK, reason="offline", state="delegated", why="exhausted: no money")
    keys = [f"{k}-first" for k in ("k0", "k1", "k2")]
    llm_cache.time = SimpleNamespace(time=lambda: NIGHT + DAY)
    for key in keys:
        nights.cache.put(key, GROK, "[]")
    nights.cache.add_deal_nights({k: ("reviewed", "") for k in keys})
    rep = nights.report()
    g = _arm(rep, GROK)
    assert (g["units"]["dealt"], g["units"]["reviewed"], g["delegated"]["handed_over"]) == (5, 3, 2)
    assert _arm(rep, OPUS6)["delegated"]["taken_on"] == 0  # it passed them on too


def test_a_pair_is_compared_over_the_nights_both_reviewed(nights: Nights) -> None:
    """Both confirm a bug in 5% of units on the first night. Grok is out on the second, when 15% hold one."""
    nights.model(OPUS, 1000, confirmed=50, wrong=20)
    nights.model(GROK, 1000, confirmed=50, wrong=20)
    nights.model(OPUS, 1000, confirmed=150, wrong=20, at=NIGHT + DAY)
    nights.model(OPUS6, 1000, confirmed=150, wrong=20, at=NIGHT + DAY)
    nights.deal(NEON, 900, first=GROK, reason="offline", at=NIGHT + DAY)
    rep = nights.report()
    p = _pair(rep, OPUS, GROK)
    c = p["measures"]["confirmed_units"]
    assert p["nights"] == {"a": 2, "b": 1, "shared": 1}
    assert (c["n_a"], c["n_b"], c["gap"], c["state"]) == (1000, 1000, 0, "not_enough_data") and "no difference" in c["why"]
    assert _pair(rep, OPUS6, GROK)["nights"]["shared"] == 0
    assert _pair(rep, OPUS6, GROK)["measures"]["confirmed_units"]["state"] == "not_enough_data"


def test_the_hour_a_models_reviews_came_back_does_not_split_a_night(nights: Nights) -> None:
    """One model's batch is read back two hours after the other's: the same night, so every unit is compared."""
    nights.model(OPUS, 1000, confirmed=80, wrong=20)
    nights.model(OPUS6, 1000, confirmed=20, wrong=20, at=NIGHT + 7200)
    p = _pair(nights.report(), OPUS, OPUS6)
    c = p["measures"]["confirmed_units"]
    assert p["adjusted_for"] == [] and (c["n_a"], c["n_b"], c["state"]) == (1000, 1000, "better")


def test_models_with_uneven_nights_are_compared_night_by_night(nights: Nights) -> None:
    """Both confirm a bug in 5% of the first night's units and 15% of the second's. Most of one's units are the second's."""
    nights.model(OPUS, 1000, confirmed=50, wrong=20)
    nights.model(OPUS, 200, confirmed=30, wrong=20, at=NIGHT + DAY)
    nights.model(OPUS6, 200, confirmed=10, wrong=20)
    nights.model(OPUS6, 1000, confirmed=150, wrong=20, at=NIGHT + DAY)
    p = _pair(nights.report(), OPUS, OPUS6)
    assert p["adjusted_for"] == ["night"] and p["measures"]["confirmed_units"]["gap"] == 0


def test_a_comparison_across_nights_sums_each_nights_endpoints(nights: Nights) -> None:
    """The interval a pair publishes, adjusted across nights, sums each night's exact endpoints.

    Both nights confirm 10% then 90%. One model's units are mostly the first night, the other's the second, so the
    comparison is within nights. A root-sum-square of the night deviations would publish a narrower interval.
    """
    from auditor import binomial, cost_efficiency

    nights.model(OPUS, 10, confirmed=1, wrong=0, risky=False)
    nights.model(OPUS, 40, confirmed=36, wrong=0, risky=False, at=NIGHT + DAY)
    nights.model(OPUS6, 40, confirmed=4, wrong=0, risky=False)
    nights.model(OPUS6, 10, confirmed=9, wrong=0, risky=False, at=NIGHT + DAY)
    p = _pair(nights.report(), OPUS, OPUS6)
    assert p["adjusted_for"] == ["night"]
    conf = finder_report.CONF

    def summed(strata: list[tuple[int, int]]) -> tuple[float, float, float]:
        # each night has 50 units across the two models, so the nights weigh the same
        estimate = low = high = 0.0
        for k, n in strata:
            share, (a, b) = k / n, binomial.interval(k, n, conf)
            estimate += 0.5 * share
            low += 0.5 * a
            high += 0.5 * b
        return estimate, low, high

    lo, hi = cost_efficiency.diff_bounds(summed([(1, 10), (36, 40)]), summed([(4, 40), (9, 10)]))
    assert p["measures"]["confirmed_units"]["interval"] == [round(lo, 4), round(hi, 4)]


def test_who_judged_is_shown_and_a_models_own_verdicts_apart(nights: Nights) -> None:
    keys = nights.deal(OPUS, 100)
    nights.packs(keys[:4], "wrong", agent="claude-code:claude-opus-5.5")
    nights.packs(keys[4:7], "confirmed", agent="cursor:grok-4.7")
    nights.packs(keys[7:8], "fixed", agent="")
    a = _arm(nights.report(), OPUS)
    assert a["judged_by"] == {"claude-code:claude-opus-5.5": 4, "cursor:grok-4.7": 3, "not recorded": 1}
    assert a["own"] == {"confirmed": 0, "fixed": 0, "wrong": 4} and a["others"] == {"confirmed": 3, "fixed": 1, "wrong": 0}


def _charge(key: str | None, usd: float, model: str = OPUS, at: float = NIGHT + 90) -> None:
    ledger = get_ledger()
    ledger._conn.execute("INSERT INTO spend (ts, lane, model, input_tokens, output_tokens, cost_usd, note, profile, "
                         "request_key) VALUES (?,?,?,0,0,?,'',?,?)", (at, "audit_batch", model, usd, ledger.scope(), key))
    ledger._conn.commit()


def test_a_review_from_before_the_mix_is_not_this_weeks(nights: Nights) -> None:
    """Opus reviewed the same keys 60 days ago. Those of its units that wait, failed or went to another count as such."""
    for m in (OPUS, OPUS6):
        nights.model(m, 1500, confirmed=90, wrong=30, usd=0.01)
    old = nights.deal(OPUS, 900, state="deferred", why="budget") + nights.deal(OPUS, 5, state="failed")
    old += [f"{k}-first" for k in nights.deal(OPUS6, 400, first=OPUS, reason="exhausted")]
    before = nights.report()
    llm_cache.time = SimpleNamespace(time=lambda: NIGHT - 60 * DAY)
    for key in old:
        nights.cache.put(key, OPUS, "[]")
    rep = nights.report()
    u = _arm(rep, OPUS)["units"]
    assert (u["dealt"], u["reviewed"], u["not_reviewed"]) == (2805, 1500, {"deferred": 900, "failed": 5})
    assert _arm(rep, OPUS)["delegated"]["handed_over"] == 400
    assert (rep["arms"], rep["pairs"]) == (before["arms"], before["pairs"])
    assert _pair(rep, OPUS, OPUS6)["measures"]["confirmed_units"]["gap"] == 0


def test_a_review_read_back_later_counts_though_the_nights_record_was_not_written(nights: Nights) -> None:
    key, = nights.deal(OPUS, 1, state="running")
    llm_cache.time = SimpleNamespace(time=lambda: NIGHT + 2 * DAY)
    nights.cache.put(key, OPUS, "[]")
    assert _arm(nights.report(), OPUS)["units"]["reviewed"] == 1


def test_dollars_per_confirmed_finding_count_the_units_whose_findings_count(nights: Nights) -> None:
    """Risky units cost four cents and others one, with either model. Grok reached only its risky ones."""
    for m in (OPUS, GROK):
        nights.model(m, 1000, confirmed=120, wrong=20, risky=True, usd=0.04)
    nights.model(OPUS, 1500, confirmed=15, wrong=5, risky=False, usd=0.01)
    nights.deal(GROK, 900, state="deferred", why="budget", risky=False)
    m = _pair(nights.report(), OPUS, GROK)["measures"]["usd_per_confirmed"]
    assert (m["a"], m["b"], m["gap"], m["state"]) == (0.3333, 0.3333, 1.0, "not_enough_data")


def test_dollars_per_confirmed_finding_count_only_the_shared_nights(nights: Nights) -> None:
    """The second night, which Grok was out for, cost three times as much a unit."""
    for m in (OPUS, GROK):
        nights.model(m, 1500, confirmed=120, wrong=20, usd=0.02)
    nights.model(OPUS, 1500, confirmed=120, wrong=20, usd=0.06, at=NIGHT + DAY)
    nights.deal(NEON, 900, first=GROK, reason="offline", at=NIGHT + DAY)
    m = _pair(nights.report(), OPUS, GROK)["measures"]["usd_per_confirmed"]
    assert (m["a"], m["b"], m["gap"], m["state"]) == (0.25, 0.25, 1.0, "not_enough_data")


def test_a_pairs_dollars_include_calls_that_failed(nights: Nights) -> None:
    for m in (OPUS, GROK):
        nights.model(m, 1000, confirmed=100, wrong=20, usd=0.01)
    nights.deal(GROK, 500, state="failed", why="timed out", usd=0.02)
    m = _pair(nights.report(), OPUS, GROK)["measures"]["usd_per_confirmed"]
    assert m["a"] == 0.1 and m["b"] == pytest.approx(0.2, abs=0.01)


def test_the_minimum_is_of_the_units_compared_not_of_all_reviewed(nights: Nights) -> None:
    """Sonnet reviewed 205 units, but only 20 in the risk group Grok reviewed, and was lucky there."""
    sonnet = "claude-sonnet-5-5"
    nights.model(GROK, 500, confirmed=30, wrong=10, risky=True)
    nights.deal(GROK, 300, state="deferred", risky=False)
    nights.model(sonnet, 20, confirmed=12, wrong=0, risky=True)
    nights.model(sonnet, 185, confirmed=20, wrong=3, risky=False)
    p = _pair(nights.report(), GROK, sonnet)
    c = p["measures"]["confirmed_units"]
    assert c["n_b"] == 20 and c["interval"][1] < 0  # the numbers would have said worse
    assert p["verdict"] == "not_enough_data" and "20 reviewed units to compare, under 100" in c["why"]


def test_a_repeat_report_does_not_hide_who_judged(nights: Nights, monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the real pack writer: a scan that reports a wontfix pack's finding again adds an entry without an agent."""
    from auditor.agent_pack import emit_packs_from_findings, load_pack, update_pack_status
    from auditor.contracts import Finding

    key = nights.deal(OPUS, 10)[0]
    finding = Finding(id="f1", type="bug", severity="LOW", repo="repo0", file_path="a.py", line=1, title="t", description="d",
                      evidence="e", recommendation="r", source="llm", detected_at=_iso(NIGHT),
                      found_by={"key": key, "mix": "finders"})
    emit_packs_from_findings([finding], output_dir=nights.out)
    pid = json.loads((nights.out / "agent_packs" / "INDEX.json").read_text(encoding="utf-8"))["packs"][0]["id"]
    with monkeypatch.context() as m:
        m.setattr("auditor.action_log.agent", lambda: "claude-code:claude-opus-5.5")
        update_pack_status(nights.out, pid, "wontfix", "not a bug")
    emit_packs_from_findings([finding], output_dir=nights.out)
    last = (load_pack(nights.out, pid) or {})["status_history"][-1]
    assert "status" not in last and "reported again" in last["note"]
    a = _arm(nights.report(), OPUS)
    assert a["judged_by"] == {"claude-code:claude-opus-5.5": 1} and a["own"]["wrong"] == 1


def test_a_unit_with_a_second_key_after_a_prompt_change_counts_once(nights: Nights) -> None:
    keys = nights.deal(OPUS, 10, usd=0.01) + nights.deal(OPUS, 5, state="deferred", why="budget")
    llm_cache.time = SimpleNamespace(time=lambda: NIGHT + DAY)
    nights.cache.add_deals({"key": f"{k}-v3", "unit": f"u{k}", "repo": "repo0", "mix": "finders", "model": OPUS,
                            "effort": "high", "first": OPUS, "reason": "", "opted_in": 1, "risky": 0, "chars": 100}
                           for k in keys[5:])  # five reviewed under both keys, five under the new one only
    for k in keys[5:]:
        nights.cache.put(f"{k}-v3", OPUS, "[]")
        _charge(f"batch:batches/2:{k}-v3", 0.1, at=NIGHT + DAY)
    rep = nights.report()
    a = _arm(rep, OPUS)
    assert (a["units"]["dealt"], a["units"]["reviewed"], a["units"]["nights"]) == (15, 15, 1)
    assert a["units"]["deferred_ever"] == 5
    assert a["cost"]["usd"] == pytest.approx(0.6) and rep["spend"]["reviewed_again"] == pytest.approx(0.5)


def test_a_unit_whose_taker_was_out_too_waits_and_is_not_handed_over(nights: Nights) -> None:
    keys = nights.deal(OPUS6, 6, first=GROK, reason="offline")
    db = sqlite3.connect(nights.path)
    try:  # what the batch review leaves: the taker's row has no night; the model that was out keeps its own row
        db.execute("DELETE FROM reviews")
        db.executemany("DELETE FROM deal_nights WHERE key = ?", [(k,) for k in keys])
        db.executemany("UPDATE deal_nights SET state = 'deferred' WHERE key = ?", [(f"{k}-first",) for k in keys])
        db.commit()
    finally:
        db.close()
    rep = nights.report()
    g = _arm(rep, GROK)
    assert (g["units"]["dealt"], g["units"]["not_reviewed"], g["delegated"]["handed_over"]) == (6, {"deferred": 6}, 0)
    assert _arm(rep, OPUS6)["delegated"]["taken_on"] == 0


def test_a_unit_handed_over_on_a_later_night_stays_with_the_night_it_was_dealt(nights: Nights) -> None:
    nights.model(OPUS, 1000, confirmed=60, wrong=20)
    nights.model(GROK, 320, confirmed=20, wrong=10)
    keys = nights.deal(GROK, 600, state="deferred", why="budget")
    llm_cache.time = SimpleNamespace(time=lambda: NIGHT + DAY)
    nights.cache.add_deals({"key": f"{k}-t", "unit": f"u{k}", "repo": "repo0", "mix": "finders", "model": NEON,
                            "effort": "medium", "first": GROK, "reason": "offline", "opted_in": 1, "risky": 0, "chars": 100}
                           for k in keys)
    nights.cache.add_deal_nights({f"{k}-t": ("reviewed", "") for k in keys} | {k: ("delegated", "offline") for k in keys})
    p = _pair(nights.report(), OPUS, GROK)
    assert "320 of its 920 units" in p["measures"]["confirmed_units"]["why"]


def test_all_of_the_lanes_spend_is_accounted_for(nights: Nights) -> None:
    nights.deal(OPUS, 10, usd=0.01)
    nights.deal(OPUS, 10, opted_in=False, usd=0.02)
    nights.deal(OPUS6, 10, first=OPUS, reason="offline", usd=0.03)
    _charge(None, 5.0)  # a synchronous call
    _charge("batch:batches/9:gone", 0.5)
    rep = nights.report()
    assert rep["spend"] == pytest.approx({"own": 0.1, "closed_repos": 0.2, "taken_on": 0.3, "reviewed_again": 0,
                                          "not_matched": 5.5})
    assert "$5.50 not matched to a unit" in finder_report.render(rep)
    assert _arm(rep, OPUS)["cost"]["usd"] == pytest.approx(0.1)


def test_the_window_comes_from_the_data_or_the_options(nights: Nights) -> None:
    nights.deal(OPUS, 10)
    nights.deal(OPUS, 7, at=NIGHT + 5 * DAY)
    assert (nights.report()["from"], _arm(nights.report(), OPUS)["units"]["reviewed"]) == ("2027-01-02T03:00:00+00:00", 17)
    assert _arm(nights.report(end=date(2027, 1, 2)), OPUS)["units"]["reviewed"] == 10
    assert _arm(nights.report(start=date(2027, 1, 7)), OPUS)["units"]["reviewed"] == 7
    assert _arm(nights.report(start=date(2027, 1, 8)), OPUS)["units"]["dealt"] == 0
    late = nights.deal(OPUS6, 1, state="running")  # dealt on the first day, read back three days later
    llm_cache.time = SimpleNamespace(time=lambda: NIGHT + 3 * DAY)
    nights.cache.put(late[0], OPUS6, "[]")
    nights.cache.add_deal_nights({late[0]: ("reviewed", "")})
    assert _arm(nights.report(), OPUS6)["units"]["reviewed"] == 1
    assert _arm(nights.report(end=date(2027, 1, 2)), OPUS6)["units"]["not_reviewed"] == {"running": 1}


def test_a_cache_without_the_nightly_records_says_so_and_gives_no_verdict(nights: Nights) -> None:
    nights.model(OPUS, 1000, confirmed=80, wrong=20)
    nights.model(OPUS6, 1000, confirmed=20, wrong=60)
    with sqlite3.connect(nights.path) as db:
        db.execute("DROP TABLE deal_nights")
        db.execute("ALTER TABLE deals DROP COLUMN risky")
    rep = nights.report()
    assert "deals.risky" in rep["missing"] and "deal_nights.state" in rep["missing"]
    assert _pair(rep, OPUS, OPUS6)["verdict"] == "not_enough_data"
    assert "Not recorded" in finder_report.render(rep)


def test_the_report_lists_models_in_the_mixs_order_and_says_what_it_cannot_see(nights: Nights) -> None:
    nights.model(OPUS, 200, confirmed=1, wrong=20)
    nights.model(NEON, 200, confirmed=60, wrong=0)
    rep = nights.report()
    order = [a.model for a in REGISTRY.mixes["finders"].arms]
    assert [a["model"] for a in rep["arms"]] == order and len(rep["pairs"]) == 21
    text = finder_report.render(rep)
    assert "not a ranking" in text and "timid model" in text and "what a model missed" in text
    assert "not corrected together" in text and "3.5 to 7%" in text and "1 to 2.7%" in text
    assert "not enough data to compare models" in rep["hunt"]["text"]


def test_the_route_serves_the_stored_report_in_its_shape(nights: Nights, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from auditor import api_app as api
    from auditor.api_models.trust import Finders

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(nights.out))
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE_PATH", str(nights.path))
    client = TestClient(api.app)
    assert client.get("/audit/trust/finders.json").status_code == 404
    nights.model(OPUS, 200, confirmed=20, wrong=5, usd=0.01)
    nights.model(GROK, 200, confirmed=20, wrong=5, usd=0.02)
    finder_report.refresh(nights.out, now=NOW)
    got = client.get("/audit/trust/finders.json")
    assert got.status_code == 200 and Finders.model_validate(got.json())
    assert _arm(got.json(), GROK)["units"]["reviewed"] == 200
    assert _arm(got.json(), GROK)["cost"]["usd"] == pytest.approx(4.0)


def test_nothing_that_ranks_gates_or_routes_reads_it() -> None:
    root = Path(finder_report.__file__).resolve().parent
    readers = {
        ".".join(p.relative_to(root).with_suffix("").parts)
        for p in root.rglob("*.py")
        if _imports(p, root) & {"finder_report", "finder_paired"}
    }
    assert readers == {"routes.trust"}


# ── the paired sample's price ────────────────────────────────────────────────

def test_the_paired_sample_is_priced_without_a_call_on_open_repos_only(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    import requests

    def no_call(*_: Any, **__: Any) -> Any:
        raise AssertionError("a model call")

    monkeypatch.setattr(requests, "post", no_call)
    monkeypatch.setattr("auditor.llm_client.LLMClient.generate", no_call)
    monkeypatch.setattr(job_models, "repo_block",
                        lambda repo: lambda m: "" if repo == "open" or m.startswith("claude") else "not_opted_in")
    repos = []
    for name in ("open", "closed"):
        (tmp_path / name).mkdir()
        for i in range(12):
            body = "password = 1" if i % 2 else "return 1"
            (tmp_path / name / f"m{i}.py").write_text(f"def f{i}():\n    {body}\n", encoding="utf-8")
        repos.append(RepoConfig(name=name, path=str(tmp_path / name)))
    models = REGISTRY.mixes["finders"].models
    picked = finder_paired.draw(repos, models, 8)
    assert {r.name for _, r in picked} == {"open"} and len({u.symbol for u, _ in picked}) == 8
    assert sum("password" in u.raw_text for u, _ in picked) == 4
    assert [u.symbol for u, _ in finder_paired.draw(repos, models, 8)] == [u.symbol for u, _ in picked]

    monkeypatch.setattr("auditor.batch_review.estimate_usd", lambda *_: 0.01)
    est = finder_paired.price(repos, units=8)
    assert set(est["usd"]) == set(models) and est["reviews"] == 56
    assert est["usd"][OPUS] == pytest.approx(0.08) and est["usd"][GROK] == pytest.approx(
        0.16 * 43 / 31, abs=1e-4)  # xAI: full price, and 12 of 31 reviews asked twice
    assert est["total_usd"] == pytest.approx(0.48 + 0.16 * 43 / 31, abs=1e-4)
    assert "no model was called" in finder_paired.render(est)
    assert finder_paired.price(repos, units=500)["units"] < 500
    many = [(picked[0][0], picked[0][1])] * 200
    monkeypatch.setattr(finder_paired, "draw", lambda *_: many)
    est = finder_paired.price(repos)
    assert (est["known_bugs"], est["known_bugs_per_pair"]) == (100, 71)  # two of seven finders' bugs drop out
    assert [round(v, 2) for v in est["detectable"].values()] == [0.21, 0.29, 0.36]


def test_the_cli_only_prices_the_sample(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    import cli

    monkeypatch.setattr(cli, "load_ecosystem_config", lambda: SimpleNamespace(repos=[], output_dir="unused"))
    parser = cli._build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["mix", "paired"])
    cli._run_mix(parser.parse_args(["mix", "paired", "--dry-run"]))
    assert "no model was called" in capsys.readouterr().out


# ── on what the batch review itself records ──────────────────────────────────

world = test_finder_mix.world  # the fixture


def test_a_real_night_of_the_mix_reads_back_unit_by_unit(world: SimpleNamespace, tmp_path: Path) -> None:
    """The real prefetch, cache-only pass and pack writer; only the providers are fakes. Every unit gets one LOW finding."""
    from auditor.agent_pack import emit_packs_from_findings
    from auditor.llm_client import LLMClient
    from auditor.repo_auditor import run_repo_audit

    stats = world.night()
    client = LLMClient()
    client.cache_only, client.reviewers = True, stats.reviewers
    out = tmp_path / "out"
    for repo in world.repos:
        found = run_repo_audit(repo, llm=client)[1]
        emit_packs_from_findings(found, output_dir=out, repo_paths={repo.name: repo.path})
    rep = finder_report.build(out)
    assert rep["missing"] == []
    for a in rep["arms"]:
        mine = stats.arms[a["model"]]
        n = mine["dealt"] - mine["closed"]
        assert a["delegated"]["taken_on"] == a["delegated"]["handed_over"] == 0
        assert (a["units"]["reviewed"], a["units"]["closed_left_out"]) == (n, mine["closed"])
        assert (a["findings"]["by_severity"]["LOW"], a["packs"]["new"], a["packs"]["undecided"]) == (n, n, n)
        if not mine["closed"]:
            assert a["cost"]["usd"] == pytest.approx(mine["cost_usd"], abs=1e-3)
    assert sum(a["units"]["dealt"] for a in rep["arms"]) == 60 and {p["verdict"] for p in rep["pairs"]} == {"not_enough_data"}


def test_standardised_weights_validation() -> None:
    items = [(("g1",), True), (("g1",), False)]
    # Group absent from items raises ValueError instead of ZeroDivisionError
    with pytest.raises(ValueError, match="every key in weights must appear in items"):
        finder_report.standardised(items, {("g1",): 1.0, ("g2",): 1.0}, 0.95)

    # Weights summing to zero or empty raises ValueError instead of ZeroDivisionError
    with pytest.raises(ValueError, match="weights must sum to greater than zero"):
        finder_report.standardised(items, {("g1",): 0.0}, 0.95)
    with pytest.raises(ValueError, match="weights must sum to greater than zero"):
        finder_report.standardised(items, {}, 0.95)


def test_standardised_bounds_are_the_sum_of_stratum_endpoints() -> None:
    """Several groups: bounds are the weighted sums of each group's exact endpoints.

    Squaring the deviations and taking a root makes a narrower interval whenever more than one group has a
    positive half-width. That is not a confidence interval at *conf*: the endpoints are not symmetric about
    the share, and the groups' errors are not deviations that cancel. One group stays the exact interval.
    """
    import math

    from auditor import binomial

    conf = finder_report.CONF
    items = [(("a",), True)] * 8 + [(("a",), False)] * 2 + [(("b",), True)] + [(("b",), False)] * 8
    weights = {("a",): 3.0, ("b",): 1.0}
    got = finder_report.standardised(items, weights, conf)

    ends = {"a": (8 / 10, binomial.interval(8, 10, conf)), "b": (1 / 9, binomial.interval(1, 9, conf))}
    total = sum(weights.values())
    p = lo = hi = 0.0
    dev_lo = dev_hi = 0.0
    for g, w in (("a", 3.0), ("b", 1.0)):
        share, (a, b) = ends[g]
        w /= total
        p += w * share
        lo += w * a
        hi += w * b
        dev_lo += (w * (share - a)) ** 2
        dev_hi += (w * (b - share)) ** 2
    assert got == pytest.approx((p, lo, hi))
    # the quadrature bound sits strictly inside the summed endpoints
    assert got[1] < p - math.sqrt(dev_lo)
    assert got[2] > p + math.sqrt(dev_hi)

    exact = binomial.interval(8, 10, conf)
    assert finder_report.standardised(items[:10], {("a",): 5.0}, conf) == pytest.approx((0.8, *exact))


def _bare_unit(key: str, *, again: tuple[str, ...] = (), risky: bool = False) -> finder_report.Unit:
    return finder_report.Unit(key=key, unit=f"u{key}", repo="repo0", model=OPUS, first=OPUS, reason="", opted_in=True,
                              dealt_at=NIGHT, risky=risky, keys={key}, again=set(again))


def test_costs_are_read_from_units_that_can_be_walked_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A later review's charge is ``reviewed_again`` whether the units come as a list or as a generator."""
    from auditor import spend_ledger

    charges = [("audit_batch:b1:k0", 1.0), ("audit_batch:b2:k0-later", 0.25), ("audit_batch:b3:else", 0.5)]
    monkeypatch.setattr(spend_ledger, "get_ledger", lambda: SimpleNamespace(lane_costs=lambda *_a: charges))
    unit = _bare_unit("k0", again=("k0-later",))
    spend = finder_report.read_costs((u for u in [unit]), NIGHT, NIGHT + DAY)
    assert (spend["own"], spend["reviewed_again"], spend["not_matched"]) == (1.0, 0.25, 0.5)
    assert unit.usd == 1.0


def test_balance_of_nothing_is_no_difference() -> None:
    units = [_bare_unit(f"k{i}", risky=i % 2 == 0) for i in range(8)]
    factors = {"risk": lambda u: bool(u.risky)}
    neutral = {"risk": {"difference": 0.0, "group": "", "off": False}}
    assert finder_report.balance([], units, factors) == neutral
    assert finder_report.balance(units, [], factors) == neutral
    assert finder_report.balance([], [], factors) == neutral
    assert finder_report.balance(units[:4], units, factors)["risk"]["off"] is False


def test_the_to_day_is_the_inclusive_end_day(nights: Nights) -> None:
    nights.deal(OPUS, 10)
    assert nights.report(end=date(2027, 1, 2))["to"].startswith("2027-01-02T")


def test_parsed_findings_are_attributed_to_the_unit_that_replied(nights: Nights, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cached reply is parsed against the unit that produced it, not a shared placeholder."""
    keys = nights.deal(OPUS, 2)
    reply = json.dumps([{"title": "t", "severity": "HIGH", "line": 2}])
    with sqlite3.connect(nights.path) as db:
        db.executemany("UPDATE reviews SET response = ? WHERE key = ?", [(reply, key) for key in keys])

    seen: list[finder_report.Unit] = []
    original_arm = finder_report.arm

    def capture_arm(model: str, share_pct: float, units: list[finder_report.Unit], packs: list[Any],
                    taken_packs: list[Any], usd: float | None, now: float, checked: dict[str, Any]) -> dict[str, Any]:
        seen.extend(units)
        return original_arm(model, share_pct, units, packs, taken_packs, usd, now, checked)

    monkeypatch.setattr(finder_report, "arm", capture_arm)
    nights.report()
    findings = []
    for key in keys:
        unit = next(u for u in seen if u.key == key)
        finding = unit.findings[0]
        assert finding.repo == unit.repo
        assert finding.id == f"llm:{unit.unit}:0"
        findings.append(finding)
    assert findings[0].id != findings[1].id
    assert {f.repo for f in findings} == {"repo0", "repo1"}


def test_report_retains_finding_details_for_consumers(nights: Nights, monkeypatch: pytest.MonkeyPatch) -> None:
    """The report's unit records retain parsed findings, not just their severity labels."""
    [key] = nights.deal(OPUS, 1)
    with sqlite3.connect(nights.path) as db:
        db.execute("UPDATE reviews SET response = ? WHERE key = ?", (json.dumps([{
            "title": "unsafe interpolation", "description": "user input reaches a query", "line": 17,
            "severity": "HIGH", "recommendation": "use a parameterized query",
        }]), key))

    seen: list[finder_report.Unit] = []
    original_arm = finder_report.arm

    def capture_arm(model: str, share_pct: float, units: list[finder_report.Unit], packs: list[Any],
                    taken_packs: list[Any], usd: float | None, now: float, checked: dict[str, Any]) -> dict[str, Any]:
        seen.extend(units)
        return original_arm(model, share_pct, units, packs, taken_packs, usd, now, checked)

    monkeypatch.setattr(finder_report, "arm", capture_arm)
    nights.report()
    unit = next(u for u in seen if u.key == key)
    assert unit.findings[0].title == "unsafe interpolation"
    assert unit.findings[0].description == "user input reaches a query"
    assert unit.findings[0].recommendation == "use a parameterized query"
