"""Second-labeller review (#53): blind pass, unattributed adjudication, agreement, gold override.
Synthetic rows only; the real gold set stays outside this public repo."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from auditor import finding_class as fc
from auditor import finding_class_review as rv

GOLD = [
    {"id": "a", "title": "Callback URL enables SSRF", "desc": "secret-first-label-hint", "label": "ssrf", "set": "test"},
    {"id": "b", "title": "Zip handle never closed", "label": "resource_leak", "set": "test"},
    {"id": "c", "title": "Wrong rounding", "label": "logic_error", "set": "test"},
    {"id": "d", "title": "Dev only", "label": "ssrf", "set": "dev"},
]


def scripted(*answers: str):
    it = iter(answers)
    return lambda _prompt: next(it)


def write_gold(d: Path) -> None:
    (d / "finding_classes_x.jsonl").write_text("\n".join(json.dumps(r) for r in GOLD))


def test_blind_pass_never_shows_the_first_label_and_resumes(tmp_path: Path) -> None:
    shown: list[str] = []
    n = rv.run_blind(GOLD, directory=tmp_path, ask=scripted("ssrf", "q"), out=shown.append)
    assert n == 1
    text = "\n".join(shown)
    assert "Dev only" not in text                     # held-out set only
    for r in GOLD[:3]:                                 # the first label is never printed next to its finding
        assert f"label: {r['label']}" not in text and f"A: {r['label']}" not in text
    first_id = next(iter(rv.load_reviews(tmp_path)))
    left = rv.blind_queue(GOLD, rv.load_reviews(tmp_path))
    assert len(left) == 2 and first_id not in {r["id"] for r in left}  # resumes where it stopped

    rv.run_blind(GOLD, directory=tmp_path, ask=scripted("bogus", "u", "s"), out=lambda _: None)
    labels = {k: v.get("second") for k, v in rv.load_reviews(tmp_path).items()}
    assert sorted(labels.values()) == ["ssrf", "unclear"]  # the bogus answer was refused, the skip not saved


def test_limit_zero_presents_no_findings(tmp_path: Path) -> None:
    shown: list[str] = []

    def no_answers(_prompt: str) -> str:  # nothing should ever be asked
        raise AssertionError("limit=0 must not present any finding")

    n = rv.run_blind(GOLD, directory=tmp_path, limit=0, ask=no_answers, out=shown.append)
    assert n == 0
    assert "findings to label" in "\n".join(shown)
    assert any("0 findings to label" in line for line in shown)  # empty queue, not the whole held-out set
    assert rv.load_reviews(tmp_path) == {}


def test_limit_caps_the_queue(tmp_path: Path) -> None:
    shown: list[str] = []
    n = rv.run_blind(GOLD, directory=tmp_path, limit=1, ask=scripted("q"), out=shown.append)
    assert n == 0
    assert any("1 findings to label" in line for line in shown)


def test_number_answers_follow_the_menu(tmp_path: Path) -> None:
    choices = rv._choices(fc.taxonomy())
    assert rv._parse("1", choices) == choices[0] and rv._parse(str(len(choices) + 1), choices) is None
    assert rv._parse("logic_error", choices) == "logic_error" and rv._parse("u", choices) == rv.UNCLEAR


def adjudicated(tmp_path: Path, second: dict[str, str], finals: list[str]) -> dict:
    for rid, lab in second.items():
        rv._append(tmp_path, {"id": rid, "second": lab})
    shown: list[str] = []
    rv.run_adjudicate(GOLD, directory=tmp_path, seed=1, ask=scripted(*finals), out=shown.append)
    return {"shown": "\n".join(shown), "reviews": rv.load_reviews(tmp_path)}


def test_adjudication_only_asks_about_disagreements_unattributed(tmp_path: Path) -> None:
    out = adjudicated(tmp_path, {"a": "ssrf", "b": "data_integrity", "c": "unhandled_error"}, ["a", "logic_error"])
    assert "[1/2]" in out["shown"] and "Callback URL" not in out["shown"]  # 'a' agreed: never asked
    assert "first" not in out["shown"].lower() and "yours" not in out["shown"].lower()
    # Both labels appear, unattributed, as A and B.
    assert ("A: resource_leak" in out["shown"]) != ("B: resource_leak" in out["shown"])
    finals = {k: v["final"] for k, v in out["reviews"].items() if "final" in v}
    assert set(finals) == {"b", "c"}
    queue = rv.disputes(GOLD, {"a": {"second": "ssrf"}, "b": {"second": "x"}, "c": {"second": "y"}})
    second = queue[1]["id"]
    assert finals[second] == "logic_error"                  # a class id picks a third label
    first = queue[0]["id"]
    assert finals[first] in {GOLD[1]["label"], "data_integrity"} if first == "b" else \
        finals[first] in {"logic_error", "unhandled_error"}  # 'a' picked one of the pair


def test_agreement_and_kappa(tmp_path: Path) -> None:
    reviews = {"a": {"second": "ssrf"}, "b": {"second": "data_integrity"}, "c": {"second": "logic_error"}}
    ag = rv.agreement(GOLD, reviews)
    assert (ag["n"], ag["agree"], ag["disputed"]) == (3, 2, 1)
    assert ag["kappa"] == pytest.approx((2 / 3 - 2 / 9) / (1 - 2 / 9), abs=1e-3)  # chance: ssrf + logic_error
    assert (ag["guard_n"], ag["guard_agree"]) == (2, 1)  # 'c' is logic_error on both sides: no guard
    assert rv.agreement(GOLD, {})["n"] == 0


def test_gold_uses_the_adjudicated_label(tmp_path: Path) -> None:
    write_gold(tmp_path)
    rv._append(tmp_path, {"id": "b", "second": "data_integrity"})
    rv._append(tmp_path, {"id": "b", "final": "data_integrity"})
    rv._append(tmp_path, {"id": "c", "second": "unclear"})
    rv._append(tmp_path, {"id": "c", "final": "unclear"})
    rows = {r["id"]: r for r in rv.load_gold(tmp_path)}
    assert rows["b"]["label"] == "data_integrity" and rows["b"]["label_first"] == "resource_leak"
    assert "c" not in rows                                  # settled as unclear: no usable label
    assert rows["a"]["label"] == "ssrf" and rows["a"]["label_first"] == "ssrf"  # never disputed: first label kept
    assert {r["id"] for r in rv.load_gold(tmp_path, reviewed=False)} == {"a", "b", "c", "d"}
    assert not list(tmp_path.glob("finding_classes_review*"))  # the review file is never read as gold


def test_load_reviews_skips_corrupt_lines_and_append_heals_a_torn_tail(tmp_path: Path):
    rv._append(tmp_path, {"id": "a", "final": "injection"})
    p = rv.review_path(tmp_path)
    with p.open("a", encoding="utf-8") as f:
        f.write("[1, 2]\n{\"second\": \"x\"}\n{\"id\": \"b\", \"fin")  # no id, wrong type, torn write
    rv._append(tmp_path, {"id": "c", "second": "data_integrity"})
    reviews = rv.load_reviews(tmp_path)
    assert reviews == {"a": {"final": "injection"}, "c": {"second": "data_integrity"}}


def test_load_reviews_skips_an_undecodable_line(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A torn multibyte byte in one line must not make the rest of the review history unreadable."""
    rv._append(tmp_path, {"id": "a", "final": "injection"})
    p = rv.review_path(tmp_path)
    with p.open("ab") as f:
        # invalid UTF-8 inside a JSON string: errors="replace" would keep a corrupted label
        f.write(b'{"id": "b", "final": "inje\xffction"}\n')
    rv._append(tmp_path, {"id": "c", "second": "data_integrity"})
    with caplog.at_level("WARNING", logger="auditor.finding_class_review"):
        reviews = rv.load_reviews(tmp_path)
    assert reviews == {"a": {"final": "injection"}, "c": {"second": "data_integrity"}}
    assert any("skipping unparseable review line" in r.message for r in caplog.records)


RELABEL_GOLD = [
    {"id": "u1", "title": "Non-UTF-8 config file crashes the loader", "label": "unhandled_error", "set": "test"},
    {"id": "u2", "title": "Loader fails on odd bytes", "desc": "read_text raises UnicodeDecodeError",
     "label": "unhandled_error", "set": "dev"},
    {"id": "p1", "title": "Debug print statement present", "label": "logic_error", "set": "dev"},
    {"id": "x1", "title": "Callback URL enables SSRF", "label": "ssrf", "set": "test"},
]


def _relabel_gold(d: Path) -> None:
    (d / "finding_classes_r.jsonl").write_text("\n".join(json.dumps(r) for r in RELABEL_GOLD))


def test_a_taxonomy_relabel_queues_the_rows_a_new_class_may_take_and_wins_over_the_first_label(tmp_path) -> None:
    _relabel_gold(tmp_path)
    rows = rv.load_gold(tmp_path, reviewed=False)
    queue = rv.relabel_queue(rows, rv.load_reviews(tmp_path), "v2")
    assert {r["id"] for r in queue} == {"u1", "u2", "p1"}  # a title rule, a word in the description, a title rule
    rv.save_relabel("u1", "undecodable_input", "v2", directory=tmp_path)
    rv.save_relabel("p1", "logic_error", "v2", directory=tmp_path)  # kept: recorded as done, label unchanged
    with pytest.raises(KeyError):
        rv.save_relabel("x1", "ssrf", "v2", directory=tmp_path)  # not queued
    with pytest.raises(ValueError):
        rv.save_relabel("u2", "bogus", "v2", directory=tmp_path)
    gold = {r["id"]: r for r in rv.load_gold(tmp_path)}
    assert (gold["u1"]["label"], gold["u1"]["label_first"]) == ("undecodable_input", "unhandled_error")
    assert gold["p1"]["label"] == "logic_error" and gold["u2"]["label"] == "unhandled_error"
    # a relabel outranks an adjudicated label, and clearing it brings the adjudicated one back
    rv._append(tmp_path, {"id": "u2", "final": "missing_validation"})
    rv.save_relabel("u2", "undecodable_input", "v2", directory=tmp_path)
    assert {r["id"]: r for r in rv.load_gold(tmp_path)}["u2"]["label"] == "undecodable_input"
    rv.save_relabel("u2", "", "v2", directory=tmp_path)
    assert {r["id"]: r for r in rv.load_gold(tmp_path)}["u2"]["label"] == "missing_validation"
    # a relabel is its own entry: the second-labeller adjudication (and its agreement figures) never sees it
    assert {k: v.get("final") for k, v in rv.load_reviews(tmp_path).items()} == {"u1": None, "p1": None,
                                                                                 "u2": "missing_validation"}


def test_the_relabel_routes(client, monkeypatch, tmp_path: Path) -> None:
    from auditor import finding_class_llm as llm

    monkeypatch.setattr(llm, "PROMPT_VERSION", "v3")  # the v2/v3 relabel round; v4 has none (it relabels nothing)
    ed = tmp_path / "gold"
    ed.mkdir()
    monkeypatch.setenv("AI_AUDIT_EVAL_DIR", str(ed))
    assert client.get("/audit/class-relabel.json").status_code == 404  # no gold set
    _relabel_gold(ed)
    body = client.get("/audit/class-relabel.json").json()
    assert body["version"] == llm.PROMPT_VERSION and body["new_classes"] == ["undecodable_input", "debug_print"]
    assert {c["id"] for c in body["choices"][:2]} == set(body["new_classes"])
    assert {it["id"] for it in body["items"]} == {"u1", "u2", "p1"}
    assert client.post("/audit/class-relabel", json={"id": "u1", "label": "undecodable_input"}).status_code == 200
    saved = {it["id"]: it["relabel"] for it in client.get("/audit/class-relabel.json").json()["items"]}
    assert saved["u1"] == "undecodable_input"
    assert client.post("/audit/class-relabel", json={"id": "x1", "label": "ssrf"}).status_code == 404
    assert client.post("/audit/class-relabel", json={"id": "u1", "label": "bogus"}).status_code == 422
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "s3cret-token-value")
    assert client.post("/audit/class-relabel", json={"id": "u1", "label": ""}).status_code == 401


def test_keep_on_an_adjudicated_row_keeps_the_adjudicated_label(tmp_path) -> None:
    """#649: the queue's ``label`` is the current one, so the page's Keep can't write the first label back over a
    second labeller's adjudication."""
    _relabel_gold(tmp_path)
    rv._append(tmp_path, {"id": "u2", "second": "missing_validation"})
    rv._append(tmp_path, {"id": "u2", "final": "missing_validation"})
    rows = rv.load_gold(tmp_path, reviewed=False)
    item = {r["id"]: r for r in rv.relabel_queue(rows, rv.load_reviews(tmp_path), "v2")}["u2"]
    assert (item["label"], item["label_first"]) == ("missing_validation", "unhandled_error")
    rv.save_relabel("u2", item["label"], "v2", directory=tmp_path)  # what Keep sends
    assert {r["id"]: r for r in rv.load_gold(tmp_path)}["u2"]["label"] == "missing_validation"


def test_a_finding_first_labelled_unclear_is_not_scored(tmp_path: Path) -> None:
    """No class can be right for it, so counting it would make every answer wrong. A settled class brings it back."""
    rows = [{"id": i, "title": "t", "label": lab, "set": "test"}
            for i, lab in (("a", "ssrf"), ("b", rv.UNCLEAR), ("c", rv.UNCLEAR))]
    (tmp_path / "finding_classes_x.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    rv._append(tmp_path, {"id": "c", "final": "ssrf"})
    gold = rv.load_gold(tmp_path)
    assert {r["id"]: r["label"] for r in gold} == {"a": "ssrf", "c": "ssrf"}
    got = fc.evaluate(gold, predict=lambda r: "ssrf")["sets"]["test"]
    assert (got["n"], got["precision"]) == (2, 1.0)
    assert len(rv.load_gold(tmp_path, reviewed=False)) == 3  # still in the file, so a new blind set won't resample it
