"""Property tests for code that reads untrusted input (#527): paths and archives from a patch or a scanned repo,
pytest output from a patch's own tests, commit messages, diffs and model replies. Example tests pin the cases
someone thought of; these generate the rest.

Where there's a second implementation to compare against (``posixpath.normpath``, ``difflib``), the property is
agreement with it (a differential test). Elsewhere it's what must hold for any input: nothing lands outside the
root, the worst outcome wins whatever the order, a parse never raises."""
from __future__ import annotations

import io
import json
import os
import posixpath
import tarfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, assume, example, given, settings
from argus_cortex.fs import safe_join
from hypothesis import strategies as st

from auditor import evidence, trailers
from auditor.contracts import CodeUnit
from auditor.diff_parser import parse_diff
from auditor.llm_client import _parse_findings_json
from auditor.safe_paths import extract_tar, normalize_rel
from conductor.missions import extract_json_object

SEGMENTS = st.sampled_from(["a", "b", "c.py", ".", "..", "", "...", ".hidden"])
rel_paths = st.lists(SEGMENTS, min_size=0, max_size=6).map("/".join)
any_text = st.text(st.characters(codec="utf-8", exclude_categories=["Cs"]), max_size=400)
tmp_ok = settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)


# ── paths and archives ──────────────────────────────────────────────────────

@given(rel_paths)
def test_normalize_rel_agrees_with_normpath_and_never_climbs_out(path: str) -> None:
    want = posixpath.normpath(path) if path else "."
    if path.startswith("/") or want == ".." or want.startswith("../") or _climbs_midway(path):
        with pytest.raises(ValueError):
            normalize_rel(path)
        return
    got = normalize_rel(path)
    assert got == ("" if want == "." else want)
    assert ".." not in got.split("/") and not got.startswith("/")


def _climbs_midway(path: str) -> bool:
    depth = 0
    for seg in path.split("/"):
        depth += -1 if seg == ".." else 0 if seg in (".", "") else 1
        if depth < 0:
            return True
    return False


@given(st.one_of(rel_paths, rel_paths.map(lambda p: "/" + p)))
def test_normalize_rel_refuses_every_absolute_path(path: str) -> None:
    if path.startswith("/"):
        with pytest.raises(ValueError):
            normalize_rel(path)


@tmp_ok
@given(rel=st.lists(st.sampled_from(["a", "out", "link", "..", ".", "x"]), max_size=5).map("/".join))
def test_safe_join_never_returns_a_path_outside_its_root(tmp_path: Path, rel: str) -> None:
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True, exist_ok=True)
    (tmp_path / "outside").mkdir(exist_ok=True)
    if not (root / "link").is_symlink():
        (root / "link").symlink_to(tmp_path / "outside")  # a link out of the tree, as a patch could add
    try:
        got = safe_join(root, rel)
    except ValueError:
        return
    # is_relative_to is lexical: root/../x and root/link/x still start with the root, yet resolve outside it.
    assert got.resolve().is_relative_to(root.resolve())


MEMBER_NAMES = st.one_of(rel_paths.filter(bool), rel_paths.map(lambda p: "/" + p), st.just("../escape"))
members = st.lists(st.tuples(st.sampled_from(["file", "dir", "symlink", "hardlink"]), MEMBER_NAMES, MEMBER_NAMES),
                   min_size=1, max_size=6)


@tmp_ok
@given(members=members, drop_links=st.booleans())
# Found by this test (#527), so every run checks them: a link named "a/" judged from inside "a" and a hard link to
# an escaping symlink (CPython 3.13.5's data filter let both link out of dest), a hard link to a member the archive
# doesn't hold (tarfile's KeyError), a link to itself (RecursionError), and a looping link (3.12's resolve()).
@example(members=[("symlink", "a/", "..")], drop_links=False)
@example(members=[("symlink", "a/", "..")], drop_links=True)
@example(members=[("hardlink", "a", "b")], drop_links=False)
@example(members=[("symlink", ".", ".")], drop_links=False)
@example(members=[("symlink", "c.py", "c.py")], drop_links=False)
@example(members=[("symlink", "b/a", "../escape"), ("hardlink", "a", "b/a")], drop_links=False)
@example(members=[("symlink", "b/a", "../escape"), ("hardlink", "a", "b/a")], drop_links=True)
def test_extract_tar_writes_nothing_outside_its_destination(tmp_path: Path, members, drop_links: bool) -> None:
    sandbox = tmp_path / f"s{len(list(tmp_path.iterdir()))}"
    dest = sandbox / "dest"
    dest.mkdir(parents=True)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for kind, name, target in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = 1
                tar.addfile(info, io.BytesIO(b"x"))
                continue
            info.type = {"dir": tarfile.DIRTYPE, "symlink": tarfile.SYMTYPE, "hardlink": tarfile.LNKTYPE}[kind]
            info.linkname = target
            info.mode = 0o755  # TarInfo's default 0o644 makes a directory nobody can enter, so pytest can't clean up
            tar.addfile(info)
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tar:
        try:
            extract_tar(tar, dest, drop_escaping_links=drop_links)
        except (tarfile.TarError, OSError):
            pass  # refusing the archive is fine (and only as a TarError or OSError); writing outside dest isn't
    assert sorted(p.name for p in sandbox.iterdir()) == ["dest"]
    for dirpath, dirnames, filenames in os.walk(dest):
        for n in dirnames + filenames:
            p = Path(dirpath) / n
            # realpath, not resolve(): a link loop inside dest is harmless, and 3.12's resolve() raises on one
            assert Path(os.path.realpath(p)).is_relative_to(dest.resolve()), f"{p} leads out of the tree"


# ── pytest output (it decides evidence) ─────────────────────────────────────

RANK = {"SKIPPED": 0, "XFAIL": 0, "PASSED": 1, "XPASS": 1, "FAILED": 2, "ERROR": 3}
OUTCOME = {"SKIPPED": "skipped", "XFAIL": "skipped", "PASSED": "passed", "XPASS": "passed", "FAILED": "failed",
           "ERROR": "error"}
test_ids = st.sampled_from(["tests/test_a.py::test_x", "tests/test_a.py::test_y[1-2]", "t/test_b.py::C::test_z"])
summary = st.lists(st.tuples(st.sampled_from(sorted(RANK)), test_ids), max_size=12)


@given(summary, st.randoms(use_true_random=False), st.lists(any_text, max_size=3))
def test_the_worst_outcome_of_a_test_wins_whatever_the_order(lines, rnd, noise) -> None:
    want = {tid: OUTCOME[max((s for s, t in lines if t == tid), key=RANK.__getitem__)] for _, tid in lines}
    shuffled = [f"{s} {t}" for s, t in lines]
    rnd.shuffle(shuffled)
    text = "\n".join([*(n.replace("\n", " ") for n in noise), *shuffled])
    got = evidence.parse_pytest_outcomes(text)
    assert {t: got[t] for t in want} == want


@given(any_text)
def test_pytest_parsers_never_raise(text: str) -> None:
    evidence.parse_pytest_outcomes(text)
    evidence.parse_pytest_failure_messages(text)


# ── commit trailers (they attribute merges) ─────────────────────────────────

trailer_values = st.text(st.characters(codec="ascii", min_codepoint=33, max_codepoint=126), min_size=1, max_size=20)


@given(st.lists(st.tuples(st.sampled_from(trailers.KEYS), trailer_values), min_size=1, max_size=6))
def test_trailers_round_trip(pairs) -> None:
    message = "Subject line\n\nBody text: with a colon.\n\n" + "\n".join(f"{k}: {v}" for k, v in pairs)
    want: dict[str, list[str]] = {}
    for k, v in pairs:
        want.setdefault(k, []).append(v)
    assert trailers.parse(message) == want


@given(st.lists(st.tuples(st.sampled_from(trailers.KEYS), trailer_values), min_size=1, max_size=4),
       st.text(st.characters(codec="ascii", min_codepoint=33, max_codepoint=126), min_size=1, max_size=20)
       .filter(lambda s: ":" not in s))
def test_a_last_paragraph_with_a_non_trailer_line_has_no_trailers(pairs, prose: str) -> None:
    body = [f"{k}: {v}" for k, v in pairs]
    message = "Subject\n\n" + "\n".join([*body, prose])
    assert trailers.parse(message) == {}


@given(any_text)
def test_trailer_parsing_never_raises(text: str) -> None:
    trailers.parse(text)
    trailers.pack_ids(text)


# ── diffs ───────────────────────────────────────────────────────────────────

file_lines = st.lists(st.sampled_from(["a", "b", "c", "", "x = 1", "  indented"]), max_size=12)


@given(old=file_lines, new=file_lines, name=st.sampled_from(["f.py", "src/g.ts", "d/e/h.md"]))
# pack-ai-code-auditor-06cec8803e: the diff is built with explicit "\n" terminators, so the oracle must split it
# the same way. str.splitlines() also breaks on \v, \f, \x1c-\x1e, \x85, U+2028 and U+2029, and a fragment after
# such a break can start with "+" or "-": it counted as an extra body line, so the test failed over its own
# oracle rather than over parse_diff. These examples pin the characters (file_lines itself draws no such line).
@example(old=["x", "removed\x0b+extra"], new=["x"], name="f.py")
@example(old=["keep", "gone\x0c+tail"], new=["keep"], name="f.py")
@example(old=["keep"], new=["keep", "new\u2028-tail"], name="f.py")
def test_parse_diff_agrees_with_difflib(old: list[str], new: list[str], name: str) -> None:
    import difflib

    assume(old != new)
    text = "".join(difflib.unified_diff([line + "\n" for line in old], [line + "\n" for line in new],
                                        f"a/{name}", f"b/{name}"))
    files = parse_diff(text)
    assert [f.new_path for f in files] == [name]
    body = [line for line in text.split("\n") if not line.startswith(("---", "+++", "@@"))]
    assert sum(len(h.added_lines) for h in files[0].hunks) == sum(1 for line in body if line.startswith("+"))
    assert sum(len(h.removed_lines) for h in files[0].hunks) == sum(1 for line in body if line.startswith("-"))
    for h in files[0].hunks:
        assert all(h.new_start <= n < h.new_start + h.new_count for n in h.added_lines)


@given(any_text)
def test_parse_diff_never_raises(text: str) -> None:
    parse_diff(text)


# ── model replies ───────────────────────────────────────────────────────────

json_values = st.recursive(st.none() | st.booleans() | st.integers() | st.floats() | st.text(max_size=10),
                           lambda kids: st.lists(kids, max_size=4) | st.dictionaries(
                               st.sampled_from(["severity", "line", "title", "type", "x"]), kids, max_size=5),
                           max_leaves=15)
UNIT = CodeUnit(id="u", repo="r", file_path="f.py", symbol="s", kind="function", language="python",
                start_line=7, end_line=9)


@given(st.one_of(any_text, json_values.map(json.dumps)))
def test_a_model_reply_never_crashes_the_scan(raw: str) -> None:
    found = _parse_findings_json(raw, UNIT)
    assert found is None or all(f.severity in {"CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"} and f.line >= 0
                                for f in found)
    extract_json_object(raw, "result")
