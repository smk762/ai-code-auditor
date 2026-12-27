"""The harness change fixtures must hold the aggregates the route answers, gulf rows included.

``GET /audit/trust/harness-changes.json`` (``auditor/routes/trust.py`` → ``auditor/ui_trust.py:change_page``)
answers a filtered or paged page with the ``counts``, ``by_gulf`` and ``spend`` of every change the log holds, and
``total`` with how many the filter leaves. ``auditor/harness_changes.py:report`` files every change under its gulf
— ``unset`` when it names none — so ``by_gulf`` is never empty and its rows sum to ``counts``. A fixture that
publishes ``{}`` there contradicts the changes it lists and the shape the route gives.
"""
from __future__ import annotations

import json
from typing import Any

from scripts import ui_contract as script

FIXTURES = script.ROOT / "web" / "fixtures"
ROUTE = "/audit/trust/harness-changes.json"


def _pages() -> dict[str, str]:
    """``<area>/<file>`` → the request it answers, for each fixture of the harness change log."""
    return {f"{index.parent.name}/{name}": path
            for index in sorted(FIXTURES.glob("*/index.json"))
            for name, path in json.loads(index.read_text(encoding="utf-8")).items()
            if path.split("?", 1)[0] == ROUTE}


def _body(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _query(path: str) -> dict[str, str]:
    if "?" not in path:
        return {}
    return dict(part.split("=", 1) for part in path.split("?", 1)[1].split("&") if "=" in part)


def test_the_log_has_a_fixture() -> None:
    assert _pages(), f"no fixture answers {ROUTE}"


def test_every_page_files_its_changes_under_a_gulf_that_sums_to_the_counts() -> None:
    for name in _pages():
        body = _body(name)
        counts, by_gulf = body["counts"], body["by_gulf"]
        assert by_gulf, f"{name}: by_gulf is empty, but report() files every change under its gulf or 'unset'"
        totalled: dict[str, int] = {}
        for gulf, row in by_gulf.items():
            assert set(row) == set(counts), f"{name}: gulf {gulf!r} counts {sorted(row)} are not those of counts"
            for state, n in row.items():
                totalled[state] = totalled.get(state, 0) + n
        assert totalled == counts, f"{name}: the gulf rows sum to {totalled}, not the counts {counts}"
        for c in body["changes"]:
            assert (c["gulf"] or "unset") in by_gulf, (
                f"{name}: change {c['id']} is filed under {(c['gulf'] or 'unset')!r}, which by_gulf leaves out"
            )


def test_the_counts_and_the_spend_cover_the_same_changes() -> None:
    for name in _pages():
        body = _body(name)
        counted, spend = sum(body["counts"].values()), body["spend"]
        priced = spend["changes_priced"] + spend["changes_unknown"]
        assert counted == priced, f"{name}: counts sum to {counted}, but the spend prices {priced} changes"


def test_the_aggregates_cover_the_log_and_the_listed_page_is_a_slice_of_it() -> None:
    """The route derives ``counts``, ``by_gulf`` and ``spend`` from every change the log holds, and ``changes`` is
    one page (``limit``/``offset``) of it, so a page that lists fewer than ``total`` cannot be summed to the
    aggregates. Where the page lists every change, the aggregates must be its sums; otherwise they must cover it."""
    name = "trust/harness-changes.json"
    body = _body(name)
    listed = body["changes"]
    states: dict[str, int] = {}
    for c in listed:
        states[c["state"]] = states.get(c["state"], 0) + 1
    priced = [c["spend"]["usd"] for c in listed if c["spend"]["usd"] is not None]
    spend = body["spend"]
    assert body["total"] >= len(listed), f"{name}: total {body['total']} is less than the {len(listed)} changes listed"
    for state, n in states.items():
        assert body["counts"].get(state, 0) >= n, f"{name}: counts say {body['counts'].get(state, 0)} {state}, the page lists {n}"
    assert spend["changes_priced"] >= len(priced), f"{name}: changes_priced {spend['changes_priced']} < {len(priced)} listed"
    assert spend["usd"] >= round(sum(priced), 4) - 1e-9, f"{name}: spend.usd {spend['usd']} is less than the listed {round(sum(priced), 4)}"
    if body["total"] == len(listed):
        for state, n in body["counts"].items():
            assert n == states.get(state, 0), f"{name}: counts say {n} {state}, the changes list {states.get(state, 0)}"
        assert spend["changes_priced"] == len(priced), f"{name}: changes_priced {spend['changes_priced']} != {len(priced)}"
        assert spend["changes_unknown"] == len(listed) - len(priced), f"{name}: changes_unknown is wrong"
        assert round(spend["usd"], 4) == round(sum(priced), 4), f"{name}: spend.usd {spend['usd']} is not {round(sum(priced), 4)}"


def test_total_is_how_many_the_filter_leaves() -> None:
    for name, path in _pages().items():
        body = _body(name)
        if _query(path).get("state"):
            assert body["total"] == len(body["changes"]), (
                f"{name}: total {body['total']} is not the {len(body['changes'])} changes the filter leaves"
            )
        else:
            assert body["total"] == sum(body["counts"].values()), (
                f"{name}: total {body['total']} is not the {sum(body['counts'].values())} changes the log holds"
            )


def test_no_observation_predates_the_change_it_measures() -> None:
    """A nightly observation dated before its change measures no effect: the since-change window it counts over is
    empty, so its verdict and observed_effect are not evidence for the state machine."""
    for name in _pages():
        body = _body(name)
        for c in body["changes"]:
            latest = c.get("latest")
            if not latest:
                continue
            assert latest["at"] >= c["at"], (
                f"{name}: {c['id']} is observed at {latest['at']}, before its change at {c['at']}"
            )


def test_a_page_filtered_by_state_lists_only_that_state() -> None:
    for name, path in _pages().items():
        state = _query(path).get("state")
        if not state:
            continue
        body = _body(name)
        assert body["changes"], f"{name}: a page of the log with no change"
        assert all(c["state"] == state for c in body["changes"]), f"{name}: lists a change that is not {state}"
        assert body["counts"].get(state, 0) >= len(body["changes"]), (
            f"{name}: counts say {body['counts'].get(state)} are {state}, fewer than the changes listed"
        )
