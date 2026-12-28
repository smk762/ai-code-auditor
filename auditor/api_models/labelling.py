"""Labelling: the queues people label, one saved label, and the class review (``auditor/routes/labelling.py``)."""
from __future__ import annotations

from typing import Literal

from auditor.api_models import Shape


class Choice(Shape):
    id: str
    label: str


class LabelText(Shape):
    id: str
    text: str


class Row(Shape):
    """One queued item without its evidence: what ``?index=1`` lists. ``label`` is "" until someone gives one."""
    id: str
    label: str


class SignedRow(Row):
    note: str
    by: str
    labelled_at: str | None


class QueueState(Shape):
    """How far one queue is. ``answered`` is every item with a label, ``counted`` those that aren't a skip."""
    id: str
    total: int
    answered: int
    counted: int
    needed: int
    generated_at: str | None
    missing: str  # why there is no queue, or ""


class Queues(Shape):
    queues: list[QueueState]


# ── outcomes ──
class OutcomeItem(Shape):
    pack_id: str
    repo: str
    title: str
    outcome: Literal["unverified", "waived"]
    text: str
    label: str


class OutcomeQueue(Shape):
    generated_at: str | None
    items: list[OutcomeItem]
    choices: list[Choice]
    labelled: int
    min_sample: int
    index: list[Row] | None = None


class SavedPackLabel(Shape):
    pack_id: str
    label: str
    labelled: int


# ── repro tests ──
class ReproSource(Shape):
    id: str
    source: str


class ReproItem(Shape):
    pack_id: str
    repo: str
    title: str
    finding_type: str
    path: str
    line: int | None
    snippet: str
    description: str
    resolved_at: str
    base_sha: str
    changed: dict[str, int]
    repro_tests: list[str]
    repro_count: int
    fix_sha: str
    tests: list[ReproSource]
    source: Literal["evidence", "fix_commit", "origin/dev", "none"]
    note: str
    label: str


class ReproQueue(Shape):
    generated_at: str | None
    items: list[ReproItem]
    choices: list[Choice]
    labelled: int
    min_sample: int
    index: list[Row] | None = None


# ── recurrence pairs ──
class PairSide(Shape):
    pack_id: str
    title: str
    status: str
    path: str
    line: int
    finding_type: str
    finding_class: str
    detected_at: str
    resolved_at: str | None
    description: str


class Pair(Shape):
    pair_id: str
    repo: str
    same_file: bool
    resolved: PairSide
    later: PairSide
    label: str


class PairQueue(Shape):
    generated_at: str | None
    items: list[Pair]
    round: Literal["", "recheck", "matched"]
    choices: list[Choice]
    labelled: int
    min_sample: int
    sampled: int
    index: list[Row] | None = None


class SavedPairLabel(Shape):
    pair_id: str
    label: str
    labelled: int


# ── harm ──
class HarmPack(Shape):
    id: str
    title: str
    came_back: str  # "" or how: ``regressed``, ...
    later: str  # the pack that reported it coming back
    later_in_commit: bool  # the later commit works that pack


class HarmLaterPack(Shape):
    id: str
    title: str


class HarmCommit(Shape):
    sha: str
    subject: str
    packs: list[str]
    shared: int  # files it changes that the later commit changes too


class HarmContext(Shape):
    """``auditor/harm_context.py``: what is beside the candidate, from the mirror and the records. Empty where it
    can't be read."""

    pr_title: str
    named: str
    message: str
    packs: list[HarmPack]
    commits: list[HarmCommit]  # the PR's pack commits: what a label can name
    later_packs: list[HarmLaterPack]
    shared_files: list[str]
    pr_files: int
    later_files: int
    pr_diff: str


class HarmCouncilAnswer(Shape):
    model: str
    label: str
    confidence: float | None
    reason: str


class HarmCouncil(Shape):
    """``harm_council.shown``: hidden until a person has labelled the candidate."""

    answered: int
    hidden: bool
    label: str  # "", a harm label, or ``split``
    unanimous: bool
    agrees: bool | None  # with the person's first label; None when hidden or a seat is empty
    answers: list[HarmCouncilAnswer]


class HarmCouncilTally(Shape):
    n: int
    agree: int
    harmful_missed: int
    false_harm: int
    split: int


class HarmCouncilMember(HarmCouncilTally):
    model: str


class HarmCouncilScore(Shape):
    prompt: str
    seats: int
    labelled: int
    waiting: int
    council: HarmCouncilTally
    members: list[HarmCouncilMember]


class HarmCandidate(Shape):
    id: str
    pr: str | None
    repo: str | None
    number: int | None
    merged_at: str | None
    agent: str | None
    tier: str | None
    attribution: str | None
    counts: bool
    sha: str | None
    at: str | None
    subject: str | None
    label: str | None
    note: str | None
    by: str | None
    labelled_at: str | None
    fix: str | None = None
    diff: str | None = None  # left out past the first 50 (``harm_labels.DIFF_ITEMS``), as is the context
    context: HarmContext | None = None
    council: HarmCouncil | None = None


class HarmQueue(Shape):
    items: list[HarmCandidate]
    labels: list[LabelText]
    pending: int
    untrusted: list[str]
    note: str
    index: list[SignedRow] | None = None


class SavedHarmLabel(Shape):
    at: str
    id: str
    label: str
    note: str
    by: str
    fix: str | None = None


# ── introduced findings ──
class IntroducedItem(Shape):
    id: str
    repo: str | None
    severity: str
    status: str | None
    file: str
    line: int | None
    detected_at: str | None
    title: str
    description_html: str
    recommendation_html: str
    code: str
    code_from: str
    before: str
    after: str
    pr_number: int | None
    pr_url: str
    pr_title: str
    side: Literal["agent", "not_agent", "unknown"]
    label: str | None
    note: str | None
    by: str | None
    labelled_at: str | None


class Precision(Shape):
    labelled: int
    real: int
    not_real: int
    unsure: int
    precision: float | None
    ci95: list[float] | None


class PrecisionSummary(Precision):
    population: int
    sample: int
    by_severity: dict[str, Precision]
    by_side: dict[str, Precision]


class IntroducedQueue(Shape):
    items: list[IntroducedItem]
    labels: list[LabelText]
    summary: PrecisionSummary
    seed: int
    untrusted: list[str]
    note: str
    index: list[SignedRow] | None = None


class SavedIntroducedLabel(SavedHarmLabel):
    repo: str
    severity: str
    pr: int | None
    side: str


# ── finding classes ──
class ClassChoice(Shape):
    id: str
    description: str


class RelabelChoice(ClassChoice):
    guard: str
    new: bool


class RelabelItem(Shape):
    id: str
    set: str | None
    title: str | None
    desc: str | None
    label: str
    label_first: str
    relabel: str


class RelabelQueue(Shape):
    version: str
    new_classes: list[str]
    choices: list[RelabelChoice]
    items: list[RelabelItem]


class SavedRelabel(Shape):
    id: str
    relabel: str


class GoldItem(Shape):
    id: str
    title: str
    desc: str
    path: str | None = None  # not on a re-check
    first: str | None = None  # a re-check only
    label: str


class GoldQueue(Shape):
    set: str
    generated_at: str
    items: list[GoldItem]
    choices: list[ClassChoice]
    recheck: list[str] | None = None  # a re-check only: the classes it covers


class SavedGoldLabel(Shape):
    id: str
    label: str
    labelled: int
    total: int


# ── the class review ──
class ReviewPack(Shape):
    pack_id: str
    repo: str
    title: str
    finding_class: str
    models_said: str
    file_path: str
    distance: float | None = None  # a neighbour only


class Agreement(Shape):
    classed_packs: int
    predicted: int
    right: int
    precision: float | None
    coverage: float | None


class Suggestion(Shape):
    pack: ReviewPack
    suggested: str
    votes: dict[str, int]
    neighbours: list[ReviewPack]


class NewClassGroup(Shape):
    size: int
    verdict: str
    models_agreed: str
    models_said: dict[str, int]
    packs: list[ReviewPack]


class SplitGroup(Shape):
    size: int
    packs: list[ReviewPack]


class Split(Shape):
    finding_class: str
    packs: int
    groups: list[SplitGroup]


class ClosePair(Shape):
    a: ReviewPack
    b: ReviewPack
    distance: float


class Boundary(Shape):
    classes: list[str]
    pairs: int
    examples: list[ClosePair]


class ClassReview(Shape):
    generated_at: str
    threshold: float
    evidence_only: bool
    packs: int
    classed: int
    unclassed: int
    pairs: int
    agreement: Agreement
    suggestions: list[Suggestion]
    new_class: list[NewClassGroup]
    split: list[Split]
    boundary: list[Boundary]
    repo: str | None
