"""Finite, non-negative USD for the CLI spend flags.

``cli._build_parser`` types those flags with ``float``, which accepts ``nan`` and
``inf``. A NaN cap makes ``spent + cost > budget`` false, so a run can spend
without a limit. This replaces that type when the parser is built.
"""
from __future__ import annotations

import argparse
import math
import sys
from types import FrameType

# dest of every monetary flag in cli._build_parser. A negative is not a cap, a
# balance, or a cost; zero is (a spent-nothing reading, or no room left tonight).
_MONEY_DESTS = frozenset({
    "record",  # budget --record
    "usd",  # credit set balance, and harness-change spend --usd
    "spend_usd",  # harness-change add --spend-usd
    "budget_usd",  # pack-loop and compare run --budget-usd
    "per_pack_usd",  # pack-loop --per-pack-usd
    "cost_usd",  # standing-agent --cost-usd
})

_installed = False
_original = argparse.ArgumentParser.add_argument


def usd(value: str) -> float:
    """Reject NaN, infinity and negatives before they reach a spend cap."""
    n = float(value)
    if not math.isfinite(n) or n < 0:
        raise argparse.ArgumentTypeError("must be a finite amount of at least $0")
    return n


def install() -> None:
    """Use :func:`usd` for the monetary flags ``cli._build_parser`` declares as ``float``."""
    global _installed
    if _installed:
        return
    # setattr: mypy rejects assigning over a method (method-assign).
    setattr(argparse.ArgumentParser, "add_argument", _add_argument)
    _installed = True


def _add_argument(self, *args, **kwargs):
    if kwargs.get("type") is float and _is_money(args, kwargs) and _called_from_cli_parser():
        kwargs = {**kwargs, "type": usd}
    return _original(self, *args, **kwargs)


def _is_money(args: tuple, kwargs: dict) -> bool:
    dest = kwargs.get("dest")
    if dest in _MONEY_DESTS:
        return True
    for name in args:
        if isinstance(name, str) and name.lstrip("-").replace("-", "_") in _MONEY_DESTS:
            return True
    return False


def _called_from_cli_parser() -> bool:
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        name = frame.f_globals.get("__name__", "")
        path = str(frame.f_globals.get("__file__", ""))
        if frame.f_code.co_name == "_build_parser" and (
                name in {"cli", "__main__"} or path.endswith("cli.py")):
            return True
        frame = frame.f_back
    return False
