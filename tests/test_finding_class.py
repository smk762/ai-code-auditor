"""Finding classes (#53): taxonomy loading, rule classification and the gold-set eval.

Titles here are synthetic. The real gold set quotes live findings, so it stays outside this
public repo (``~/.config/ai-code-auditor/eval/``)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from auditor import finding_class as fc
from auditor import finding_class_review as review
from auditor import trust_eval


def test_taxonomy_loads_and_every_class_has_a_guard() -> None:
    tax = fc.load_taxonomy()
    assert len(tax.ids) == len(set(tax.ids)) >= 15
    assert all(c.guard in {"ruff", "semgrep", "helper", "check", "import_contract", "none"} for c in tax.classes)
    # FindingClass.title is the class's list of compiled title patterns (not a display name).
    assert all(c.title and all(p.pattern for p in c.title) for c in tax.classes), \
        "every class needs at least one non-empty title pattern"
    assert set(tax.static_rules["bandit"].values()) <= set(tax.ids)


def test_bad_taxonomy_is_refused(tmp_path: Path) -> None:
    p = tmp_path / "t.yaml"
    p.write_text("classes:\n  - {id: a, title: [x]}\n  - {id: a, title: [y]}\n")
    with pytest.raises(ValueError, match="duplicate"):
        fc.load_taxonomy(p)
    p.write_text("classes:\n  - {id: a, title: [x]}\nstatic_rules:\n  bandit: {B1: nope}\n")
    with pytest.raises(ValueError, match="unknown classes"):
        fc.load_taxonomy(p)
    p.write_text("classes:\n  - {id: a, title: [x]}\nfamilies:\n  f: [a, nope]\n")
    with pytest.raises(ValueError, match="unknown label"):
        fc.load_taxonomy(p)
    p.write_text("classes:\n  - {id: a, title: [x]}\n  - {id: b, title: [y]}\nfamilies:\n  f: [a]\n  g: [a, b]\n")
    with pytest.raises(ValueError, match=r"two families: 'f' and 'g'"):
        fc.load_taxonomy(p)
    # The same label twice in one family is not a cross-family conflict: say so, or the message
    # sends the reader looking for a second family that isn't there.
    p.write_text("classes:\n  - {id: a, title: [x]}\nfamilies:\n  f: [a, a]\n")
    with pytest.raises(ValueError, match=r"listed twice in family 'f'"):
        fc.load_taxonomy(p)


def test_families_group_only_the_coin_toss_classes() -> None:
    """The correctness family holds the generic classes; no guardable class and no `unclear` is in one."""
    tax = fc.taxonomy()
    assert tax.family("missing_validation") == tax.family("logic_error") == "correctness"
    assert tax.family("ssrf") == "ssrf" and tax.family("unclear") == "unclear"
    guardable = {c.id for c in tax.classes if c.guard != "none"}
    assert not guardable & set(tax.families), "a guardable class must be scored exactly"


def test_family_extra_labels_match_the_models_extra_labels() -> None:
    from auditor.finding_class_llm import EXTRA_LABELS

    assert fc.FAMILY_EXTRA_LABELS == EXTRA_LABELS


@pytest.mark.parametrize("title,cls", [
    ("Client-controlled callback URL enables SSRF", "ssrf"),
    ("Upload name reaches the filesystem outside the root via path traversal", "path_traversal"),
    ("A ../ segment in the upload name is never validated", "path_traversal"),  # pack-...-85a6a1c7ad
    ("Admin routes fail open when the token env var is empty", "fail_open"),
    ("Service binds to all interfaces by default", "fail_open"),
    ("API key sent over plaintext HTTP to a configured host", "secret_exposure"),
    ("Provider keys stored unencrypted when the key is unset, so storage fails open", "secret_exposure"),
    ("Raw exception text returned to the client in the 502 body", "info_leak"),
    ("Unescaped filename lets an attacker inject a header", "injection"),
    ("Unbounded decode of client images allows memory exhaustion", "unbounded_resource"),
    ("Download call has no timeout", "missing_timeout"),
    ("Blocking file walks stall the event loop", "blocking_io_async"),
    ("Race condition between eviction and inference", "race_condition"),
    ("Zip handle is never closed", "resource_leak"),
    ("Non-atomic rewrite can destroy the file on interruption", "data_integrity"),
    ("Upstream failures are silently dropped from the summary", "silent_failure"),
    ("Path-traversal test can pass even if the server is vulnerable", "test_quality"),  # tests come first
    ("Selection is not reset when the job changes", "stale_state"),
    ("Empty list raises ValueError in the summary", "unhandled_error"),
    ("Seed field accepts unbounded values", "missing_validation"),  # not a resource problem
    ("Internal debug token can be revealed via the telemetry dump", "info_leak"),
])
def test_classify(title: str, cls: str) -> None:
    assert fc.classify(title).cls == cls


@pytest.mark.parametrize("title", [
    "Race weights are type-checked",          # 'race' the field, not a race condition
    "check_text leaks a ValueError",          # 'leaks' an exception, not a resource
    "Wide inputs get a black band at the bottom",
])
def test_ambiguous_words_dont_misfire(title: str) -> None:
    assert fc.classify(title).cls not in {"race_condition", "resource_leak"}


@pytest.mark.parametrize("title", [
    "Concurrent requests are capped at 8 by the concurrency limit",  # a limit, not a race
    "The worker pool is concurrent-safe by design",                  # a design note, not a race
    "Stale cache entries are expired on read",                       # expiring stale entries is intended
])
def test_a_bare_keyword_is_not_a_defect(title: str) -> None:
    """pack-ai-code-auditor-7939e7ef30: 'concurrent(ly)' and 'stale' alone captured unrelated findings
    (config/finding_classes.yaml). The keyword needs a defect phrase beside it."""
    assert fc.classify(title).cls not in {"race_condition", "stale_state"}


@pytest.mark.parametrize("title,cls", [
    ("Concurrent writes corrupt the cached session", "race_condition"),
    ("Concurrent requests overwrite each other's state", "race_condition"),
    ("Stale state leaks into the next request", "stale_state"),
    ("Stale value is served after a config change", "stale_state"),
    ("Leaked stale state from the previous run", "stale_state"),
])
def test_a_keyword_with_a_defect_phrase_still_matches(title: str, cls: str) -> None:
    assert fc.classify(title).cls == cls


def test_static_rule_ids_win() -> None:
    m = fc.classify("Something about a request", source="bandit", rule_id="B113")
    assert (m.cls, m.rule) == ("missing_timeout", "static:bandit:B113")
    assert fc.static_rule_id("bandit:B113:a.py:12", "bandit") == "B113"
    assert fc.static_rule_id("llm:u1:12", "bandit") == ""


def test_evaluate_reports_precision_coverage_and_mistakes(tmp_path: Path, monkeypatch) -> None:
    rows = [
        {"id": "1", "title": "Callback URL enables SSRF", "label": "ssrf", "set": "test"},
        {"id": "2", "title": "Zip handle is never closed", "label": "resource_leak", "set": "test"},
        {"id": "3", "title": "Empty list raises ValueError", "label": "logic_error", "set": "test"},  # rule wrong
        {"id": "4", "title": "Wrong rounding in the total", "label": "logic_error", "set": "test"},  # unclassified
        {"id": "5", "title": "Callback URL enables SSRF", "label": "ssrf", "set": "dev"},
    ]
    r = fc.evaluate(rows)
    t = r["sets"]["test"]
    assert (t["n"], t["classified"], t["right"]) == (4, 3, 2)
    assert t["precision"] == pytest.approx(2 / 3, abs=1e-3) and t["coverage"] == 0.75
    assert t["wrong"][0]["gold"] == "logic_error" and t["wrong"][0]["got"] == "unhandled_error"
    # logic_error and unhandled_error share the correctness family: right by family, wrong exactly
    assert t["wrong"][0]["same_family"] and t["right_family"] == 3 and t["precision_family"] == 1.0
    assert r["sets"]["dev"]["precision"] == 1.0

    eval_dir = tmp_path / "eval"
    eval_dir.mkdir()
    (eval_dir / "finding_classes_x.jsonl").write_text("\n".join(json.dumps(x) for x in rows))
    monkeypatch.setenv("AI_AUDIT_EVAL_DIR", str(eval_dir))
    assert len(review.load_gold()) == 5
    out = tmp_path / "reports"
    out.mkdir()
    g = {x.id: x for x in trust_eval.build_gates(None, None, trust_eval.classes_eval(out))}
    assert g["classes.precision"].status == "insufficient" and g["classes.precision"].n == 3  # needs 30
    # the gate counts a same-family answer as right (#651), and never falls back to the exact share
    assert g["classes.precision"].value == 1.0
    exact_only = {x.id: x for x in trust_eval.build_gates(None, None, {"sets": {"test": {"precision": 1.0, "classified": 68}}})}
    assert exact_only["classes.precision"].value is None and exact_only["classes.precision"].status == "insufficient"
    assert (out / fc.EVAL_NAME).exists()


def test_no_gold_set_means_insufficient(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_EVAL_DIR", str(tmp_path / "none"))
    assert trust_eval.classes_eval(tmp_path) is None
    g = {x.id: x for x in trust_eval.build_gates(None, None, None)}
    assert g["classes.precision"].status == "insufficient" and "no gold set" in g["classes.precision"].note


@pytest.mark.parametrize("title,cls", [
    ("zero-byte input raises ValueError in the parser", "unhandled_error"),
    ("Zero-byte upload crashes the importer", "unhandled_error"),
    ("zero-byte input is silently dropped", "silent_failure"),
    ("A zero-byte file is ignored instead of reported", "silent_failure"),
])
def test_zero_byte_is_classed_by_what_happens(title: str, cls: str) -> None:
    # A bare 'zero-byte' is an edge input, not a swallowed error: only an explicit swallow verb
    # makes it silent_failure, so a crash falls to unhandled_error (config/finding_classes.yaml).
    assert fc.classify(title).cls == cls


def test_load_taxonomy_rejects_scalar_title(tmp_path: Path) -> None:
    bad = tmp_path / "classes.yaml"
    bad.write_text("classes:\n  - id: bad\n    title: password\n", encoding="utf-8")
    with pytest.raises(ValueError, match="title"):
        fc.load_taxonomy(bad)
