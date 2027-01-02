"""The ways to go that a refused pack's own text offers, each as an answer the decision page sends with one click.

Two sources: the finding's recommendation ("do X, or do Y", "If A, do X. If B, do Y", "Do X. Alternatively, do Y") and
the options an agent laid out when it asked ("(A, recommended) ... (B) ...", or a numbered list in a question).

Prose is split only where it clearly offers alternatives. A missed split costs little: the recommendation is then one
option, whole. A wrong one would put half a sentence on a button, so a clause counts as an alternative only when it
opens with a known imperative, and nothing in backticks, quotes or brackets splits.

Every text here comes from the scanned repo or an agent: data, shown as plain text. The note it becomes reaches an
agent only inside an untrusted-data block (``pack_feedback.brief_section``).
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

MAX_OPTIONS = 6
MAX_TEXT = 600  # of one option, on its button and in the note
MAX_WHOLE = 1500  # of a recommendation taken whole (a note holds 2000)

_VERBS = (
    "accept|add|adjust|allow|apply|assert|bound|call|catch|change|check|clamp|coerce|compare|compute|confirm|convert|"
    "correct|create|declare|define|delete|derive|disable|document|drop|emit|enable|enforce|ensure|evict|explicitly|"
    "extract|fall|fix|generate|handle|have|ignore|implement|include|inline|keep|limit|lower|make|mark|merge|move|"
    "narrow|normali[sz]e|omit|paginate|pass|pin|place|put|raise|read|redact|refuse|reject|remove|rename|render|replace|"
    "require|reset|restrict|return|rewrite|schedule|select|set|skip|split|state|store|strip|switch|treat|update|use|"
    "validate|verify|wrap|write")
_OR = re.compile(rf"(?:[,;]\s+|(?<=\))\s+)(?:or|alternatively,?)\s+(?:else\s+|alternatively,?\s+)?(?=(?:{_VERBS})\b)", re.I)
_EITHER = re.compile(rf"\s+or\s+(?=(?:{_VERBS})\b)", re.I)
_LISTED = re.compile(r",\s+[\w-]+$")  # "truncate, remove, or replace": the last item of a list, not an alternative
_MASKED = re.compile(r"`[^`]*`|\"[^\"]*\"|\([^()]*\)")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z`])|\n+")
_ABBREVIATION = re.compile(r"(?:\be\.g|\bi\.e|\betc|\bvs)\.$", re.I)
_ALTERNATIVELY = re.compile(r"(?:alternatively|or),?\s+", re.I)
_LETTERED = re.compile(r"\(([A-F])((?:,\s*|\s+)recommended)?\)\s+")
_NUMBERED = re.compile(r"(?:^|(?<=\s))([1-6])[.)]\s+")
_ASIDE = re.compile(r"\s+(?:Gains?|Costs?|Breaks|Pros?|Cons?):")
_CLOSES = re.compile(r"(?:close (?:this|the) pack|close it|close as|leave (?:it|this)\b|do nothing|won'?t ?fix)", re.I)


def _masked(text: str) -> str:
    """*text* with code, quotes and brackets blanked, so an "or" or a full stop in them splits nothing. Same length."""
    return _MASKED.sub(lambda m: m[0][0] + "_" * (len(m[0]) - 2) + m[0][-1], text)


def _cut(text: str, seams: Iterable[re.Match[str]]) -> list[str]:
    parts, at = [], 0
    for m in seams:
        parts.append(text[at:m.start()])
        at = m.end()
    return [p.strip() for p in [*parts, text[at:]] if p.strip()]


def _sentences(text: str) -> list[str]:
    masked = _masked(text)
    return _cut(text, (m for m in _SENTENCE.finditer(masked) if not _ABBREVIATION.search(masked[:m.start()])))


def _tidy(text: str, limit: int = MAX_TEXT) -> str:
    text = " ".join(text.split()).strip(" ,;")
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text[:1].upper() + text[1:]


def _clauses(sentence: str) -> list[str]:
    """The alternatives one sentence offers; fewer than two when it offers none."""
    either = re.match(r"either\s+", sentence, re.I)
    body = sentence[either.end():] if either else sentence
    masked = _masked(body)
    seams = [m for m in _OR.finditer(masked) if not _LISTED.search(masked[:m.start()])] or (list(_EITHER.finditer(masked)) if either else [])
    return _cut(body, seams)


def alternatives(recommendation: str) -> list[list[str]]:
    """Each choice a recommendation leaves open, as its alternatives. Empty when it asks for one thing."""
    said = _sentences(recommendation)
    found: list[list[str]] = []
    ifs = [s for s in said if re.match(r"if\b", s, re.I)]
    if len(ifs) > 1:  # "If it is meant, do X. If not, do Y."
        found.append(ifs)
    for n, s in enumerate(said):
        if s in ifs and len(ifs) > 1:
            continue
        opens = _ALTERNATIVELY.match(s)
        if opens and n:
            before = found[-1] if found and said[n - 1] in found[-1] else None
            if before is None:
                before = [said[n - 1]]
                found.append(before)
            before.append(s[opens.end():])
        elif len(parts := _clauses(s)) > 1:
            found.append(parts)
    return found


def from_recommendation(recommendation: str) -> list[dict[str, Any]]:
    """The recommendation as one option, or one per alternative when it offers several."""
    text = recommendation.strip()
    if not text or text == "(none)":
        return []
    options = []
    for choice in alternatives(text):
        tidy = [_tidy(c) for c in choice]
        for n, c in enumerate(tidy):
            others = "; ".join(f"“{_tidy(o, 200)}”" for k, o in enumerate(tidy) if k != n)
            options.append(_option("recommendation", c, f"Follow the recommendation, and where it offers a choice take "
                                                        f"this one: “{c}” Not: {others}"))
    return options or [_option("recommendation", _tidy(text, MAX_WHOLE), f"Apply the recommendation: {_tidy(text, MAX_WHOLE)}")]


def _option(source: str, text: str, note: str, *, answer: str = "fix", preferred: bool = False) -> dict[str, Any]:
    return {"source": source, "text": text, "answer": answer, "note": note[:2000], "preferred": preferred}


def from_report(message: str) -> list[dict[str, Any]]:
    """The options an agent laid out in its question: lettered anywhere, numbered only when it asks which."""
    marks = list(_LETTERED.finditer(message))
    if not marks and re.search(r"\bwhich\b[^?]*\?|\boptions?:", message, re.I):
        marks = list(_NUMBERED.finditer(message))
    names = [m[1] for m in marks]
    if len(marks) < 2 or names != [chr(ord(names[0]) + k) for k in range(len(names))] or names[0] not in "A1":
        return []  # one mark, or letters and numbers that are not one list
    options = []
    for m, after in zip(marks, [*marks[1:], None], strict=True):
        body = message[m.end():after.start() if after else len(message)]
        body = re.split(r"\n\s*\n", body.strip(), maxsplit=1)[0]  # the last one ends where its paragraph does
        if after is None:
            body = re.sub(r"(?<=[.!])\s+[^.!?]*\?$", "", body)  # "Which one?" after the last option is not part of it
        aside = _ASIDE.search(body)
        text = _tidy(re.sub(r"\*\*|__", "", body[:aside.start()] if aside else body))
        if not text:
            return []
        options.append(_option("agent", text, f"Option {m[1]}: {text}", answer="leave" if _CLOSES.match(text) else "fix",
                               preferred=bool(m.re is _LETTERED and m[2])))
    return options


def offered(recommendation: str, reports: Iterable[str]) -> list[dict[str, Any]]:
    """What the page puts on buttons: the options of the newest of *reports* (the questions agents asked, oldest first)
    that laid any out, then the recommendation's."""
    asked = next((o for r in reversed(list(reports)) if (o := from_report(r))), [])
    return [*asked[:MAX_OPTIONS], *from_recommendation(recommendation)[:MAX_OPTIONS]]
