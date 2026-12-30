"""The opsec deny-list and the eval gold set never get committed, under any name (INVARIANTS.md).

They live under ``~/.config/ai-code-auditor/`` and quote real findings and private names. This reads the copies on
the machine running it, like ``test_profile::test_the_checked_in_tree_names_no_profile_repo``: where they don't
exist (CI) there is nothing to leak and the test has nothing to compare.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = Path.home() / ".config" / "ai-code-auditor"
MIN_LINE = 24       # shorter lines (braces, common words) say nothing about where a file came from
SHARED_TO_FAIL = 3  # a tracked file holding this many private lines is a copy, or a quote of one
# One JSON or YAML field, or a bare value: `"path": "auditor/x.py",` says only which of this repo's files a finding was in
FIELD = re.compile(r'^(?:"?[\w.-]+"?\s*:\s*)?"?([^"\s]+?)"?,?$')


def _private_lines() -> dict[str, str]:
    """Each distinctive line of a private file -> the file it came from."""
    lines: dict[str, str] = {}
    if not PRIVATE.is_dir():
        return lines
    for f in sorted(PRIVATE.rglob("*")):
        if not f.is_file() or f.suffix not in {".txt", ".json", ".jsonl", ".yaml", ".yml"} or "agents" in f.parts:
            continue
        if f == PRIVATE / "limits" / "limits.yaml":  # starts as a copy of the tracked config/limits.yaml;
            continue  # test_limits::test_the_checked_in_spend_caps_are_the_code_defaults keeps the values out of it
        if f.stat().st_size > 20_000_000:
            continue
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if len(line) >= MIN_LINE and not line.startswith("#"):
                lines.setdefault(line, str(f.relative_to(PRIVATE)))
    return lines


def test_the_hosts_spend_caps_file_is_not_a_private_copy(tmp_path: Path, monkeypatch) -> None:
    """Its layout is config/limits.yaml's, so the lines left as they were are in both."""
    (tmp_path / "limits").mkdir()
    (tmp_path / "limits" / "limits.yaml").write_text((ROOT / "config" / "limits.yaml").read_text(encoding="utf-8"))
    others = {"gold.jsonl": 0, "limits/agent_caps.yaml": 1, "eval/limits.yaml": 2}  # every other file is still read
    (tmp_path / "eval").mkdir()
    for name, i in others.items():
        (tmp_path / name).write_text(f"a distinctive private line number {i}\n")
    monkeypatch.setitem(globals(), "PRIVATE", tmp_path)
    assert _private_lines() == {f"a distinctive private line number {i}": name for name, i in others.items()}


def _short_lists() -> dict[str, set[str]]:
    """Plain-text private lists whose lines are too short for ``_private_lines`` (the opsec deny-list)."""
    out = {}
    for f in sorted(PRIVATE.glob("*.txt")) if PRIVATE.is_dir() else []:
        terms = {ln.strip() for ln in f.read_text(encoding="utf-8", errors="replace").splitlines()
                 if ln.strip() and not ln.strip().startswith("#")}
        if len(terms) >= 2:
            out[f.name] = terms
    return out


DEMO_TAPE = ROOT / "demo" / "tape" / "tape.json"


def _public_by_gate(tape_path: Path = DEMO_TAPE) -> set[str]:
    """Lines of the hosted demo's tape, when it passes the opsec gate with this machine's deny-list: public text
    (findings in public repos) that a private file, such as the blind queue, may hold too. If the gate refuses
    the tape, or there is no deny-list to check it with, nothing is exempt."""
    import json

    from auditor.demo_tape import TapeError, check_public
    from wiki.public import load_denylist

    try:
        text = tape_path.read_text(encoding="utf-8")
        check_public(json.loads(text), load_denylist(), [])
    except (OSError, ValueError, TapeError):  # FileNotFoundError is an OSError: no deny-list, nothing exempt
        return set()
    return {ln.strip() for ln in text.splitlines()}


def _tracked() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ROOT,
                         capture_output=True, check=True).stdout
    return [ROOT / p for p in out.decode().split("\0") if p]


def _text(f: Path) -> str:
    """A tracked file's text in whatever encoding it was saved: a UTF-16 or Latin-1 copy is still a copy."""
    raw = f.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _names_a_tracked_file(line: str, tracked: set[str]) -> bool:
    """*line* is nothing but the path of a file this repo tracks (public already, so it can't say where a file came
    from): a suite-rules baseline and a private scan both list findings by path."""
    m = FIELD.match(line)
    return bool(m) and m.group(1) in tracked


def test_a_line_naming_only_a_tracked_file_is_not_private() -> None:
    tracked = {"auditor/evidence.py", "docker-compose.yml"}
    for line in ('"path": "auditor/evidence.py",', "file: docker-compose.yml", '"docker-compose.yml"'):
        assert _names_a_tracked_file(line, tracked), line
    for line in ('"path": "auditor/not_tracked.py",', '"title": "auditor/evidence.py leaks a token",',
                 '"path": "auditor/evidence.py", "line": 12'):
        assert not _names_a_tracked_file(line, tracked), line


def _copied_lines(text: str, private: dict[str, str]) -> set[str]:
    """The distinct private lines *text* holds: one line repeated is one line, not a copy."""
    return {ln.strip() for ln in text.splitlines() if ln.strip() in private}


def test_a_copy_is_counted_by_distinct_lines_in_any_encoding(tmp_path: Path) -> None:
    private = {f"a distinctive private line number {i}": "gold.jsonl" for i in range(3)}
    repeated = "\n".join(["a distinctive private line number 0"] * 5)
    assert len(_copied_lines(repeated, private)) == 1
    copy = "\n".join(private) + "\nnaïve\n"
    for enc in ("utf-16", "latin-1"):
        (tmp_path / enc).write_bytes(copy.encode(enc))
        assert len(_copied_lines(_text(tmp_path / enc), private)) == SHARED_TO_FAIL, enc


def _scannable(f: Path) -> bool:
    return f.is_file() and f.stat().st_size <= 5_000_000


def test_no_tracked_file_copies_the_deny_list_or_the_gold_set() -> None:
    public = _public_by_gate()
    files = _tracked()
    paths = {str(f.relative_to(ROOT)) for f in files}
    private = {ln: src for ln, src in _private_lines().items()
               if ln not in public and not _names_a_tracked_file(ln, paths)}
    copies = {}
    for f in files:
        if not _scannable(f):
            continue
        try:
            text = _text(f)
        except OSError:
            continue
        matched = _copied_lines(text, private)
        if len(matched) >= SHARED_TO_FAIL:
            copies[str(f.relative_to(ROOT))] = sorted({private[ln] for ln in matched})
    for f, terms in _short_lists().items():  # the deny-list: a few short terms, a copy holds them all
        for t in _tracked():
            if _scannable(t):
                try:
                    have = {ln.strip() for ln in _text(t).splitlines()}
                except OSError:
                    continue
                if terms <= have:
                    copies.setdefault(str(t.relative_to(ROOT)), []).append(f)
    assert not copies, f"tracked files quoting ~/.config/ai-code-auditor (move them out of git): {copies}"


def test_file_size_boundary_consistency(tmp_path: Path, monkeypatch) -> None:
    """A file of exactly 5,000,000 bytes is read by both checks in
    ``test_no_tracked_file_copies_the_deny_list_or_the_gold_set`` (``_scannable`` compares with ``<=``), and the file
    one byte past it is skipped. The checks only report what they scanned, so the names in their assertion are the
    witness: the boundary file is named, the file over the bound is not."""
    terms = [f"a distinctive private line number {i}" for i in range(SHARED_TO_FAIL)]
    body = "\n".join(terms) + "\n"
    boundary, over = tmp_path / "boundary.txt", tmp_path / "over.txt"
    boundary.write_text(body + "x" * (5_000_000 - len(body)))
    over.write_text(body + "x" * (5_000_001 - len(body)))
    assert (boundary.stat().st_size, over.stat().st_size) == (5_000_000, 5_000_001)

    assert _scannable(boundary) and not _scannable(over)  # exactly at the bound is in, one byte over is out

    # The two checks run over this file alone: git-tracked files, a deny-list and a gold set that exist only here.
    monkeypatch.setitem(globals(), "ROOT", tmp_path)
    monkeypatch.setitem(globals(), "_tracked", lambda: [boundary, over])
    monkeypatch.setitem(globals(), "_public_by_gate", lambda tape_path=DEMO_TAPE: set())
    monkeypatch.setitem(globals(), "PRIVATE", tmp_path / "no-such-private-dir")
    for name, patch in (("_private_lines", {term: "gold.jsonl" for term in terms}),
                        ("_short_lists", {"deny.txt": set(terms)})):
        monkeypatch.setitem(globals(), "_private_lines", dict)
        monkeypatch.setitem(globals(), "_short_lists", dict)
        monkeypatch.setitem(globals(), name, lambda patch=patch: patch)
        with pytest.raises(AssertionError) as err:
            test_no_tracked_file_copies_the_deny_list_or_the_gold_set()
        assert "boundary.txt" in str(err.value) and "over.txt" not in str(err.value), str(err.value)


def test_a_tape_the_gate_refuses_exempts_nothing(tmp_path: Path, monkeypatch) -> None:
    deny = tmp_path / "deny.txt"
    deny.write_text("gandalf\nsecretbox\n")
    monkeypatch.setenv("AI_AUDIT_OPSEC_DENYLIST", str(deny))
    tape = tmp_path / "tape.json"
    tape.write_text('{\n"title": "a finding in a public repo, long enough"\n}\n')
    assert '"title": "a finding in a public repo, long enough"' in _public_by_gate(tape)
    tape.write_text('{\n"title": "runs on the gandalf box, long enough"\n}\n')
    assert _public_by_gate(tape) == set()
    monkeypatch.setenv("AI_AUDIT_OPSEC_DENYLIST", str(tmp_path / "missing.txt"))
    assert _public_by_gate(tape) == set()
