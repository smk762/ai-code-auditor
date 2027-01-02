"""The judge check (#634): the eval judge scored apart on known-real and known-false findings."""
from __future__ import annotations

import ast
import dataclasses
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from auditor import judge_eval
from auditor.agent_pack import write_pack
from tests.test_agent_pack import _mk_pack

ROOT = Path(__file__).resolve().parents[1]
REASON = "Not a bug: the caller already checks the length before this runs, see line 12."


def _is_judge_eval_name(name: str) -> bool:
    """True for the package itself and for any parent or submodule path that names it."""
    return "judge_eval" in name.split(".")


def _imports_judge_eval(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(_is_judge_eval_name(alias.name) for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            if _is_judge_eval_name(node.module or "") or any(
                _is_judge_eval_name(alias.name) for alias in node.names
            ):
                return True
    return False


def _rows(real: dict[str, int], false: dict[str, int]) -> list[dict]:
    return ([{"set": "real", "verdict": v} for v, n in real.items() for _ in range(n)]
            + [{"set": "false", "verdict": v} for v, n in false.items() for _ in range(n)])


def test_a_judge_that_always_says_real_is_caught_by_the_false_set() -> None:
    """95% agreement on a set that is 95% real can still be a judge that never says false_positive."""
    res = judge_eval.score(_rows({"real": 40}, {"real": 40}))
    assert res["known_real"]["rate"] == 1.0
    assert res["known_false"]["rate"] == 0.0 and res["known_false"]["ci95"][1] < 0.1


def test_unclear_counts_as_wrong_and_a_failed_call_is_left_out() -> None:
    res = judge_eval.score(_rows({"real": 30, "unclear": 10, "": 5}, {"false_positive": 35}))
    r = res["known_real"]
    assert (r["n"], r["right"], r["failed"], r["rate"]) == (40, 30, 5, 0.75)
    assert r["verdicts"] == {"real": 30, "latent": 0, "false_positive": 0, "unclear": 10}


def test_unknown_verdicts_are_reported_in_the_breakdown() -> None:
    res = judge_eval.score(_rows({"real": 30, "typo": 2}, {"false_positive": 30}))
    real = res["known_real"]
    assert real["n"] == 32
    assert real["verdicts"]["unknown"] == 2
    assert sum(real["verdicts"].values()) == real["n"]


def test_below_the_minimum_a_set_is_insufficient_with_no_interval() -> None:
    res = judge_eval.score(_rows({"real": judge_eval.MIN_PER_SET - 1}, {"false_positive": judge_eval.MIN_PER_SET}))
    assert res["known_real"]["status"] == "insufficient"
    assert res["known_real"]["rate"] is None and res["known_real"]["ci95"] is None
    assert res["known_false"]["status"] == "measured"
    assert "insufficient" in judge_eval.markdown(res, "m")


def test_verdict_reads_f1_only_and_a_failed_judgement_is_empty() -> None:
    assert judge_eval.verdict({"findings": [{"id": "F1", "verdict": "false_positive"}]}) == "false_positive"
    assert judge_eval.verdict({"findings": [{"id": "F2", "verdict": "real"}]}) == ""
    assert judge_eval.verdict({"findings": [{"id": "F1", "verdict": "maybe"}]}) == ""
    assert judge_eval.verdict(None) == ""


def _git(cwd: Path, *args: str, when: str = "") -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    if when:
        env |= {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def _mirror(tmp_path: Path) -> tuple[Path, str, str]:
    m = tmp_path / "mirror"
    m.mkdir()
    _git(m, "init", "-q", "-b", "dev")
    (m / "a.py").write_text("x = 1\n")
    _git(m, "add", ".")
    _git(m, "commit", "-qm", "one", when="2026-12-01T00:00:00+00:00")
    first = _git(m, "rev-parse", "HEAD")
    (m / "a.py").write_text("x = 2\n")
    _git(m, "commit", "-qam", "two", when="2026-12-03T00:00:00+00:00")
    return m, first, _git(m, "rev-parse", "HEAD")


def _pack(out: Path, pid: str, mirror: Path, *, source: str = "llm", status: str = "wontfix",
          file: str = "a.py") -> None:
    p = _mk_pack(pid, repo="r", severity="MEDIUM", status=status)
    p = dataclasses.replace(p, repo={"name": "r", "path": str(mirror), "base_branch": "dev"},
                            location={**p.location, "file_path": str(mirror / file), "line": 1},
                            provenance={"source": source})
    write_pack(p, out)


def _feedback(out: Path, pid: str, *rows: tuple[str, str]) -> None:
    d = out / "pack_feedback"
    d.mkdir(exist_ok=True)
    (d / f"{pid}.jsonl").write_text("".join(
        json.dumps({"pack_id": pid, "category": c, "message": m, "at": "2026-12-02T00:00:00+00:00"}) + "\n"
        for c, m in rows))


def test_known_false_takes_llm_packs_last_called_false_at_dev_when_the_agent_said_so(tmp_path: Path) -> None:
    out = tmp_path / "out"
    m, first, _ = _mirror(tmp_path)
    _pack(out, "pack-r-good", m)
    _feedback(out, "pack-r-good", ("false_positive", REASON))
    _pack(out, "pack-r-semgrep", m, source="semgrep")
    _feedback(out, "pack-r-semgrep", ("false_positive", REASON))
    _pack(out, "pack-r-resolved", m, status="resolved")
    _feedback(out, "pack-r-resolved", ("false_positive", REASON))
    _pack(out, "pack-r-terse", m)
    _feedback(out, "pack-r-terse", ("false_positive", "wrong, fine"))
    _pack(out, "pack-r-changed", m)
    _feedback(out, "pack-r-changed", ("false_positive", REASON), ("other", "on second look it may be real after all"))
    _pack(out, "pack-r-readme", m, file="README.md")
    _feedback(out, "pack-r-readme", ("false_positive", REASON))

    got, skipped = judge_eval.known_false(out, {"r": m})
    assert [k.pack for k in got] == ["pack-r-good"]
    assert got[0].base_sha == first and got[0].rel_path == "a.py"  # the code the agent read, not today's
    assert skipped == {"resolved since": 1, "no reason given": 1, "not a scanned source file": 1}


def test_a_decision_hides_no_false_positive_unless_a_person_said_the_finding_is_real(tmp_path: Path) -> None:
    """``decided`` is the last word on a pack, not on whether its finding is real: one an agent relayed before answers
    were a person's own says nothing of that, and a person's "fix it" says it is."""
    out = tmp_path / "out"
    m, _, _ = _mirror(tmp_path)
    for pid in ("pack-r-relayed", "pack-r-fix"):
        _pack(out, pid, m)
        _feedback(out, pid, ("false_positive", REASON), ("decided", "the user: see the note in the issue"))
    log = out / "pack_feedback" / "pack-r-fix.jsonl"
    first, last = log.read_text().splitlines()
    log.write_text(first + "\n" + json.dumps({**json.loads(last), "by": "token", "answer": {"answer": "fix"}}) + "\n")
    got, skipped = judge_eval.known_false(out, {"r": m})
    assert [k.pack for k in got] == ["pack-r-relayed"] and skipped == {"a person said it is real since": 1}


def test_dev_at_never_falls_from_origin_to_a_local_head_of_another_history(tmp_path: Path) -> None:
    """pack-ai-code-auditor-663a6c67a4: an origin ref that exists but has no commit at or before *when* is not
    swapped for the local branch, whose history differs; the caller is told nothing by a silent switch."""
    m, _, second = _mirror(tmp_path)
    _git(m, "checkout", "-q", "--orphan", "later")  # another history: nothing in it predates *when*
    (m / "a.py").write_text("x = 3\n")
    _git(m, "add", "-A")
    _git(m, "commit", "-qm", "much later", when="2027-01-01T00:00:00+00:00")
    _git(m, "update-ref", "refs/remotes/origin/dev", "HEAD")  # origin/dev exists, but only after *when*
    _git(m, "checkout", "-q", "dev")
    assert judge_eval.dev_at(m, "dev", "2026-12-04T00:00:00+00:00") is None
    _git(m, "update-ref", "-d", "refs/remotes/origin/dev")  # absent at all: the local head may stand in for it
    assert judge_eval.dev_at(m, "dev", "2026-12-04T00:00:00+00:00") == second


def test_dev_at_refuses_an_option_shaped_branch_or_a_bad_time(tmp_path: Path) -> None:
    m, _, second = _mirror(tmp_path)
    assert judge_eval.dev_at(m, "dev", "2026-12-04T00:00:00+00:00") == second
    assert judge_eval.dev_at(m, "-dev", "2026-12-04T00:00:00+00:00") is None
    assert judge_eval.dev_at(m, "dev", "--all") is None


def _script(monkeypatch):
    spec = importlib.util.spec_from_file_location("judge_eval_script", ROOT / "scripts" / "judge_eval.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def test_dry_run_prints_the_price_and_calls_nothing(tmp_path: Path, monkeypatch, capsys) -> None:
    """Without --yes (or with --dry-run) the run stops after the price and no client is made."""
    from auditor.contracts import CodeUnit

    mod = _script(monkeypatch)
    unit = CodeUnit(id="u1", repo="r", file_path=str(tmp_path / "a.py"), language="python", symbol="f", kind="function",
                    start_line=1, end_line=2, raw_text="def f():\n    return 1\n", ast_features={})
    known = judge_eval.Known(pack="p1", repo="r", severity="MEDIUM", title="t", description="d", rel_path="a.py",
                             line=1, symbol="f", base_sha="0" * 40)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod.prompt_retention, "eligible", lambda *a, **k: [known])
    monkeypatch.setattr(mod.prompt_retention, "sample", lambda c, *a, **k: ([(x, unit) for x in c], {}))
    monkeypatch.setattr(mod.judge_eval, "known_false", lambda *a, **k: ([known], {}))
    monkeypatch.setattr(mod, "build_repo_briefing", lambda *a, **k: "")
    monkeypatch.setattr(mod, "resolve_repo_path", lambda r: tmp_path)

    def no_client(*a, **k):
        raise AssertionError("a model client was made")

    # Patch the exact factory name used by the script, rather than the SDK package: this
    # remains a real guard if the factory later binds Anthropic at import time.
    monkeypatch.setattr(mod, "anthropic_sdk_client", no_client)
    monkeypatch.setattr(mod, "load_ecosystem_config",
                        lambda: type("E", (), {"repos": [type("R", (), {"name": "r", "enabled": True})()]})())
    monkeypatch.delenv("AI_AUDIT_EVAL_SYNC", raising=False)
    prices = {}
    for argv in (["--dry-run"], [], ["--dry-run", "--yes"], ["--dry-run", "--sync"]):
        monkeypatch.setattr(sys, "argv", ["judge_eval.py", *argv])
        assert mod.main() == 0
        out = capsys.readouterr().out
        assert "rough cost $" in out
        prices[" ".join(argv)] = float(re.search(r"rough cost \$([0-9.]+)", out).group(1))
        assert ("sync, full price" if "--sync" in argv else "Message Batches, half price") in out
    # batched by default: priced at half the sync rate (each rounded to the cent printed)
    assert prices["--dry-run"] < prices["--dry-run --sync"] and abs(prices["--dry-run"] * 2 - prices["--dry-run --sync"]) <= 0.02


def test_a_run_sends_its_judge_calls_as_one_batch_at_half_price(tmp_path: Path, monkeypatch, capsys) -> None:
    """--yes without --sync: every case's judge call goes out in one Message Batch, recorded in the eval lane at the
    batch rate, and the verdicts are read as before."""
    import anthropic

    from auditor import spend_ledger
    from auditor.contracts import CodeUnit
    from tests.test_wiki import FakeClient

    mod = _script(monkeypatch)
    unit = CodeUnit(id="u1", repo="r", file_path=str(tmp_path / "a.py"), language="python", symbol="f", kind="function",
                    start_line=1, end_line=2, raw_text="def f():\n    return 1\n", ast_features={})
    known = judge_eval.Known(pack="p1", repo="r", severity="MEDIUM", title="t", description="d", rel_path="a.py",
                             line=1, symbol="f", base_sha="0" * 40)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod.prompt_retention, "eligible", lambda *a, **k: [known])
    monkeypatch.setattr(mod.prompt_retention, "sample", lambda c, *a, **k: ([(x, unit) for x in c], {}))
    monkeypatch.setattr(mod.judge_eval, "known_false", lambda *a, **k: ([known], {}))
    monkeypatch.setattr(mod, "build_repo_briefing", lambda *a, **k: "")
    monkeypatch.setattr(mod, "resolve_repo_path", lambda r: tmp_path)
    monkeypatch.setattr(mod, "load_ecosystem_config",
                        lambda: type("E", (), {"repos": [type("R", (), {"name": "r", "enabled": True})()]})())
    monkeypatch.delenv("AI_AUDIT_EVAL_SYNC", raising=False)
    answer = json.dumps({"findings": [{"id": "F1", "verdict": "real", "issue_key": "k", "true_severity": "MEDIUM"}],
                         "missed_issues": []})
    client = FakeClient(reply=lambda p: answer)
    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **k: client)
    monkeypatch.setattr(sys, "argv", ["judge_eval.py", "--yes"])
    assert mod.main() == 0
    [batch] = client.batches_created
    assert len(batch) == 2  # one known-real and one known-false case
    rows = spend_ledger.get_ledger().rows_since(0)
    assert len(rows) == 2 and all(r[1] == "eval" and r[6] == 1 for r in rows)
    [run] = list((tmp_path / "reports" / "judge_eval").iterdir())
    verdicts = [json.loads(ln)["verdict"] for ln in (run / "judgements.jsonl").read_text().splitlines()]
    assert verdicts == ["real", "real"]


def test_exclude_leaves_out_an_earlier_samples_packs(tmp_path: Path, monkeypatch, capsys) -> None:
    """A held-out run draws from neither pool's earlier cases."""
    mod = _script(monkeypatch)
    seen: dict[str, list[str]] = {}
    a = judge_eval.Known(pack="p-seen", repo="r", severity="MEDIUM", title="t", description="d", rel_path="a.py",
                         line=1, symbol="f", base_sha="0" * 40)
    b = dataclasses.replace(a, pack="p-new")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "load_ecosystem_config", lambda: type("E", (), {"repos": []})())
    monkeypatch.setattr(mod.prompt_retention, "eligible", lambda *a_, **k: [a, b])
    monkeypatch.setattr(mod.judge_eval, "known_false", lambda *a_, **k: ([a, b], {}))

    def sample(c, *a_, **k):
        seen.setdefault("calls", []).append([x.pack for x in c])
        return [], {}

    monkeypatch.setattr(mod.prompt_retention, "sample", sample)
    prior = tmp_path / "sample.json"
    prior.write_text(json.dumps([{"set": "real", "pack": "p-seen"}]))
    monkeypatch.setattr(sys, "argv", ["judge_eval.py", "--dry-run", "--exclude", str(prior)])
    assert mod.main() == 1  # nothing sampled by the fake; what matters is what it was offered
    assert seen["calls"] == [["p-new"], ["p-new"]]


def test_a_replay_with_exclude_is_refused_not_judged_with_the_held_out_packs(tmp_path: Path, monkeypatch) -> None:
    """A replay takes its cases as recorded, so a held-out set passed with it would be judged all the same."""
    import pytest

    mod = _script(monkeypatch)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "load_ecosystem_config", lambda: type("E", (), {"repos": []})())
    replayed: list[Path] = []
    monkeypatch.setattr(mod, "replay", lambda sample, mirrors: replayed.append(sample) or ([], []))
    sample = tmp_path / "sample.json"
    sample.write_text(json.dumps([{"set": "real", "pack": "p-held-out"}]))
    monkeypatch.setattr(sys, "argv", ["judge_eval.py", "--dry-run", "--replay", str(sample), "--exclude", str(sample)])
    with pytest.raises(SystemExit, match="--exclude would hold nothing out"):
        mod.main()
    assert replayed == []


def test_nothing_that_resolves_closes_or_measures_packs_reads_it() -> None:
    root = ROOT / "auditor"
    # Docstring in secret_screen.py names judge_eval as a caller that screens prompts; no other auditor module may reference it.
    allowed = {"secret_screen"}
    for path in sorted(root.rglob("*.py")):
        if path.stem in allowed:
            continue
        assert not _imports_judge_eval(path), f"{path} reads the judge check: it is a report, never evidence"


def test_judge_eval_guard_scans_nested_modules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    nested = tmp_path / "auditor" / "packs"
    nested.mkdir(parents=True)
    (nested / "text_only.py").write_text('note = "judge_eval"\n', encoding="utf-8")
    (nested / "bad.py").write_text("import judge_eval\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)

    with pytest.raises(AssertionError, match="bad.py"):
        test_nothing_that_resolves_closes_or_measures_packs_reads_it()


def test_submodule_imports_of_judge_eval_are_detected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """import judge_eval.metrics and from judge_eval.metrics import X still read the judge check."""
    nested = tmp_path / "auditor"
    nested.mkdir()
    (nested / "text_only.py").write_text('note = "import judge_eval.metrics"\n', encoding="utf-8")
    sources = {
        "import_sub.py": "import judge_eval.metrics\n",
        "from_sub.py": "from judge_eval.metrics import score\n",
        "import_nested.py": "import pkg.judge_eval.metrics\n",
        "from_nested.py": "from pkg.judge_eval.metrics import score\n",
    }
    for name, src in sources.items():
        (nested / name).write_text(src, encoding="utf-8")
        assert _imports_judge_eval(nested / name), name
    assert not _imports_judge_eval(nested / "text_only.py")

    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    with pytest.raises(AssertionError, match="from_nested.py"):
        test_nothing_that_resolves_closes_or_measures_packs_reads_it()


def test_latent_is_never_a_free_answer_on_either_set() -> None:
    """A judge that always says latent scores zero on both sets: only a person's label can make it right."""
    res = judge_eval.score(_rows({"latent": 40}, {"latent": 40}))
    assert res["known_real"]["rate"] == 0.0 and res["known_false"]["rate"] == 0.0
    assert res["known_real"]["verdicts"]["latent"] == 40


CHECKLIST = """# Label these

## 1. r: one
`pack-r-a` · MEDIUM
-> label: latent
-> repro tests the finding? (yes / no / partly): no

## 2. r: two
`pack-r-b` · MEDIUM
-> label: **Real**
-> repro tests the finding? (yes / no / partly): yes

## 3. r: three
`pack-r-c` · MEDIUM
-> label:
-> repro tests the finding? (yes / no / partly):

## 4. r: four
`pack-r-d` · MEDIUM
-> label: maybe
"""


def test_a_persons_checklist_is_read_and_blank_or_unknown_labels_are_left_out() -> None:
    labels = judge_eval.labels_from_checklist(CHECKLIST)
    assert labels == {"pack-r-a": {"label": "latent", "repro": "no"}, "pack-r-b": {"label": "real", "repro": "yes"}}


def test_a_blank_answer_does_not_take_the_next_lines_first_word() -> None:
    blank_label = "## 1. real\n\n`pack-r-a`\n\n-> label:\nreal callers never reach it, I think\n"
    blank_repro = "## 2. real\n\n`pack-r-b`\n\n-> label: latent\n-> repro tests the finding? (yes/no):\nno idea yet\n"
    assert judge_eval.labels_from_checklist(blank_label + "\n" + blank_repro) == {
        "pack-r-b": {"label": "latent", "repro": ""}}


def test_a_label_outside_verdicts_is_left_out_of_the_score() -> None:
    rows = [{"pack": "p", "verdict": "real"}, {"pack": "q", "verdict": "real"}]
    try:
        out = judge_eval.by_label(rows, {"p": {"label": "unsure"}, "q": {"label": "real"}})
    except KeyError:
        pytest.fail("an unknown label aborted the score")
    assert out["n"] == 1 and out["per_label"]["real"]["right"] == 1
    assert "unsure" not in out["per_label"]


def test_labelled_cases_are_scored_against_the_person_with_a_confusion_matrix() -> None:
    labels = judge_eval.labels_from_checklist(CHECKLIST)
    rows = [{"set": "real", "pack": "pack-r-a", "verdict": "latent"},
            {"set": "real", "pack": "pack-r-b", "verdict": "false_positive"},
            {"set": "real", "pack": "pack-r-c", "verdict": "real"},  # unlabelled: not in the person's score
            {"set": "real", "pack": "pack-r-b", "verdict": ""}]  # a failed call is no verdict
    person = judge_eval.score(rows, labels)["person"]
    assert (person["n"], person["agreement"]) == (2, 0.5)
    assert person["per_label"]["latent"]["right"] == 1
    assert person["per_label"]["real"] == {"n": 1, "right": 0, "failed": 1,
                                          "verdicts": {"real": 0, "latent": 0, "false_positive": 1, "unclear": 0}}
    assert "Against a person's labels (2 cases)" in judge_eval.markdown(judge_eval.score(rows, labels), "m")


def test_rescore_reads_an_earlier_run_and_calls_no_model(tmp_path: Path, monkeypatch, capsys) -> None:
    import anthropic

    mod = _script(monkeypatch)
    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **k: (_ for _ in ()).throw(AssertionError("a client")))
    run = tmp_path / "run"
    run.mkdir()
    (run / "judgements.jsonl").write_text(json.dumps({"set": "real", "pack": "pack-r-a", "verdict": "latent"}) + "\n")
    checklist = tmp_path / "LABEL_THESE.md"
    checklist.write_text(CHECKLIST)
    monkeypatch.setattr(sys, "argv", ["judge_eval.py", "--rescore", str(run), "--labels", str(checklist)])
    assert mod.main() == 0
    assert json.loads((run / "result_labelled.json").read_text())["person"]["agreement"] == 1.0


def test_a_replay_judges_the_same_cases_and_stops_when_one_no_longer_cuts_the_same(tmp_path, monkeypatch) -> None:
    """The packs change through the day, and a seed's draw with them; a comparison with a person's labels needs
    the very cases they labelled."""
    from types import SimpleNamespace

    import pytest

    from auditor import prompt_retention

    script = _script(monkeypatch)
    k = prompt_retention.Known(pack="pack-r-1", repo="r", severity="HIGH", title="t", description="d", rel_path="a.py",
                               line=1, symbol="f", base_sha="abc")
    sample = tmp_path / "sample.json"
    sample.write_text(json.dumps([{"set": "real", **dataclasses.asdict(k), "unit": "r:a.py:f"},
                                   {"set": "false", **dataclasses.asdict(k), "pack": "pack-r-2", "unit": "r:a.py:f"}]))
    monkeypatch.setattr(prompt_retention, "cut_unit", lambda known, mirror: (SimpleNamespace(id="r:a.py:f"), ""))
    real, false = script.replay(sample, {"r": tmp_path})
    assert [x.pack for x, _ in real] == ["pack-r-1"] and [x.pack for x, _ in false] == ["pack-r-2"]

    monkeypatch.setattr(prompt_retention, "cut_unit", lambda known, mirror: (SimpleNamespace(id="r:a.py:g"), ""))
    with pytest.raises(SystemExit, match="no longer cuts"):
        script.replay(sample, {"r": tmp_path})
    with pytest.raises(SystemExit, match="no mirror"):
        script.replay(sample, {})


@pytest.mark.parametrize("stage", ["call", "ground"])
def test_one_failed_mirror_case_keeps_the_paid_replies_of_the_others(tmp_path: Path, monkeypatch, stage: str) -> None:
    import anthropic

    from auditor.contracts import CodeUnit

    mod = _script(monkeypatch)
    unit = CodeUnit(id="u1", repo="r", file_path=str(tmp_path / "a.py"), language="python", symbol="f", kind="function",
                    start_line=1, end_line=2, raw_text="def f():\n    return 1\n", ast_features={})
    known = judge_eval.Known(pack="p1", repo="r", severity="MEDIUM", title="t", description="d", rel_path="a.py",
                             line=1, symbol="f", base_sha="0" * 40)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod.prompt_retention, "eligible", lambda *a, **k: [known])
    monkeypatch.setattr(mod.prompt_retention, "sample", lambda c, *a, **k: ([(x, unit) for x in c], {}))
    monkeypatch.setattr(mod.judge_eval, "known_false", lambda *a, **k: ([known], {}))
    monkeypatch.setattr(mod, "build_repo_briefing", lambda *a, **k: "")
    monkeypatch.setattr(mod, "resolve_repo_path", lambda r: tmp_path)
    monkeypatch.setattr(mod, "load_ecosystem_config",
                        lambda: type("E", (), {"repos": [type("R", (), {"name": "r", "enabled": True})()]})())
    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **k: None)
    me = mod._model_eval()
    monkeypatch.setattr(mod, "_model_eval", lambda: me)
    monkeypatch.setattr(me, "suite_reader", lambda *a, **k: None)
    calls: list[int] = []

    def reply(*a, **k):
        calls.append(1)
        if stage == "call" and len(calls) == 1:
            raise OSError("git timed out")
        return {"text": json.dumps({"findings": [{"id": "F1", "verdict": "real"}]}), "cost": 0.5}

    grounded: list[int] = []

    def ground(j, reader):
        grounded.append(1)
        if stage == "ground" and len(grounded) == 1:
            raise OSError("git timed out")
        return j

    monkeypatch.setattr(me, "call_with_mirror", reply)
    monkeypatch.setattr(me, "ground", ground)
    monkeypatch.setattr(sys, "argv", ["judge_eval.py", "--yes", "--mirror", "--concurrency", "1"])
    assert mod.main() == 0
    [run] = list((tmp_path / "reports" / "judge_eval").iterdir())
    rows = [json.loads(ln) for ln in (run / "judgements.jsonl").read_text().splitlines()]
    assert [r["verdict"] for r in rows] == ["", "real"]
    assert "git timed out" in rows[0]["error"] and rows[1]["cost"] == 0.5
    assert rows[0]["cost"] == (0.5 if stage == "ground" else None)  # what was paid is still counted


def test_resume_rebuilds_cases_from_sample_json_even_when_packs_changed(tmp_path: Path, monkeypatch) -> None:
    """Packs change while a 24 h Message Batch runs; --resume reloads the run's sample.json instead of re-drawing."""
    from types import SimpleNamespace

    import anthropic

    from auditor.agent_pack import index_path
    from tests.test_wiki import FakeClient

    mod = _script(monkeypatch)
    m = tmp_path / "mirror"
    m.mkdir()
    _git(m, "init", "-q", "-b", "dev")
    (m / "a.py").write_text("def f():\n    return 1\n")
    (m / "b.py").write_text("def g():\n    return 2\n")
    _git(m, "add", ".")
    _git(m, "commit", "-qm", "one", when="2026-12-01T00:00:00+00:00")
    sha = _git(m, "rev-parse", "HEAD")

    packs = tmp_path / "reports"

    def set_real(pid: str, file: str, title: str) -> None:
        p = _mk_pack(pid, repo="r", severity="MEDIUM", status="resolved")
        p = dataclasses.replace(p, repo={"name": "r", "path": str(m), "base_branch": "dev"},
                                location={**p.location, "file_path": str(m / file), "line": 1, "evidence": ""},
                                narrative={**p.narrative, "title": title},
                                verification={"evidence": {"kind": "repro", "base_sha": sha}})
        write_pack(p, packs, preserve_status=False)
        idx = index_path(packs)
        idx.parent.mkdir(parents=True, exist_ok=True)
        idx.write_text(json.dumps({"packs": [{"id": pid, "status": "resolved", "severity": "MEDIUM",
                                              "repo": "r", "title": title}]}), encoding="utf-8")

    def set_false(pid: str, file: str, title: str, *, status: str = "wontfix") -> None:
        p = _mk_pack(pid, repo="r", severity="MEDIUM", status=status)
        p = dataclasses.replace(p, repo={"name": "r", "path": str(m), "base_branch": "dev"},
                                location={**p.location, "file_path": str(m / file), "line": 1, "evidence": ""},
                                narrative={**p.narrative, "title": title},
                                provenance={"source": "llm"})
        write_pack(p, packs, preserve_status=False)
        _feedback(packs, pid, ("false_positive", REASON))

    set_real("pack-r-real-1", "a.py", "title-real-1")
    set_false("pack-r-false-1", "a.py", "title-false-1")

    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "build_repo_briefing", lambda *a, **k: "")
    monkeypatch.setattr(mod, "resolve_repo_path", lambda r: m)
    monkeypatch.setattr(mod, "load_ecosystem_config",
                        lambda: type("E", (), {"repos": [type("R", (), {"name": "r", "enabled": True})()]})())
    monkeypatch.delenv("AI_AUDIT_OUTPUT_DIR", raising=False)
    monkeypatch.delenv("AI_AUDIT_EVAL_SYNC", raising=False)

    def reply(params: dict) -> str:
        prompt = json.dumps(params)
        v = "real" if "title-real-1" in prompt else ("false_positive" if "title-false-1" in prompt else "unclear")
        return json.dumps({"findings": [{"id": "F1", "verdict": v, "issue_key": "k", "true_severity": "MEDIUM"}],
                           "missed_issues": []})

    client = FakeClient(reply=reply)
    ended = client.messages.batches.retrieve
    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **k: client)

    orig_me = mod._model_eval
    me1 = orig_me()
    me1.BATCH_MAX_WAIT_S = 0
    monkeypatch.setattr(mod, "_model_eval", lambda: me1)
    client.messages.batches.retrieve = lambda bid: SimpleNamespace(processing_status="in_progress",
                                                                   request_counts=SimpleNamespace(processing=2))
    monkeypatch.setattr(sys, "argv", ["judge_eval.py", "--n-real", "1", "--n-false", "1", "--yes"])
    assert mod.main() == 3  # stopped waiting on the batch
    assert len(client.batches_created) == 1
    [run] = list((tmp_path / "reports" / "judge_eval").iterdir())
    first_sample = json.loads((run / "sample.json").read_text(encoding="utf-8"))
    assert [r["pack"] for r in first_sample] == ["pack-r-real-1", "pack-r-false-1"]

    # Packs change while the batch runs: a fresh draw would now pick pack-r-real-2 and pack-r-false-2.
    set_real("pack-r-real-2", "b.py", "title-real-2")
    set_false("pack-r-false-1", "a.py", "title-false-1", status="resolved")
    set_false("pack-r-false-2", "b.py", "title-false-2")

    monkeypatch.setattr(mod, "_model_eval", orig_me)
    client.messages.batches.retrieve = ended
    monkeypatch.setattr(sys, "argv", ["judge_eval.py", "--n-real", "1", "--n-false", "1", "--yes",
                                      "--resume", str(run)])
    assert mod.main() == 0
    assert len(client.batches_created) == 1  # harvested the paid batch, never sent a second
    assert json.loads((run / "sample.json").read_text(encoding="utf-8")) == first_sample
    judgements = [json.loads(ln) for ln in (run / "judgements.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(r["pack"], r["set"], r["verdict"]) for r in judgements] == [
        ("pack-r-real-1", "real", "real"),
        ("pack-r-false-1", "false", "false_positive"),
    ]
    res = json.loads((run / "result.json").read_text(encoding="utf-8"))
    assert res["known_real"]["right"] == 1 and res["known_false"]["right"] == 1

    (run / "sample.json").unlink()
    assert mod.main() == 2  # ResumeRefused when sample.json is missing


def test_resume_keeps_the_recorded_sample_instead_of_rewriting_it(tmp_path: Path, monkeypatch, capsys) -> None:
    """--resume re-judges the recorded cases and leaves sample.json as the interrupted run wrote it.

    A freshly built case list drops fields the record kept and is formatted differently. Rewriting the file
    (or refusing because the text differs) breaks the resume contract: the recorded sample is the source of
    truth. A replay whose case ids are not those rows is refused, and still does not replace the file.
    """
    from auditor.contracts import CodeUnit

    mod = _script(monkeypatch)
    unit = CodeUnit(id="r:a.py:f", repo="r", file_path=str(tmp_path / "a.py"), language="python", symbol="f",
                    kind="function", start_line=1, end_line=2, raw_text="def f():\n    return 1\n", ast_features={})
    known = judge_eval.Known(pack="pack-r-1", repo="r", severity="MEDIUM", title="t", description="d",
                              rel_path="a.py", line=1, symbol="f", base_sha="abc")
    me = mod._model_eval()
    run_args = {"n_real": 40, "n_false": 40, "seed": 42, "mirror": False, "exclude": [], "packs_dir": ""}
    run = me.open_run(tmp_path / "reports" / "judge_eval", "je", "", run_args)
    recorded = [{"set": "real", **dataclasses.asdict(known), "unit": unit.id,
                 "note": "kept from the interrupted run"}]
    original = json.dumps(recorded)  # compact, and a field sample_rows does not emit
    sample_path = run / "sample.json"
    sample_path.write_text(original, encoding="utf-8")

    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "build_repo_briefing", lambda *a, **k: "")
    monkeypatch.setattr(mod, "resolve_repo_path", lambda r: tmp_path)
    monkeypatch.setattr(mod, "load_ecosystem_config",
                        lambda: type("E", (), {"repos": [type("R", (), {"name": "r", "enabled": True})()]})())
    monkeypatch.setattr(mod.prompt_retention, "cut_unit", lambda known, mirror: (unit, ""))
    monkeypatch.delenv("AI_AUDIT_EVAL_SYNC", raising=False)
    monkeypatch.delenv("AI_AUDIT_OUTPUT_DIR", raising=False)

    class _LLM:
        def __init__(self, *a, **k):
            pass

        def build_prompt(self, *a, **k):
            return "context"

    monkeypatch.setattr(mod, "LLMClient", _LLM)
    monkeypatch.setattr(sys, "argv", ["judge_eval.py", "--dry-run", "--resume", str(run)])
    assert mod.main() == 0
    assert sample_path.read_text(encoding="utf-8") == original

    other = tmp_path / "other-sample.json"
    other.write_text(json.dumps([{"set": "real", **dataclasses.asdict(dataclasses.replace(known, pack="pack-other")),
                                  "unit": unit.id}]), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["judge_eval.py", "--dry-run", "--resume", str(run), "--replay", str(other)])
    assert mod.main() == 2
    assert "do not match" in capsys.readouterr().err
    assert sample_path.read_text(encoding="utf-8") == original


def test_resume_refuses_a_sample_case_that_cannot_be_named(tmp_path: Path, monkeypatch, capsys) -> None:
    """--resume loads sample.json and names each case by set, pack and unit.

    A row missing one of those, or holding a non-string, used to become (None, None, None), so two
    unnamed samples compared equal and a resumed run could skip cases it had not judged. Replay still
    builds a case whose pack is null (Known does not check types); the refusal is _case_ids.
    """
    from auditor.contracts import CodeUnit

    mod = _script(monkeypatch)
    unit = CodeUnit(id="r:a.py:f", repo="r", file_path=str(tmp_path / "a.py"), language="python", symbol="f",
                    kind="function", start_line=1, end_line=2, raw_text="def f():\n    return 1\n", ast_features={})
    known = judge_eval.Known(pack="pack-r-1", repo="r", severity="MEDIUM", title="t", description="d",
                              rel_path="a.py", line=1, symbol="f", base_sha="abc")
    me = mod._model_eval()
    run_args = {"n_real": 40, "n_false": 40, "seed": 42, "mirror": False, "exclude": [], "packs_dir": ""}
    run = me.open_run(tmp_path / "reports" / "judge_eval", "je", "", run_args)
    row = {"set": "real", **dataclasses.asdict(known), "unit": unit.id, "pack": None}
    original = json.dumps([row])
    sample_path = run / "sample.json"
    sample_path.write_text(original, encoding="utf-8")

    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "build_repo_briefing", lambda *a, **k: "")
    monkeypatch.setattr(mod, "resolve_repo_path", lambda r: tmp_path)
    monkeypatch.setattr(mod, "load_ecosystem_config",
                        lambda: type("E", (), {"repos": [type("R", (), {"name": "r", "enabled": True})()]})())
    monkeypatch.setattr(mod.prompt_retention, "cut_unit", lambda known, mirror: (unit, ""))
    monkeypatch.delenv("AI_AUDIT_EVAL_SYNC", raising=False)
    monkeypatch.delenv("AI_AUDIT_OUTPUT_DIR", raising=False)

    class _LLM:
        def __init__(self, *a, **k):
            pass

        def build_prompt(self, *a, **k):
            return "context"

    monkeypatch.setattr(mod, "LLMClient", _LLM)
    monkeypatch.setattr(sys, "argv", ["judge_eval.py", "--dry-run", "--resume", str(run)])
    assert mod.main() == 2
    assert "not a case list" in capsys.readouterr().err
    assert sample_path.read_text(encoding="utf-8") == original

    with pytest.raises(ValueError, match="set, pack and unit"):
        mod._case_ids([{"pack": "p", "unit": "u"}])
    with pytest.raises(ValueError, match="set, pack and unit"):
        mod._case_ids([{"set": "real", "unit": "u"}])
    with pytest.raises(ValueError, match="set, pack and unit"):
        mod._case_ids([{"set": "real", "pack": "p"}])
    with pytest.raises(ValueError, match="set, pack and unit"):
        mod._case_ids([{"set": 1, "pack": "p", "unit": "u"}])
    with pytest.raises(ValueError, match="set, pack and unit"):
        mod._case_ids([{"set": "real", "pack": ["p"], "unit": "u"}])
    with pytest.raises(ValueError, match="set, pack and unit"):
        mod._case_ids([{"set": "real", "pack": "p", "unit": None}])
    assert mod._case_ids([{"set": "real", "pack": "p", "unit": "u"}]) == [("real", "p", "u")]
    with pytest.raises(ValueError, match="not an object"):
        mod._case_ids(["not-a-case"])
