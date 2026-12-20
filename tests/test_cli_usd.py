"""Spend flags must reject NaN and infinity before they reach a cap check."""
from __future__ import annotations

import argparse

import pytest

import cli

# Otherwise-valid argv up to the monetary value. On an unfixed parser these parse;
# nan/inf must not, because `spent + cost > nan` is always false.
_FLAGS = [
    ["budget", "--record"],
    ["credit", "set", "anthropic"],
    ["harness-change", "spend", "hc-1", "--note", "paid outside the ledger", "--usd"],
    ["harness-change", "add", "--component", "other", "--change", "prompt v2",
     "--why", "a reason of twenty characters", "--metric", "manual:x", "--spend-usd"],
    ["compare", "run", "sample", "--budget-usd"],
    ["pack-loop", "--dry-run", "--budget-usd"],
    ["pack-loop", "--dry-run", "--per-pack-usd"],
    ["standing-agent", "record", "job", "--cost-usd"],
]
# `-inf` as its own token is an option to argparse, so it is not in this list; the packed form is tested below.
_BAD = ["nan", "NaN", "inf", "Infinity", "+inf", "-1", "-0.01", "1e999"]


@pytest.mark.parametrize("prefix", _FLAGS)
@pytest.mark.parametrize("bad", _BAD)
def test_monetary_flags_refuse_non_finite_and_negative(prefix: list[str], bad: str, capsys) -> None:
    with pytest.raises(SystemExit) as caught:
        cli._build_parser().parse_args([*prefix, bad])
    assert caught.value.code == 2
    assert "finite" in capsys.readouterr().err


def test_monetary_flags_keep_a_finite_amount() -> None:
    args = cli._build_parser().parse_args(
        ["pack-loop", "--dry-run", "--budget-usd", "12.5", "--per-pack-usd", "0"])
    assert args.budget_usd == 12.5 and args.per_pack_usd == 0.0
    assert cli._build_parser().parse_args(["credit", "set", "xai", "0"]).usd == 0.0
    assert cli._build_parser().parse_args(["budget", "--record", "1e-4"]).record == 0.0001


def test_a_packed_negative_infinity_is_refused() -> None:
    # `-inf` as its own token is an option to argparse; `=` and `--` still deliver it to the type.
    with pytest.raises(SystemExit):
        cli._build_parser().parse_args(["pack-loop", "--dry-run", "--budget-usd=-inf"])
    with pytest.raises(SystemExit):
        cli._build_parser().parse_args(["credit", "set", "openai", "--", "-inf"])


def test_the_spend_flag_type_rejects_nan_itself() -> None:
    parser = cli._build_parser()
    sub = next(a for a in parser._actions if a.dest == "command")
    action = next(a for a in sub.choices["pack-loop"]._actions if a.dest == "budget_usd")
    assert action.type is not float
    assert action.type("5") == 5.0
    with pytest.raises(argparse.ArgumentTypeError):
        action.type("nan")
