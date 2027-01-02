"""TTS-safe LATEST.md writer for Holly / mithrandir companion."""

from __future__ import annotations

import re
from typing import Sequence

from conductor.publish import count_words, md_passes_tts_rules, spoken_paths
from conductor.scanner_failures import describe
from conductor.schemas import DecisionNeeded, DraftPr, MithrandirStatus


def _pr_spoken(pr: DraftPr) -> str:
    """Speak as repo#N when possible."""
    m = re.search(r"/pull/(\d+)|/merge_requests/(\d+)|#(\d+)$", pr.url or "")
    num = None
    if m:
        num = next(g for g in m.groups() if g)
    if num:
        # No repo name: "None#123" / "#123" reads as nonsense aloud.
        return f"{pr.repo}#{num}" if pr.repo else f"pull request #{num}"
    return pr.repo or "a pull request"


def _outcome_phrase(reason: str) -> str:
    if reason == "completed":
        return "The rest session completed normally."
    if reason == "time_budget":
        return "The rest session wrapped up for the time budget."
    if reason == "escalation":
        return "The rest session paused for a human decision."
    return "The rest session finished."


MAX_WORDS = 150  # what md_passes_tts_rules allows
_MORE = "More is on the night page."
# Between two sentences or numbered steps of a worker's note. Not after a step's number ("1. Run") or an
# abbreviation ("e.g. a key").
_NOTE_SENTENCE = re.compile(r"(?<=[^\s\d]\.)\s+(?=[A-Z(]|\d+\.\s)")


def _cut(text: str, room: int) -> str:
    """*text* down to at most *room* counted words."""
    words = text.split()
    while words and count_words(" ".join(words)) > room:
        words.pop()
    return " ".join(words)


def _spoken_decisions(summaries: Sequence[str], room: int) -> str:
    """The decisions a person must take, in at most *room* words: whole sentences from the start of each, the room
    shared between them. A worker's note can run to 180 words. A first sentence too long for its share is cut."""
    lead = "Decisions needed:"
    full = f"{lead} " + "; ".join(s.rstrip(".") for s in summaries) + "."
    if count_words(full) <= room:
        return full
    left = room - count_words(f"{lead} {_MORE}")
    bits: list[str] = []
    for i, summary in enumerate(summaries):
        share = left // (len(summaries) - i)
        kept = ""
        for sentence in _NOTE_SENTENCE.split(summary.strip()):
            if count_words(f"{kept} {sentence}") > share:
                break
            kept = f"{kept} {sentence}".strip()
        kept = (kept or _cut(summary, share)).rstrip(".,;: ")
        left -= count_words(kept)
        if kept:
            bits.append(kept)
    return f"{lead} " + "; ".join(bits) + f". {_MORE}" if bits else ""


def _fit_pr_brief(brief: str, *, used: int, limit: int = MAX_WORDS) -> list[str]:
    """Blocked-PR sentences that still fit under the spoken word limit, whole sentences only."""
    out: list[str] = []
    for sentence in re.split(r"(?<=\.)\s+", (brief or "").strip()):
        n = count_words(sentence)
        if not sentence or used + n > limit:
            break
        out.append(sentence)
        used += n
    return out


def render_speakable_markdown(status: MithrandirStatus) -> str:
    """Prose of at most :data:`MAX_WORDS` words for TTS. Its last sentence, when the next window starts, is always
    whole. May set speakable false upstream if invalid."""
    confirmed = status.findings.confirmed
    pr_count = len(status.draft_prs)
    tail = [f"Next rest window starts {status.next_rest_window}."] if status.next_rest_window else []

    def room() -> int:
        return MAX_WORDS - count_words(" ".join(parts + tail))

    parts: list[str] = [_outcome_phrase(status.ended_reason)]
    parts.append(
        f"There were {confirmed} confirmed finding{'s' if confirmed != 1 else ''} "
        f"and {pr_count} draft pull request{'s' if pr_count != 1 else ''}."
    )

    if status.scanner_errors:
        # Counted, not read out: the error text can hold paths and repo-derived strings.
        n = len(status.scanner_errors)
        parts.append(f"The static scan is incomplete: {n} scanner run{'s' if n != 1 else ''} failed, "
                     "so no scanner hits is not a clean result.")
        if status.scanner_repeated:
            # Scanner names and fixed hints only: never the error text.
            said = describe(status.scanner_repeated, status.scanner_errors)
            parts.append(said[0].upper() + said[1:] + ".")

    if status.draft_prs:
        named = []
        for pr in status.draft_prs[:2]:
            named.append(f"{_pr_spoken(pr)} marked {pr.action.replace('_', ' ')}")
        parts.append("Drafts include " + "; ".join(named) + ".")

    decisions: Sequence[DecisionNeeded] = status.decisions_needed[:2]
    if decisions:
        # A path would make the whole briefing unspeakable; the night page has it in full.
        said = _spoken_decisions([spoken_paths(d.summary) for d in decisions], room())
        if said:
            parts.append(said)
        else:  # no room for any of them: the tail, which the body gives way to, still says they are waiting
            tail.insert(0, f"Decisions are waiting. {_MORE}")
    elif status.findings.top:
        top = status.findings.top[0]
        parts.append(
            f"Top item: {top.severity.lower()} in {top.repo} — {top.title.rstrip('.')}."
        )
    else:
        parts.append("No blocking decisions tonight.")

    parts.extend(_fit_pr_brief(status.pr_brief, used=MAX_WORDS - room()))
    body = " ".join(p for p in parts if p)
    if room() < 0:  # a long finding title or scanner note: the body gives way, never the last sentence
        body = _cut(body, MAX_WORDS - count_words(" ".join(tail))).rstrip(".,;: ") + "."
    return " ".join([body, *tail])


def build_briefing(status: MithrandirStatus) -> tuple[str, bool]:
    """Return (body_md, speakable). body_md is also written to LATEST.md."""
    md = render_speakable_markdown(status)
    ok, _ = md_passes_tts_rules(md)
    if count_words(md) == 0:
        return "The rest session finished with no speakable summary.", False
    return md, ok
