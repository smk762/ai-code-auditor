"""The decisions packs wait on: the queue, one pack, and a saved or withdrawn answer (``auditor/routes/decisions.py``)."""
from __future__ import annotations

from auditor.api_models import Shape
from auditor.pack_decisions import Answer


class DecisionRow(Shape):
    id: str
    repo: str
    title: str
    severity: str
    since: str  # when the first refusal that still stands was given
    days: int
    reported: list[str]  # the feedback categories agents refused it with


class RepoWaiting(Shape):
    repo: str
    waiting: int


class HeldPack(Shape):
    id: str
    repo: str
    title: str
    severity: str
    comparison: str  # whose fixed sample holds it


class Given(Shape):
    answer: Answer
    note: str
    by: str
    at: str
    can_undo: bool


class GivenAnswer(Given):
    id: str
    repo: str
    title: str
    severity: str


class DecisionQueue(Shape):
    repo: str
    total: int
    rows: list[DecisionRow]
    by_severity: dict[str, int]
    long_wait_days: int
    long_wait: int  # how many have waited longer than that
    repos: list[RepoWaiting]
    held: list[HeldPack]  # refused too, and taking no answer until the comparison has its result
    answered: list[GivenAnswer]  # lately, newest first


class Report(Shape):
    at: str
    who: str  # the agent ("" for a person)
    by: str  # the person ("" for an agent)
    category: str
    message: str  # as written, to copy from
    message_html: str


class RelatedPack(Shape):
    id: str
    repo: str
    title: str
    severity: str
    same_file: bool
    refused: bool


class DecisionItem(Shape):
    id: str
    repo: str
    title: str
    severity: str
    path: str
    line: int
    status: str
    person_only: str  # why an unattended agent may not change it, or ""
    waiting: bool
    why_not: str  # why it takes no answer now ("" while it waits)
    kept_off: str  # what would still keep agents off it after "fix it", or ""
    since: str
    days: int
    version: str  # sent back with the answer: an older one is refused
    answered: Given | None
    reports: list[Report]
    related: list[RelatedPack]
    brief_html: str


class SavedDecision(Shape):
    id: str
    answer: Answer
    note: str
    by: str
    at: str
    status: str
    kept_off: str


class WithdrawnDecision(Shape):
    id: str
    status: str
