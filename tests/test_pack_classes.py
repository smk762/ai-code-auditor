"""Classes onto packs (#53): consensus, the frozen prompt, the cache, write and remove. No API."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from auditor import finding_class as fc
from auditor import finding_class_llm as llm
from auditor import pack_classes, trust_eval
from auditor.agent_pack import load_pack, packs_dir
from wiki.batch import Result, StageStats


def test_consensus_needs_every_model() -> None:
    assert llm.PROMPT_VERSION == "v5"
    assert llm.RECONSIDER["v5"] == frozenset({"resource_leak", "missing_validation", "logic_error"})
    assert llm.consensus(["ssrf", "ssrf", "ssrf"]) == "ssrf"
    assert llm.consensus(["ssrf", "ssrf", "injection"]) == ""
    assert llm.consensus(["", "", ""]) == "" and llm.consensus([]) == ""


def test_only_guardable_consensus_is_written() -> None:
    assert pack_classes.decide(dict.fromkeys(llm.MODELS, "ssrf")) == "ssrf"
    assert pack_classes.decide(dict.fromkeys(llm.MODELS, "logic_error")) == ""
    none_guard = next(c.id for c in fc.taxonomy().classes if c.guard == "none")
    assert pack_classes.decide(dict.fromkeys(llm.MODELS, none_guard)) == ""
    assert pack_classes.decide({**dict.fromkeys(llm.MODELS, "ssrf"), llm.MODELS[0]: "injection"}) == ""


def test_frozen_prompt_is_written_from_gold_and_read_without_it(tmp_path: Path) -> None:
    assert llm.frozen_system(tmp_path) is None              # nothing frozen, no gold: no prompt at all
    gold = [{"id": "d", "title": "Dev ssrf example", "label": "ssrf", "set": "dev"}]
    s = llm.frozen_system(tmp_path, gold)
    assert "Dev ssrf example" in s and llm.frozen_system(tmp_path) == s


def test_a_dry_run_does_not_replace_the_frozen_prompt(tmp_path: Path, monkeypatch) -> None:
    measured = llm.frozen_system(tmp_path, [{"id": "d", "title": "Dev ssrf example", "label": "ssrf", "set": "dev"}])
    monkeypatch.setattr(llm, "_INSTRUCTIONS", llm._INSTRUCTIONS + " Changed.")  # unchanged, the frozen one is kept
    other = [{"id": "e", "title": "Another injection example", "label": "injection", "set": "dev"}]
    priced = llm.frozen_system(tmp_path, other, freeze=False)  # what `eval classes --llm --dry-run` prices
    assert "Another injection example" in priced
    # dry run must not replace the file; a stale prompt is not what the classifier reads (see below)
    assert (llm.classes_dir(tmp_path) / llm.SYSTEM_FILE).read_text(encoding="utf-8") == measured


def test_stale_frozen_prompt_is_not_returned_without_gold(tmp_path: Path, monkeypatch) -> None:
    """pack_classes.run reads the frozen prompt with no gold. A taxonomy that has moved on since
    the freeze must not be classified with that file under the same PROMPT_VERSION."""
    import dataclasses

    from auditor import finding_class as fc

    gold = [{"id": "d", "title": "Dev ssrf example", "label": "ssrf", "set": "dev"}]
    measured = llm.frozen_system(tmp_path, gold)
    assert llm.frozen_system(tmp_path) == measured

    def shifted() -> fc.Taxonomy:
        tax = fc.taxonomy()
        first = tax.classes[0]
        changed = dataclasses.replace(first, description=first.description + " (revised)")
        return dataclasses.replace(tax, classes=[changed if c is first else c for c in tax.classes])

    monkeypatch.setattr(llm, "taxonomy", shifted)
    assert llm.frozen_system(tmp_path) is None
    assert llm.frozen_system(tmp_path, []) is None  # empty gold is the same no-gold path
    write(tmp_path, "p-ssrf", "Callback URL enables SSRF")
    assert "skipped" in pack_classes.run(tmp_path, dry_run=True)


def test_gate_scores_consensus_from_stored_answers(tmp_path: Path, monkeypatch) -> None:
    gold = [{"id": str(i), "title": f"T{i}", "label": "ssrf", "set": "test"} for i in range(4)]
    ed = tmp_path / "eval"
    ed.mkdir()
    (ed / "finding_classes_t.jsonl").write_text("\n".join(json.dumps(r) for r in gold))
    monkeypatch.setenv("AI_AUDIT_EVAL_DIR", str(ed))
    assert trust_eval.classes_eval(tmp_path)["classifier"] == "rules"
    for m in llm.MODELS:
        llm.save_gold_preds(tmp_path, gold, m, ["ssrf", "ssrf", "injection" if m == llm.MODELS[0] else "ssrf", ""])
    rep = trust_eval.classes_eval(tmp_path)
    t = rep["sets"]["test"]
    assert rep["classifier"] == "consensus" and (t["classified"], t["right"]) == (2, 2)


def write(out: Path, pid: str, title: str, kind: str = "nightly") -> None:
    d = packs_dir(out)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{pid}.yaml").write_text(json.dumps({
        "work_item_id": pid, "kind": kind, "status": "open", "repo": {"name": "r"},
        "narrative": {"title": title, "description": "d"}, "location": {"file_path": "a.py", "line": 1},
        "governance": {}}))


class Fake:
    calls = 0

    def __init__(self, answer):
        self.answer = answer

    def run(self, stage, requests):
        Fake.calls += len(requests)
        out = {}
        for req in requests:
            lines = req.params["messages"][0]["content"].splitlines()[1:]
            out[req.custom_id] = Result(req.custom_id, stop_reason="end_turn", text=json.dumps(
                {"labels": [{"i": i, "class": self.answer(stage, line)} for i, line in enumerate(lines)]}))
        return out, StageStats(requested=len(requests), cost_usd=0.01)


def test_the_nightly_step_writes_links_on_the_current_base(tmp_path: Path, monkeypatch) -> None:
    """Without the base, its index rebuild falls back to each pack's stored pack_url, which may name an old host."""
    monkeypatch.setenv("AI_AUDIT_PUBLIC_BASE_URL", "https://audit.example")
    llm.frozen_system(tmp_path, [{"id": "d", "title": "x", "label": "ssrf", "set": "dev"}])
    write(tmp_path, "p-ssrf", "Callback URL enables SSRF")
    f = packs_dir(tmp_path) / "p-ssrf.yaml"
    f.write_text(json.dumps({**json.loads(f.read_text()),
                             "repair": {"pack_url": "https://old.example/audit/packs/p-ssrf"}}))
    assert pack_classes.run_quietly(tmp_path, runner_factory=lambda: Fake(lambda s, line: "ssrf"))["written"] == 1
    [entry] = json.loads((packs_dir(tmp_path) / "INDEX.json").read_text())["packs"]
    assert entry["url"] == "https://audit.example/audit/packs/p-ssrf"


def test_run_writes_caches_and_removes(tmp_path: Path) -> None:
    llm.frozen_system(tmp_path, [{"id": "d", "title": "x", "label": "ssrf", "set": "dev"}])
    write(tmp_path, "p-ssrf", "Callback URL enables SSRF")
    write(tmp_path, "p-split", "Something ambiguous")
    write(tmp_path, "p-world", "World model", kind="world_model")

    def answer(stage, line):
        if "SSRF" in line:
            return "ssrf"
        return "injection" if stage.endswith("haiku-5-5") else "missing_validation"

    Fake.calls = 0
    rep = pack_classes.run(tmp_path, runner_factory=lambda: Fake(answer))
    assert rep["packs"] == 2 and rep["written"] == 1 and rep["by_class"] == {"ssrf": 1}
    fc_ = load_pack(tmp_path, "p-ssrf")["governance"]["finding_class"]
    assert fc_["id"] == "ssrf" and fc_["by"] == f"consensus:cls-{llm.PROMPT_VERSION}" and fc_["guard"]
    assert "finding_class" not in (load_pack(tmp_path, "p-split")["governance"] or {})
    assert json.loads((packs_dir(tmp_path) / "INDEX.json").read_text())["packs"]

    calls = Fake.calls
    again = pack_classes.run(tmp_path, runner_factory=lambda: Fake(answer))
    assert again["classified_now"] == 0 and Fake.calls == calls and again["written"] == 0   # cached: free

    write(tmp_path, "p-ssrf", "Callback URL is logged")  # text changed: asked again, class dropped
    pack_classes.run(tmp_path, runner_factory=lambda: Fake(answer))
    assert "finding_class" not in (load_pack(tmp_path, "p-ssrf")["governance"] or {})


def test_a_prompt_bump_asks_again_only_where_an_earlier_answer_was_carved_up(tmp_path: Path, monkeypatch) -> None:
    llm.frozen_system(tmp_path, [{"id": "d", "title": "x", "label": "ssrf", "set": "dev"}])
    for pid, title in (("p-kept", "Callback URL enables SSRF"), ("p-carved", "Non-UTF-8 file crashes the loader"),
                       ("p-partial", "Callback URL fetched server-side")):
        write(tmp_path, pid, title)
    sha = {pid: pack_classes._row(load_pack(tmp_path, pid))["sha"] for pid in ("p-kept", "p-carved", "p-partial")}
    v1 = {  # entries written before versioning carry no "v": they are v1's
        "p-kept": {"sha": sha["p-kept"], "votes": dict.fromkeys(llm.MODELS, "ssrf"), "class": "ssrf"},
        "p-carved": {"sha": sha["p-carved"], "class": "",
                     "votes": {**dict.fromkeys(llm.MODELS, "unhandled_error"), llm.MODELS[0]: "logic_error"}},
        "p-partial": {"sha": sha["p-partial"], "votes": {llm.MODELS[0]: "ssrf"}},
    }
    pack_classes._save_cache(tmp_path, v1)
    monkeypatch.setattr(llm, "PROMPT_VERSION", "v9")
    monkeypatch.setattr(llm, "RECONSIDER", {"v9": frozenset({"unhandled_error", "logic_error"})})
    asked: list[str] = []

    def answer(stage, line):
        asked.append(line)
        return "undecodable_input" if "UTF-8" in line else "ssrf"

    rep = pack_classes.run(tmp_path, runner_factory=lambda: Fake(answer))
    assert rep["classified_now"] == 2 and not any("enables SSRF" in a for a in asked)
    cache = pack_classes._load_cache(tmp_path)
    assert cache["p-kept"] == v1["p-kept"] and cache["p-carved"]["v"] == cache["p-partial"]["v"] == "v9"
    got = {pid: load_pack(tmp_path, pid)["governance"]["finding_class"] for pid in sha}
    assert {pid: (g["id"], g["by"]) for pid, g in got.items()} == {
        "p-kept": ("ssrf", "consensus:cls-v1"), "p-carved": ("undecodable_input", "consensus:cls-v9"),
        "p-partial": ("ssrf", "consensus:cls-v9")}
    # a version that lists nothing to keep asks every pack again
    monkeypatch.setattr(llm, "PROMPT_VERSION", "v10")
    assert pack_classes.run(tmp_path, dry_run=True)["to_classify"] == 3


def test_the_v2_classes_and_their_title_rules() -> None:
    tax = fc.taxonomy()
    assert tax.get("undecodable_input").guard == "check" and tax.get("debug_print").guard == "ruff"
    assert tax.ids.index("undecodable_input") < tax.ids.index("unhandled_error")
    cases = {
        "Non-UTF-8 ignore file crashes the check": "undecodable_input",
        "UnicodeDecodeError from read_text is not caught": "undecodable_input",
        "Corrupt cache file with invalid UTF-8 crashes the bake": "undecodable_input",
        "UTF-8 BOM-prefixed manifests are rejected as invalid JSON": "undecodable_input",
        "Debug print statement present": "debug_print",
        "Non-JSON 2xx response raises an unhandled decode error": "unhandled_error",  # JSON, not text encoding
        "Lossy decode of non-UTF-8 filenames produces paths that don't exist": "",  # the opposite bug
        "Entity guard can be bypassed with a non-UTF-8 encoded sidecar": "",
    }
    assert {t: fc.classify(t, tax=tax).cls for t in cases} == cases


def test_no_frozen_prompt_skips(tmp_path: Path) -> None:
    assert "skipped" in pack_classes.run(tmp_path)


def test_a_prompt_bump_keeps_each_class_until_a_complete_new_consensus_replaces_it(tmp_path: Path, monkeypatch) -> None:
    """#650: after a bump that asks a pack again, the pack keeps its earlier consensus class while the new answers
    come in (a model that fails, a run cut short), and only a complete new consensus changes it."""
    llm.frozen_system(tmp_path, [{"id": "d", "title": "x", "label": "ssrf", "set": "dev"}])
    write(tmp_path, "p", "Non-UTF-8 file crashes the loader")
    sha = pack_classes._row(load_pack(tmp_path, "p"))["sha"]
    pack_classes._save_cache(tmp_path, {"p": {"sha": sha, "votes": dict.fromkeys(llm.MODELS, "path_traversal"),
                                              "class": "path_traversal", "v": "v8"}})
    pack_classes.run(tmp_path, runner_factory=lambda: Fake(lambda s, line: "path_traversal"))
    assert load_pack(tmp_path, "p")["governance"]["finding_class"]["id"] == "path_traversal"

    monkeypatch.setattr(llm, "PROMPT_VERSION", "v9")
    monkeypatch.setattr(llm, "RECONSIDER", {"v9": frozenset({"path_traversal"})})
    first = llm.MODELS[0]
    # only the first model answers this run: the pack keeps its v8 class
    pack_classes.run(tmp_path, runner_factory=lambda: Fake(
        lambda stage, line: "undecodable_input" if stage.endswith(first) else ""))
    got = load_pack(tmp_path, "p")["governance"]["finding_class"]
    assert (got["id"], got["by"]) == ("path_traversal", "consensus:cls-v8")
    assert pack_classes._load_cache(tmp_path)["p"]["kept"] == {"class": "path_traversal", "v": "v8"}
    # the rest answer: the complete v9 consensus replaces it
    pack_classes.run(tmp_path, runner_factory=lambda: Fake(lambda s, line: "undecodable_input"))
    got = load_pack(tmp_path, "p")["governance"]["finding_class"]
    assert (got["id"], got["by"]) == ("undecodable_input", "consensus:cls-v9")
    assert "kept" not in pack_classes._load_cache(tmp_path)["p"]


def test_a_pack_whose_cached_answers_are_gone_keeps_its_class_until_every_model_answers(tmp_path: Path) -> None:
    """pack-ai-code-auditor-846139ae71, pack-ai-code-auditor-b5ab1cc076: one failed request then removed the class."""
    llm.frozen_system(tmp_path, [{"id": "d", "title": "x", "label": "ssrf", "set": "dev"}])
    write(tmp_path, "p", "Callback URL enables SSRF")
    pack_classes.run(tmp_path, runner_factory=lambda: Fake(lambda s, line: "ssrf"))
    before = load_pack(tmp_path, "p")["governance"]["finding_class"]

    (llm.classes_dir(tmp_path) / pack_classes.CACHE).unlink()
    first = llm.MODELS[0]
    rep = pack_classes.run(tmp_path, runner_factory=lambda: Fake(lambda s, line: "ssrf" if s.endswith(first) else ""))
    assert rep["removed"] == 0 and load_pack(tmp_path, "p")["governance"]["finding_class"] == before

    # the others answer, and not alike: a complete answer decides, so the class goes
    pack_classes.run(tmp_path, runner_factory=lambda: Fake(lambda s, line: "injection"))
    assert "finding_class" not in load_pack(tmp_path, "p")["governance"]


@pytest.mark.parametrize("text", ['{"p": {"sha": "a", "vo', "[]", ""])
def test_an_unreadable_answer_file_stops_the_run_instead_of_paying_for_every_pack_again(tmp_path: Path, text) -> None:
    llm.frozen_system(tmp_path, [{"id": "d", "title": "x", "label": "ssrf", "set": "dev"}])
    write(tmp_path, "p", "Callback URL enables SSRF")
    cache = llm.classes_dir(tmp_path) / pack_classes.CACHE
    cache.write_text(text)
    Fake.calls = 0
    rep = pack_classes.run_quietly(tmp_path, runner_factory=lambda: Fake(lambda s, line: "ssrf"))
    assert pack_classes.CACHE in rep["error"] and "move it away" in rep["error"]
    assert Fake.calls == 0 and cache.read_text() == text


def test_saving_replaces_the_answer_file_and_never_cuts_the_old_one(tmp_path: Path) -> None:
    """pack-ai-code-auditor-7056cd81cc: the file was emptied before the new text went in, so a stop between lost it."""
    llm.frozen_system(tmp_path, [{"id": "d", "title": "x", "label": "ssrf", "set": "dev"}])
    write(tmp_path, "p", "Callback URL enables SSRF")
    pack_classes.run(tmp_path, runner_factory=lambda: Fake(lambda s, line: "ssrf"))
    cache = llm.classes_dir(tmp_path) / pack_classes.CACHE
    before, old = cache.read_text(), tmp_path / "old.json"
    old.hardlink_to(cache)  # the old file itself: a write in place would change it too
    write(tmp_path, "q", "Another URL enables SSRF")
    pack_classes.run(tmp_path, runner_factory=lambda: Fake(lambda s, line: "ssrf"))
    assert old.read_text() == before and set(json.loads(cache.read_text())) == {"p", "q"}


def test_changed_text_keeps_no_earlier_class(tmp_path: Path) -> None:
    assert pack_classes._kept({"sha": "a", "class": "ssrf"}, "b") is None
    assert pack_classes._kept({"sha": "a", "class": "ssrf"}, "a") == {"class": "ssrf", "v": "v1"}
    assert pack_classes._kept({"sha": "a", "kept": {"class": "ssrf", "v": "v3"}}, "a") == {"class": "ssrf", "v": "v3"}


def test_new_dev_rows_do_not_change_a_frozen_prompt(tmp_path: Path, monkeypatch) -> None:
    """Promoting a blind set makes the last one dev, where the examples come from (#724)."""
    old = [{"id": "d", "title": "Dev ssrf example", "label": "ssrf", "set": "dev"}]
    measured = llm.frozen_system(tmp_path, old)
    promoted = [*old, {"id": "e", "title": "Short", "label": "ssrf", "set": "dev"}]
    assert llm.frozen_system(tmp_path, promoted) == measured == llm.frozen_system(tmp_path)
    monkeypatch.setattr(llm, "_INSTRUCTIONS", llm._INSTRUCTIONS + " Changed.")  # a real prompt change still refreezes
    assert "Short" in llm.frozen_system(tmp_path, promoted)


def test_a_short_reply_keeps_the_paid_prefix_and_is_not_asked_again(tmp_path: Path, monkeypatch) -> None:
    """A model that returns fewer answers than packs sent still keeps the aligned prefix it was paid for.

    The packs past that prefix, and an empty answer in it, are asked again. The kept vote is not.
    """
    llm.frozen_system(tmp_path, [{"id": "d", "title": "x", "label": "ssrf", "set": "dev"}])
    for pid in ("p-a", "p-b", "p-c"):
        write(tmp_path, pid, f"Callback URL enables SSRF {pid}")
    truncating = llm.MODELS[0]

    def short(rows, model, output_dir, **kw):
        if kw.get("dry_run"):
            return {"est_usd": 0.01, "preds": None}
        if model == truncating:
            return {"cost_usd": 0.02, "preds": ["ssrf", ""]}  # two answers for three packs; the second failed
        return {"cost_usd": 0.02, "preds": ["ssrf"] * len(rows)}

    monkeypatch.setattr(llm, "classify_rows", short)
    pack_classes.run(tmp_path)
    # p-a's prefix vote completes the consensus, so the class is written. An empty answer and the pack past
    # the prefix are not cached, so they stay unclassified.
    assert load_pack(tmp_path, "p-a")["governance"]["finding_class"]["id"] == "ssrf"
    assert "finding_class" not in (load_pack(tmp_path, "p-b")["governance"] or {})
    assert "finding_class" not in (load_pack(tmp_path, "p-c")["governance"] or {})

    asked: list[tuple[str, list[str]]] = []

    def full(rows, model, output_dir, **kw):
        if kw.get("dry_run"):
            return {"est_usd": 0.01, "preds": None}
        asked.append((model, [r["id"] for r in rows]))
        return {"cost_usd": 0.01, "preds": ["ssrf"] * len(rows)}

    monkeypatch.setattr(llm, "classify_rows", full)
    pack_classes.run(tmp_path)
    assert asked == [(truncating, ["p-b", "p-c"])]


def test_scoring_one_set_keeps_the_other_sets_answers(tmp_path: Path) -> None:
    """Scoring a second set merges into the stored answers instead of replacing them, and consensus is
    resolved per row from what each model said about *that* row (#53)."""
    a = [{"id": "a1", "title": "Callback URL enables SSRF"}, {"id": "a2", "title": "A model misses this one"}]
    b = [{"id": "b1", "title": "SSRF via the importer"}, {"id": "b2", "title": "A model misses this one too"}]
    split = llm.MODELS[0]  # one model out of three disagrees on the second row of each set

    def score(rows: list[dict[str, str]]) -> None:
        # a1/b1 are a full consensus; a2/b2 are not, so only a per-row consensus tells them apart
        for m in llm.MODELS:
            llm.save_gold_preds(tmp_path, rows, m, ["ssrf", "injection" if m == split else "ssrf"])

    score(a)  # set 'a' is scored first, and is readable on its own
    predict = llm.consensus_predictor(tmp_path)
    assert (predict(a[0]), predict(a[1])) == ("ssrf", "")

    score(b)  # scoring set 'b' must not touch set 'a'
    predict = llm.consensus_predictor(tmp_path)
    assert (predict(a[0]), predict(a[1])) == ("ssrf", "")
    assert (predict(b[0]), predict(b[1])) == ("ssrf", "")
