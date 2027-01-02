"""Is this the same issue, reworded? Title matching for LLM findings within one file.

LLM findings are reworded from run to run, so an exact title match misses most repeats. Two
findings in the same file count as the same issue when their titles share enough words:
Jaccard ≥ 0.3 over significant words, or ≥ 0.2 when they are within 10 lines. Measured on
real nightly runs: this pairs ~30% of exact-title churn, and spot checks of the pairs were
all the same issue. It is tuned for *different runs*; within one run, two near-identical
titles in a file are often two distinct bugs, so callers don't pair findings of one run.

Used by the findings page (run-to-run delta) and by agent pack emission (dedupe).

A static scanner's title is its rule id (``hardcoded_sql_expressions``, ``python.lang.security.audit.x.x``),
the same for every hit of the rule and sharing most of its words with its neighbours in the ruleset. Word
overlap says nothing there, so whether such a finding *came back* is judged by :func:`came_back_score`.
"""
from __future__ import annotations

import re

REWORD_JACCARD = 0.3
REWORD_JACCARD_NEAR = 0.2
REWORD_NEAR_LINES = 10
_STOPWORDS = frozenset(
    "the and for with when that from into not are its but can any has was via all only which this "
    "than then their they use uses using without instead".split()
)


def title_tokens(title: str) -> frozenset[str]:
    return frozenset(re.findall(r"[a-z0-9_]{3,}", (title or "").lower())) - _STOPWORDS


def reworded_score(title_a: str, title_b: str, line_a: int | None = None, line_b: int | None = None) -> float:
    """Title similarity if the two titles look like one issue reworded, else 0.

    The near-lines allowance only applies when both lines are known (> 0)."""
    ta, tb = title_tokens(title_a), title_tokens(title_b)
    j = len(ta & tb) / max(1, len(ta | tb))
    if j >= REWORD_JACCARD:
        return j
    near = bool(line_a and line_b) and abs(int(line_a) - int(line_b)) <= REWORD_NEAR_LINES
    return j if near and j >= REWORD_JACCARD_NEAR else 0.0


def is_rule_id(title: str) -> bool:
    """A scanner's rule id used as a title: one token, no whitespace. A model's title is a sentence."""
    t = (title or "").strip()
    return bool(t) and not any(ch.isspace() for ch in t)


def came_back_score(title_a: str, title_b: str, line_a: int | None = None, line_b: int | None = None) -> float:
    """Whether *b* is *a*'s issue reported again, for recurrence: 1.0 for the same title, else
    :func:`reworded_score`.

    When either title is a rule id (:func:`is_rule_id`), only the same rule within ``REWORD_NEAR_LINES`` counts:
    another hit of the rule elsewhere in the file is another instance, and a different rule is a different
    issue however many words of its dotted name it shares. Both lines must be known."""
    if is_rule_id(title_a) or is_rule_id(title_b):
        near = bool(line_a and line_b) and abs(int(line_a) - int(line_b)) <= REWORD_NEAR_LINES
        return 1.0 if near and (title_a or "").strip() == (title_b or "").strip() else 0.0
    return 1.0 if title_a == title_b else reworded_score(title_a, title_b, line_a, line_b)


_SNIPPET_LINE_RE = re.compile(r"^\s*(\d+)\| ?(.*)$")
CORE_RADIUS = 2


def squeeze(line: str) -> str:
    return " ".join(line.split())


def numbered_lines(snippet: str) -> list[tuple[int, str]]:
    """The non-blank lines of a numbered snippet with their numbers, whitespace-normalised."""
    found = (_SNIPPET_LINE_RE.match(raw) for raw in snippet.splitlines())
    return [(int(m.group(1)), t) for m in found if m and (t := squeeze(m.group(2)))]


def telling(lines: list[str]) -> bool:
    """Whether *lines* hold more than trivial ones (``}``, ``)``…)."""
    return any(len(t) >= 4 and re.search(r"\w", t) for t in lines)


def cited_core(snippet: str, line: int) -> list[str]:
    """The non-blank lines within ±CORE_RADIUS of *line* in a numbered snippet, whitespace-normalised.
    Empty when the snippet has no numbered lines there or they are all trivial."""
    core = [t for n, t in numbered_lines(snippet) if abs(n - line) <= CORE_RADIUS]
    return core if telling(core) else []
