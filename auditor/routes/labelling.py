"""Labelling: every queue a person labels, how far each one is, and the class review.

Each queue answers whole by default, as agents and the CLI read it. The app asks for less: ``?index=1`` is the ids and
labels alone, and ``?id=`` one item with its evidence. What a queue hides from the labeller is its own module's rule;
nothing here adds to an item. The routes that save a label are in ``audit_api``, the harm label's in ``api_harm``.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from auditor.api_models import answers
from auditor.api_models.labelling import (
    ClassReview, GoldQueue, HarmCouncilScore, HarmQueue, IntroducedQueue, OutcomeQueue, PairQueue, Queues, RelabelQueue,
    ReproQueue)
from auditor.routes import UI_TAG, output_dir

logger = logging.getLogger(__name__)
router = APIRouter(tags=[UI_TAG])

INDEX = Query(default=False, description="only each item's id and label: `index` is filled and `items` is empty")
NO_TRUST_RUN = "No labelling queue yet: run `ai-audit trust`."
NO_GOLD_SET = "No blind set yet: run `ai-audit eval classes --blind-set 100`."
NO_PAIRS = {"": "No pair queue yet: run `ai-audit embeddings pairs`.",
            "recheck": "No recheck round yet: run `ai-audit embeddings recheck`.",
            "matched": "No matched round yet: run `ai-audit embeddings matched`."}


def _part(q: dict[str, Any], key: str, index: bool, one: str) -> dict[str, Any]:
    """The part of *q* that was asked for. *key* names its items' id field."""
    if index:
        return {**q, "items": [], "index": [{"id": it[key], "label": it["label"]} for it in q["items"]]}
    if one:
        items = [it for it in q["items"] if it[key] == one]
        if not items:
            raise HTTPException(status_code=404, detail="That item is not in the queue any more.")
        return {**q, "items": items}
    return q


def _signed(it: dict[str, Any]) -> dict[str, Any]:
    return {"id": it["id"], "label": it["label"] or "", "note": it["note"] or "", "by": it["by"] or "",
            "labelled_at": it["labelled_at"]}


def _outcomes(out_dir: str) -> dict[str, Any] | None:
    from auditor.outcome_causes import blind_queue, load_labels

    return blind_queue(out_dir, load_labels())


def _repros(out_dir: str) -> dict[str, Any] | None:
    from auditor import repro_fidelity

    return repro_fidelity.queue(out_dir, repro_fidelity.load_labels())


def _pairs(out_dir: str, round_: str) -> dict[str, Any] | None:
    from auditor import recurrence_labels

    q = recurrence_labels.page_queue(out_dir, round_=round_)
    return None if q is None or (round_ and not q["items"]) else q


def _relabels() -> dict[str, Any] | None:
    from auditor import finding_class_llm as llm
    from auditor import finding_class_review as review
    from auditor.finding_class import taxonomy

    spec = review.RELABEL.get(llm.PROMPT_VERSION)
    rows = review.load_gold(reviewed=False)
    if spec is None or not rows:
        return None
    tax = taxonomy()
    new = list(spec["classes"])
    choices = [{"id": c.id, "description": c.description, "guard": c.guard, "new": c.id in new}
               for c in sorted(tax.classes, key=lambda c: c.id not in new)]
    choices += [{"id": x, "description": d, "guard": "none", "new": False}
                for x, d in (("logic_error", "plain logic bug, no other class"), (review.UNCLEAR, "can't tell"))]
    items = [{k: r.get(k) for k in ("id", "set", "title", "desc", "label", "label_first", "relabel")}
             for r in review.relabel_queue(rows, review.load_reviews(), llm.PROMPT_VERSION, tax)]
    return {"version": llm.PROMPT_VERSION, "new_classes": new, "choices": choices, "items": items}


def _gold(mode: str = "") -> dict[str, Any] | None:
    from auditor import class_gold

    q = class_gold.page_queue()
    if q is None:
        return None
    if mode == "recheck":
        return {"set": q["set"], "generated_at": q["generated_at"], "recheck": list(class_gold.RECHECK),
                "items": class_gold.recheck_queue()}
    if mode == "settle":
        return {"set": q["set"], "generated_at": q["generated_at"], "items": class_gold.settle_queue()}
    return q


def _harm(out_dir: str) -> dict[str, Any]:
    from auditor import harm_labels

    return {"items": harm_labels.candidates(out_dir)}


def _introduced(out_dir: str) -> dict[str, Any]:
    from auditor import introduced_labels

    return {"items": introduced_labels.queue(out_dir, index=True)["index"]}


def _state(name: str, read: Callable[[], dict[str, Any] | None], missing: str, skips: tuple[str, ...],
           key: str = "label") -> dict[str, Any]:
    """One queue's line on the overview. A queue that can't be read says so and leaves the others standing."""
    blank = {"id": name, "total": 0, "answered": 0, "counted": 0, "needed": 0, "generated_at": None}
    try:
        q = read()
        if q is None:
            return {**blank, "missing": missing}
        labels = [it[key] or "" for it in q["items"]]
        return {"id": name, "total": len(labels), "answered": sum(1 for x in labels if x),
                "counted": sum(1 for x in labels if x and x not in skips),
                "needed": q.get("min_sample", len(labels)),
                "generated_at": q.get("generated_at"), "missing": ""}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:  # the last two: JSON of another shape
        logger.warning("labelling queue %s unreadable: %s", name, exc)
        return {**blank, "missing": "Could not read this queue: the API's log says why."}


@router.get("/audit/labelling.json", responses=answers(Queues))
def get_labelling_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """How many items wait in each labelling queue. Counts only: never a label, a model's answer or a score."""
    skip = ("unclear",)
    return JSONResponse({"queues": [
        _state("outcome", lambda: _outcomes(out_dir), NO_TRUST_RUN, skip),
        _state("harm", lambda: _harm(out_dir), "", ()),
        _state("introduced", lambda: _introduced(out_dir), "", ("unsure",)),
        _state("recurrence", lambda: _pairs(out_dir, ""), NO_PAIRS[""], skip),
        _state("recurrence-recheck", lambda: _pairs(out_dir, "recheck"), NO_PAIRS["recheck"], skip),
        _state("recurrence-matched", lambda: _pairs(out_dir, "matched"), NO_PAIRS["matched"], skip),
        _state("repro", lambda: _repros(out_dir), NO_TRUST_RUN, skip),
        _state("class-relabel", _relabels, "No relabel round for the current class prompt, or no gold set.", (),
               key="relabel"),
        _state("class-gold", _gold, NO_GOLD_SET, ()),
        _state("class-gold-recheck", lambda: _gold("recheck"), NO_GOLD_SET, ()),
        _state("class-gold-settle", lambda: _gold("settle"), NO_GOLD_SET, ()),
    ]})


@router.get("/audit/outcome-labels.json", responses=answers(OutcomeQueue))
def get_outcome_labels_json(index: bool = INDEX, one: str = Query(default="", alias="id", max_length=200),
                            out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The labelling queue: each unverified or waived pack's text, never the rules' cause, plus saved labels.
    Read from the file the trust refresh writes, so it costs the same at any pack count. ``?index=1`` is the ids and
    labels alone, ``?id=`` one item."""
    q = _outcomes(out_dir)
    if q is None:
        raise HTTPException(status_code=404, detail=NO_TRUST_RUN)
    return JSONResponse(_part(q, "pack_id", index, one))


@router.get("/audit/repro-labels.json", responses=answers(ReproQueue))
def get_repro_labels_json(index: bool = INDEX, one: str = Query(default="", alias="id", max_length=200),
                          out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The repro-fidelity labelling queue plus saved labels. Read from the file the trust refresh writes, so it
    costs the same at any pack count. Whole, it is over a megabyte of test source: ``?index=1`` is the ids and labels
    alone, ``?id=`` one item."""
    q = _repros(out_dir)
    if q is None:
        raise HTTPException(status_code=404, detail=NO_TRUST_RUN)
    return JSONResponse(_part(q, "pack_id", index, one))


@router.get("/audit/recurrence-labels.json", responses=answers(PairQueue))
def get_recurrence_labels_json(round: str = Query("", max_length=20), index: bool = INDEX,
                               one: str = Query(default="", alias="id", max_length=400),
                               out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The #334 labelling queue (pairs of a resolved pack and a later one, distances withheld) plus saved labels.
    ``?round=recheck`` is the #336 blind recheck: its pairs only, its own labels. ``?round=matched`` checks the
    recurrence matcher: pairs it counts as regressions mixed with pairs it doesn't link, its own queue and labels.
    ``?index=1`` is the pair ids and labels alone, ``?id=`` one pair."""
    if round not in NO_PAIRS:
        raise HTTPException(status_code=422, detail=f"unknown round {round!r}")
    q = _pairs(out_dir, round)
    if q is None:
        raise HTTPException(status_code=404, detail=NO_PAIRS[round])
    return JSONResponse(_part(q, "pair_id", index, one))


@router.get("/audit/trust/harm-candidates.json", responses=answers(HarmQueue))
def get_harm_candidates_json(all: bool = Query(False), index: bool = INDEX,
                             one: str = Query(default="", alias="id", max_length=600),
                             out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Fix-forward candidates from the trust report (pending ones; ``?all=1`` every one), each with what a person
    needs to label it (``auditor/harm_context.py``): where the later commit names the PR, the PR's title, packs and
    diff, what came back, the files both change and the later commit's diff, all read from the repo's mirror. The
    subject, the diff and the context are the scanned repo's text: untrusted data. ``?index=1`` is the ids and
    labels alone and reads no mirror; ``?id=`` is one candidate, labelled or not. ``council`` is the harm council's
    suggestion (``auditor/harm_council.py``): a count while the candidate has no label, the answers once it has."""
    from auditor import harm_context, harm_council, harm_labels, untrusted

    every = harm_labels.candidates(out_dir)
    items = [c for c in every if all or not c["label"]]
    got: dict[str, Any] = {"labels": [{"id": k, "text": v} for k, v in harm_labels.LABEL_TEXT.items()],
                           "pending": sum(1 for c in items if not c["label"]),
                           "untrusted": ["subject", "diff", "context", "council"], "note": untrusted.NOTE}
    if index:
        return JSONResponse({**got, "items": [], "index": [_signed(c) for c in items]})
    if one:
        items = [c for c in every if c["id"] == one]
        if not items:
            raise HTTPException(status_code=404, detail="That candidate is not in the trust report any more.")
    answers_, first = harm_council.load(out_dir), harm_council.first_labels(out_dir)
    for c in items[:harm_labels.DIFF_ITEMS]:
        c["context"] = harm_context.context(c, out_dir)
        c["diff"] = c["context"].pop("diff")
        c["council"] = harm_council.shown(c, answers_, first)
    return JSONResponse({"items": items, **got})


@router.get("/audit/trust/harm-council.json", responses=answers(HarmCouncilScore))
def get_harm_council_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The harm council (``auditor/harm_council.py``) against the person's first labels: each member and the council,
    with the harmful candidates it missed and the harm it called wrongly apart. Counts only: no answer for a
    candidate a person hasn't labelled is in it."""
    from auditor import harm_council

    return JSONResponse(harm_council.score(out_dir))


@router.get("/audit/introduced-labels.json", responses=answers(IntroducedQueue))
def get_introduced_labels_json(size: int = Query(60, ge=1, le=500), index: bool = INDEX,
                               one: str = Query(default="", alias="id", max_length=200),
                               out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The #617 sample (fixed by pack id, so stable between visits) with each finding, its code at the merge and
    the PR that wrote the line, its label, and the precision summary. Finding text and code are the scanned repo's
    text: untrusted data. ``?index=1`` is the ids and labels alone and reads no git; ``?id=`` is one finding."""
    from auditor import introduced_labels

    q = introduced_labels.queue(out_dir, size=size, index=index, only=one)
    if one and not index and not q["items"]:
        raise HTTPException(status_code=404, detail="That finding is not in the sample any more.")
    return JSONResponse(q)


@router.get("/audit/class-review.json", responses=answers(ClassReview))
def get_class_review_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The latest class review (#360), written by ``ai-audit embeddings class-review``. Evidence only."""
    from auditor import class_review

    res = class_review.load_report(out_dir)
    if res is None:
        raise HTTPException(status_code=404, detail="No class review yet: run `ai-audit embeddings class-review`.")
    return JSONResponse(res)


@router.get("/audit/class-relabel.json", responses=answers(RelabelQueue))
def get_class_relabel_json() -> JSONResponse:
    """Gold rows the current class prompt's new classes may take, with their current label and any saved relabel."""
    from auditor import finding_class_llm as llm

    q = _relabels()
    if q is None:
        raise HTTPException(status_code=404, detail=f"No relabel round for {llm.PROMPT_VERSION}, or no gold set.")
    return JSONResponse(q)


@router.get("/audit/class-gold.json", responses=answers(GoldQueue))
def get_class_gold_json(recheck: bool = False, settle: bool = False) -> JSONResponse:
    """The blind set (title and description only) with saved labels, and the classes to choose from. With *recheck*,
    the rows to re-check against the definitions, each with its first label (``class_gold.RECHECK``). With *settle*, the
    rows to re-pick once the set is scored, with nothing but their text (``class_gold.build_settle``)."""
    from auditor import finding_class_review as review
    from auditor.finding_class import taxonomy

    q = _gold("recheck" if recheck else "settle" if settle else "")
    if q is None:
        raise HTTPException(status_code=404, detail=NO_GOLD_SET)
    q["choices"] = [{"id": c.id, "description": c.description} for c in taxonomy().classes] + [
        {"id": "logic_error", "description": "A plain logic bug (wrong computation, condition or mapping) that fits "
                                             "no other class."},
        {"id": review.UNCLEAR, "description": "Can't tell from the text."}]
    return JSONResponse(q)
