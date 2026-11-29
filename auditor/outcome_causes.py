"""Why packs end ``unverified`` or resolved on a waiver (#165).

The trust metrics count those outcomes; this module gives each one a single cause, so a recurring
cause (an environment gap, a repo with no test harness) shows up as a number rather than being found
by hand, as #102, #136 and #141 were. Rules only, no model calls.

=========================  ====================================================================
Cause                      What it means
=========================  ====================================================================
``fix_is_the_test``        The finding is about a test (too weak, a helper or teardown inside it),
                           so no test can fail on ``dev`` by construction.
``patch_or_base``          The patch didn't apply, or the fix was already on ``dev``.
``credentials``            A fetch or check was refused for permission or credentials.
``validator``              The validator itself: a timeout, a crash, a flake, a bug.
``environment``            The validator's env couldn't run the tests: missing deps, an import error
                           at collection, the interpreter, tests skipped for a missing package.
``not_testable``           By design: the behaviour needs a DOM or browser, hardware, a live service,
                           or a script run by hand, and the repo has no harness for it.
``no_test_ran``            Nothing that can fail ran: only lint, or every test was skipped.
``no_repro``               Tests ran, but none shows the bug: no test was added, none fails on
                           ``dev``, or the ones that do belong to another pack.
``unknown``                No rule matched (free-text waivers mostly).
=========================  ====================================================================

The validator's own messages (``evidence.decide`` reasons) are fixed strings, so an ``unverified``
pack's cause is read exactly. A waiver is the agent's free text, matched by the rules below in
order, first match wins: a test-only fix that also lacked a dependency is ``fix_is_the_test``,
because it couldn't have shown the bug in any env.

This is a report. Nothing here changes a pack's status, a gate or the headline metrics.
Precision per cause is measured against hand labels in ``AI_AUDIT_EVAL_DIR/outcome_cause_labels.json``
(``{"labels": {"<pack id>": "<cause>"}}``), outside git like the classes gold set; below
``MIN_LABELS`` it is ``insufficient``.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

CAUSES = ("fix_is_the_test", "patch_or_base", "credentials", "validator", "environment",
          "not_testable", "no_test_ran", "no_repro", "unknown")
MIN_LABELS = 50
EXAMPLES_PER_CAUSE = 25

# (rule id, cause, pattern), first match wins. Patterns are matched case-insensitively against the
# evidence reason, the repro notes, the waiver and the last status note, joined.
_R = re.IGNORECASE
RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = tuple((rid, cause, re.compile(p, _R)) for rid, cause, p in (
    # the validator's fixed messages (evidence.decide), most specific first
    ("scoped_out", "no_repro", r"but none is this pack's own"),
    ("no_dev_failure", "no_repro", r"none of the patch's tests fails on dev"),
    ("no_test_added", "no_repro", r"no test added or changed"),
    ("cited_test_unchanged", "no_repro", r"the pack cites \S+, which the patch doesn't change"),
    ("structure_remains", "no_repro", r"still in a cycle|the violation is still there|structure scan didn't run"),
    ("short_waiver", "unknown", r"evidence_waiver needs a reason of at least"),
    # a waiver saying the fix is the test, before any env wording it may also carry
    ("test_only_fix", "fix_is_the_test",
     r"\btest[- ](?:only|strength|helper)\b|(?:finding|defect|bug|fix|change) is (?:in|to|about) (?:a |the )?tests?\b|"
     r"finding is a [\w -]{0,40}\b(?:in|inside) a test|finding is a test assertion|false positive in a test|"
     r"fix (?:is|lives in|strengthens) the test|the fix is the (?:test|stricter|fixture)|"
     r"(?:defect|bug) is in (?:a test|helpers? local to the test)|test'?s own teardown|"
     r"strengthen(?:s|ed)? (?:a|the|that) test|tests? (?:is|was) too weak|fixes live in the test modules"),
    # a change with nothing observable to test: docs, types, memory, a lint waiver
    ("no_behaviour_change", "not_testable",
     r"\b(?:docstring|documentation|doc|type|memory|comment)[- ]only\b|no behaviou?r (?:change|bug|to (?:test|fail))|"
     r"no input distinguishes|lint-rule finding|not a behaviou?r change|no behaviou?r changes"),
    ("already_merged", "patch_or_base", r"already (?:merged|on dev|landed)|doesn't apply|does not apply|"
                                         r"patch failed to apply|merge conflict"),
    # env before credentials and validator: an env waiver often goes on to describe a local run in detail
    ("validator_env", "environment",
     r"validator'?s?(?: \w+)? (?:env|environment|venv)|(?:env|environment) lacks|importerror|modulenotfound|"
     r"cannot import|can't import|could not import|import error|importorskip|undeclared|requires-python|"
     r"interpreter|lacks? (?:the )?\S+ deps|missing (?:test )?dep|deps? (?:are |is )?missing|"
     r"validator[^.]{0,40}\bskip|tests? (?:that )?needs? \w+(?:,| \(| which)|"
     r"produced no results on the patched tree|collection error|error(?:s|ed)? at collection"),
    ("validator_gap", "validator", r"validator doesn'?t (?:read|run)|validator does not (?:read|run)|"
                                   r"validate_patch does not run|(?:validator|test run|pytest|run) timed out|"
                                   r"timed out after|validator (?:bug|crash)|\bflak(?:e|y)\b|"
                                   r"produced no results on (?:either|both) tree"),
    ("credentials", "credentials", r"\b(?:401|403)\b|permission denied|credentials? (?:missing|refused|unset)|"
                                   r"authentication (?:failed|required)|token (?:missing|unset|expired)"),
    ("no_harness", "not_testable",
     r"no (?:dom|js|browser|ui|e2e|unit[- ]test|test) (?:test )?(?:environment|harness|setup|runner)|"
     r"browser[- ]only|browser spec|react component|ui-only|run by hand|checked by hand|by hand against|"
     r"needs? (?:a )?(?:gpu|hardware|real |live |imagemagick|postgres|network)|live (?:service|server|library)|"
     r"only against a live|no (?:pytest or vitest )?test can exercise|"
     r"no tests?(?: cover|:| for)|inline-script|not tests\b"),
    ("nothing_passed", "no_test_ran", r"no test passed \(\d+ skipped|every test was skipped|all skipped"),
    ("lint_only", "no_test_ran", r"only lint ran|no tests ran \(lint only\)|lint[_ ]only"),
    ("couldnt_run", "no_test_ran", r"couldn't run the patch's tests on both trees|didn't run"),
    ("passes_on_dev", "no_repro", r"passes on (?:both trees|dev)|already (?:correct|behaves|holds|right)|"
                                  r"no test can fail|nothing can fail|can't fail on dev|cannot fail"),
))


def _text(evidence: dict[str, Any], note: str) -> str:
    repro = evidence.get("repro") or {}
    parts = [str(evidence.get("reason") or ""), " ".join(str(n) for n in repro.get("notes") or []),
             str(evidence.get("waiver") or ""), note or ""]
    return " | ".join(p for p in parts if p)


def outcome(status: str, evidence: dict[str, Any] | None) -> str:
    """``"unverified"`` or ``"waived"`` when a pack in this state is in scope, else ``""``."""
    if status == "unverified":
        return "unverified"
    if status == "resolved" and (evidence or {}).get("kind") == "waiver":
        return "waived"
    return ""


def classify(status: str, evidence: dict[str, Any] | None, note: str = "") -> tuple[str, str]:
    """(cause, rule id) for one pack's outcome. Waivers are read from the waiver text; the validator's
    reason on a waived pack ("evidence waived: …") repeats it, so it adds nothing."""
    ev = evidence or {}
    if outcome(status, ev) == "waived":
        text = str(ev.get("waiver") or "") or note
    else:
        text = _text(ev, note)
    for rid, cause, pat in RULES:
        if pat.search(text):
            return cause, rid
    return "unknown", ""


def _last_note(history: list[dict[str, Any]], status: str) -> str:
    for h in reversed(history or []):
        if h.get("status") == status:
            return str(h.get("note") or "")
    return ""


def report(packs: list[Any], *, labels: dict[str, str] | None = None) -> dict[str, Any]:
    """Counts by cause and by repo, examples linking to packs, and precision against *labels*.
    *packs* are ``trust_metrics.PackView``s."""
    by_cause: Counter[str] = Counter()
    by_outcome: dict[str, Counter[str]] = defaultdict(Counter)
    by_repo: dict[str, Counter[str]] = defaultdict(Counter)
    by_rule: Counter[str] = Counter()
    examples: dict[str, list[dict[str, Any]]] = defaultdict(list)
    predicted: dict[str, str] = {}
    for p in packs:
        o = outcome(p.status, p.evidence)
        if not o:
            continue
        cause, rule = classify(p.status, p.evidence, _last_note(p.history, p.status))
        predicted[p.id] = cause
        by_cause[cause] += 1
        by_outcome[o][cause] += 1
        by_repo[p.repo][cause] += 1
        by_rule[rule or "none"] += 1
        if len(examples[cause]) < EXAMPLES_PER_CAUSE:
            examples[cause].append({"pack_id": p.id, "repo": p.repo, "outcome": o, "rule": rule, "title": p.title})
    return {
        "causes": list(CAUSES),
        "total": sum(by_cause.values()),
        "by_cause": {c: by_cause[c] for c in CAUSES if by_cause[c]},
        "by_outcome": {o: dict(c) for o, c in sorted(by_outcome.items())},
        "by_repo": {r: dict(c) for r, c in sorted(by_repo.items())},
        "by_rule": dict(by_rule.most_common()),
        "examples": dict(examples),
        "precision": precision(predicted, labels or {}),
    }


def precision(predicted: dict[str, str], labels: dict[str, str]) -> dict[str, Any]:
    """Per cause: of the labelled packs given that cause, the share whose label agrees. Labels for packs
    no longer in scope are ignored. Below ``MIN_LABELS`` usable labels the result is ``insufficient``."""
    pairs = [(predicted[pid], lab) for pid, lab in labels.items() if pid in predicted and lab in CAUSES]
    out: dict[str, Any] = {"n": len(pairs), "min_sample": MIN_LABELS}
    if len(pairs) < MIN_LABELS:
        return {**out, "status": "insufficient"}
    per: dict[str, dict[str, Any]] = {}
    for cause in CAUSES:
        got = [lab for pred, lab in pairs if pred == cause]
        if got:
            per[cause] = {"n": len(got), "precision": round(sum(lab == cause for lab in got) / len(got), 4)}
    agree = sum(pred == lab for pred, lab in pairs)
    return {**out, "status": "measured", "overall": round(agree / len(pairs), 4), "by_cause": per}


def labels_path() -> Path:
    from auditor.finding_class import eval_dir

    return eval_dir() / "outcome_cause_labels.json"


def load_labels(path: Path | None = None) -> dict[str, str]:
    """Hand labels, or {} when there are none or the file can't be read (the report says insufficient)."""
    try:
        data = json.loads((path or labels_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    labels = data.get("labels") if isinstance(data, dict) else None
    return {str(k): str(v) for k, v in labels.items()} if isinstance(labels, dict) else {}
