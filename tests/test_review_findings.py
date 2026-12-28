"""auditor/review_findings.py: what each pre-merge review found, per head it examined (#1451). Information only."""
from __future__ import annotations

import json
from pathlib import Path

from auditor import review_findings as rf

A, B, C = "a" * 40, "b" * 40, "c" * 40
URL = "https://github.com/o/r/pull/7"
BUG = {"file": "pkg/m.py", "lines": "10-14", "severity": "HIGH", "status": "open", "what": "a page too many"}


def _record(out: Path, head: str, findings, **kw):
    return rf.record(out, repo="r", pr_url=URL, head=head, reviewer="claude-code:x", source="pack-loop",
                     findings=findings, **kw)


def test_each_review_is_kept_against_the_head_it_examined(tmp_path: Path) -> None:
    _record(tmp_path, A, [BUG, {**BUG, "file": "pkg/n.py", "status": "fixed"}], fix_head=B)
    _record(tmp_path, B, [])
    rf.record(tmp_path, repo="r", pr_url="https://github.com/o/r/pull/8", head=C, reviewer="x", source="fix-loop",
              findings=[BUG], marked=True)
    first, second = rf.history(tmp_path, "r", 7)
    assert (first["head"], first["fix_head"], second["head"], second["fix_head"]) == (A, B, B, "")
    assert [f["status"] for f in first["findings"]] == ["open", "fixed"] and second["findings"] == []
    assert first["marked"] is None and rf.history(tmp_path, "r", 8)[0]["marked"] is True
    assert rf.history(tmp_path, "other", 7) == []
    assert rf.path(tmp_path) == tmp_path / "pack_loop" / "review_findings.jsonl"


def test_a_review_whose_findings_cant_be_read_is_not_a_review_that_found_nothing(tmp_path: Path) -> None:
    for bad in (None, "three", [{**BUG, "severity": "BAD"}], [{**BUG, "status": "accepted"}], [BUG, "x"],
                [{**BUG, "file": ""}]):
        assert _record(tmp_path, A, bad)["findings"] is None
    assert _record(tmp_path, A, [])["findings"] == []
    assert "findings not given" in rf.render(rf.history(tmp_path, "r", 7)[:1])
    # nor does a last review with no findings to read say that nothing was raised again
    first, unread = _record(tmp_path / "b", A, [BUG]), _record(tmp_path / "b", B, None)
    text = rf.render([first, unread])
    assert "not known" in text and "nothing" not in text
    assert "nothing" in rf.render([first, _record(tmp_path / "b", B, [])])


def test_a_credential_in_a_findings_words_is_never_written(tmp_path: Path, monkeypatch) -> None:
    """The reviewer's words are stored prose: a key they quote is replaced before the row is written, and where the
    screen can't run the row says a review ran and keeps no findings."""
    from auditor import secret_screen

    key = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    row = _record(tmp_path, A, [{**BUG, "what": f"the log prints {key} on a retry"}])
    assert "<secret:" in row["findings"][0]["what"] and key not in rf.path(tmp_path).read_text(encoding="utf-8")

    def down(*_a, **_kw):
        raise secret_screen.ScreenUnavailable("no detector")

    monkeypatch.setattr(secret_screen, "redact", down)
    assert _record(tmp_path, B, [BUG])["findings"] is None


def test_a_row_needs_a_pr_and_a_commit_and_a_failed_write_never_raises(tmp_path: Path) -> None:
    assert _record(tmp_path, "", [BUG]) is None and _record(tmp_path, "abc", [BUG]) is None
    assert rf.record(tmp_path, repo="r", pr_url="u/1", head=A, reviewer="x", source="s", findings=[]) is None
    assert rf.record(None, repo="r", pr_url=URL, head=A, reviewer="x", source="s", findings=[]) is None
    assert not rf.path(tmp_path).exists()
    (tmp_path / "pack_loop").write_text("a file where the directory should be")
    assert _record(tmp_path, A, [BUG]) is None


def test_the_fix_loops_words_and_long_lists_are_kept_in_one_shape(tmp_path: Path) -> None:
    many = [{"file": f"f{i}.py", "severity": "low", "status": "left", "what": "x\ny\x00 " * 400}
            for i in range(rf.MAX_FINDINGS + 3)]
    row = _record(tmp_path, A, many)
    assert len(row["findings"]) == rf.MAX_FINDINGS and row["cut"] == 3  # counted, never dropped in silence
    f = row["findings"][0]
    assert (f["severity"], f["status"], f["lines"]) == ("LOW", "open", "") and len(f["what"]) <= rf.MAX_WHAT
    assert "\n" not in f["what"] and "\x00" not in f["what"]
    assert "+3 not kept" in rf.render([row])
    assert len(rf.path(tmp_path).read_text().splitlines()) == 1


def test_control_characters_above_0x1f_are_filtered_from_text(tmp_path: Path) -> None:
    raw = [{"file": "pkg/m\x7f.py", "severity": "HIGH", "status": "open",
            "what": "escape \x9b31m text \x7f and C1 \x80 \x9f control"}]
    row = rf.record(tmp_path, repo="r", pr_url=URL, head=A, reviewer="rev\x7fiewer",
                    source="pack\x9bloop", findings=raw)
    assert row is not None
    f = row["findings"][0]
    assert "\x7f" not in f["file"] and "\x7f" not in f["what"]
    assert "\x9b" not in f["what"] and "\x80" not in f["what"] and "\x9f" not in f["what"]
    assert f["file"] == "pkg/m .py"
    assert f["what"] == "escape 31m text and C1 control"
    assert row["reviewer"] == "rev iewer"
    assert row["source"] == "pack loop"
    assert "\x7f" not in rf.path(tmp_path).read_text(encoding="utf-8")
    assert "\x9b" not in rf.path(tmp_path).read_text(encoding="utf-8")


def test_a_sessions_findings_line_is_read_from_its_result() -> None:
    text = f"notes\nFINDINGS: [{json.dumps(BUG)}]\nRESULT: reviewed 1 findings"
    assert rf.parse(text) == [BUG]
    assert rf.parse("FINDINGS: []\nRESULT: reviewed") == []
    assert rf.parse("RESULT: reviewed 2 findings") is None and rf.parse("FINDINGS: [{\nRESULT: x") is None
    # nested too deep for the JSON reader, which raises RecursionError and not ValueError: still no failed session
    assert rf.parse("FINDINGS: " + "[" * 100_000 + "\nRESULT: reviewed") is None


def test_a_later_review_is_compared_with_what_an_earlier_head_drew(tmp_path: Path) -> None:
    _record(tmp_path, A, [BUG, {**BUG, "file": "pkg/n.py", "lines": ""},
                          {**BUG, "file": "pkg/o.py", "status": "not_real"},
                          {**BUG, "lines": "200", "status": "fixed"}])
    _record(tmp_path, B, [{**BUG, "lines": "14-20"}, {**BUG, "file": "pkg/n.py", "lines": "3"},
                          {**BUG, "file": "pkg/o.py"}])
    old, new = rf.history(tmp_path, "r", 7)
    got = rf.compare(old, new)
    # the same file and overlapping lines, or the same file when one side gives no lines; a finding judged not real
    # is not carried, and one at other lines of the file is not "again"
    assert [(f["file"], f["lines"], len(f["again"])) for f in got] == [
        ("pkg/m.py", "10-14", 1), ("pkg/n.py", "", 1), ("pkg/m.py", "200", 0)]
    text = rf.render([old, new])
    assert "again there" in text and "pkg/m.py:10-14" in text and "nothing" not in text
    assert rf.render([]) == "no review recorded"
    assert rf.compare(old, {"findings": None}) and not any(f["again"] for f in rf.compare(old, {"findings": None}))


def test_the_command_prints_a_prs_reviews(tmp_path: Path, capsys) -> None:
    _record(tmp_path, A, [BUG])
    assert rf.main(["--repo", "r", "--pr", "7", "--output-dir", str(tmp_path)]) == 0
    assert A[:12] in capsys.readouterr().out
    assert rf.main(["--repo", "r", "--pr", "7", "--output-dir", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["head"] == A
    # half of an escaped pair in a reviewer's JSON can't be encoded: kept as "?", so the row still prints
    half = rf.parse('FINDINGS: [{"file": "a\\ud83d.py", "severity": "LOW", "status": "open", "what": "x \\ud83d y"}]')
    row = _record(tmp_path, B, half)
    assert (row["findings"][0]["file"], row["findings"][0]["what"]) == ("a?.py", "x ? y")
    rf.render(rf.history(tmp_path, "r", 7)).encode("utf-8")


def test_nothing_that_decides_reads_the_review_record(tmp_path: Path) -> None:
    """Information only: the status, merge trust, decide and the merge route don't import it, so a row can't stand in
    for a review marker. The pack loop reads every ``.jsonl`` beside it for the PRs its runs opened, and takes none
    from a review's row."""
    from auditor import pack_loop

    root = Path(__file__).resolve().parents[1] / "auditor"
    readers = sorted(p.name for p in root.rglob("*.py")
                     if "review_findings" in p.read_text(encoding="utf-8") and p.name != "review_findings.py")
    assert readers == ["fix_loop.py", "pack_loop.py", "review_records.py"]
    looked: list[str] = []  # a PR the pass follows is looked up on the forge first
    assert _record(tmp_path, A, [BUG])
    assert pack_loop.ci_pass(tmp_path, binary="c", per_pack_usd=2, budget_left=lambda *_p: 0.0,
                             view=lambda url: looked.append(url) or {}) == [] and not looked


def test_a_falsy_field_is_kept_as_its_text_not_dropped(tmp_path: Path) -> None:
    """A reviewer's JSON can hold 0, 0.0 or False where a row keeps text: only None means "nothing was given", so
    those values are written as "0", "0.0" and "False" instead of being dropped to an empty string."""
    got = rf.shaped([{**BUG, "what": 0}, {**BUG, "file": "pkg/n.py", "what": False},
                     {**BUG, "file": "pkg/o.py", "what": None}])
    assert [f["what"] for f in got] == ["0", "False", ""]
    row = _record(tmp_path, A, [{**BUG, "what": 0.0}])
    assert row["findings"][0]["what"] == "0.0"


def test_a_status_spelled_in_another_case_is_read_as_the_same_status(tmp_path: Path) -> None:
    # the severity was always upper-cased before the lookup; the status must be normalised the same way, or one
    # "Open" discards the whole review
    raw = [{**BUG, "status": "Open"}, {**BUG, "file": "pkg/n.py", "status": " FIXED "},
           {**BUG, "file": "pkg/o.py", "status": "LEFT"}]
    assert [f["status"] for f in rf.shaped(raw)] == ["open", "fixed", "open"]
    assert _record(tmp_path, A, raw)["findings"] is not None
