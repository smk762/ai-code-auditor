"""Path-traversal class guard (``pack-class-path-traversal``, CWE-22).

An archive is unpacked only through :func:`auditor.safe_paths.extract_tar` (tarfile's ``data`` filter
on every member: no absolute names, no ``..`` out of the root, no links out of it). Any other
``.extract(...)``, ``.extractall(...)`` or ``unpack_archive(...)`` call is a hit, reported as ``S202`` so one reasoned
``# noqa: S202 <why>`` waives it here and in ruff. CI also runs ruff ``S202`` (``lint.yml``), the
static rule recorded on the class pack; it only sees an ``extractall`` without ``filter="data"``,
so this test is the stricter half.

Joins of a path from data are the other half (#771). Their rules are argus-ci's (``JOIN_RULES``), run over this
repo by the suite-rules workflow, never copied here. This file holds the repo's side: the baseline was written
with every one of them and grandfathers no hit, so a new unchecked join fails CI. The class pack records them as
``suite:`` rules, so the proof, the seeded eval and child closure run the same rules.

Baseline: none. Every call site in the repo was moved to the helper when the guard landed, so the
repo test allows no hit outside ``auditor/safe_paths.py``.

It fires on ``fixtures/path_traversal_guard/unguarded.py``, stays quiet on ``guarded.py``, and the
helpers refuse the escapes they exist for.
"""
from __future__ import annotations

import ast
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from auditor.safe_paths import extract_tar, normalize_rel, tree_file
from tests import repo_files as tree

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "path_traversal_guard"
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "fixtures", "build", "dist",
             ".claude", "reports", "alembic"}
MIN_REASON = 10
_CALLS = {"extractall", "unpack_archive"}
_ARCHIVE_CLASSES = {"TarFile", "ZipFile"}
JOIN_RULES = {"cortex-fs-copy", "data-path-join", "predictable-tmp", "request-path-to-fs"}


def _reasoned_noqa(line: str) -> bool:
    """A ``# noqa:`` naming S202 whose text after the code list (up to another comment) is a reason."""
    m = re.search(r"#\s*noqa:\s*((?:[A-Z]+[0-9]+[,\s]*)+)([^#]*)", line)
    if not m or "S202" not in re.findall(r"[A-Z]+[0-9]+", m.group(1)):
        return False
    return len(m.group(2).strip(" —-:")) >= MIN_REASON


def findings(path: Path) -> list[str]:
    """``file:line S202`` for each archive unpacked outside the helper without a reasoned noqa."""
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    tree_ast = ast.parse(source, filename=str(path))
    imported: set[str] = set()
    for node in ast.walk(tree_ast):
        if isinstance(node, ast.Import):
            imported |= {(a.asname or a.name).split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported |= {
                a.asname or a.name
                for a in node.names
                if not ((node.module or "") in ("tarfile", "zipfile") and a.name in _ARCHIVE_CLASSES)
            }
    out = []
    for node in ast.walk(tree_ast):
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        is_member_extract = (
            name == "extract"
            and isinstance(node.func, ast.Attribute)
            and bool(node.args or node.keywords)
            and not (isinstance(node.func.value, ast.Name) and node.func.value.id in imported)
        )
        if (name in _CALLS or is_member_extract) and not _reasoned_noqa(lines[node.lineno - 1]):
            out.append(f"{path.relative_to(REPO)}:{node.lineno} S202")
    return out


def repo_files() -> list[Path]:
    return sorted(p for p in tree.repo_files("*.py", root=REPO)
                  if not SKIP_DIRS.intersection(p.relative_to(REPO).parts[:-1]))


def _expected(name: str, marker: str) -> list[int]:
    lines = (FIXTURES / name).read_text(encoding="utf-8").splitlines()
    return [i for i, line in enumerate(lines, 1) if marker in line]


def test_fires_on_the_positive_fixture() -> None:
    got = sorted(int(h.split(":")[1].split()[0]) for h in findings(FIXTURES / "unguarded.py"))
    assert got == _expected("unguarded.py", "# expect: S202") and len(got) == 7, got


def test_silent_on_the_negative_fixture() -> None:
    assert findings(FIXTURES / "guarded.py") == []


def test_ruff_agrees_on_the_fixtures() -> None:
    """Ruff's S202 fires on the marked ``ruff`` lines (an extractall without ``filter="data"``)."""
    # the interpreter's own first: the proof sandbox refuses to run one from a venv it finds on the host's PATH
    ruff = shutil.which("ruff", path=str(Path(sys.executable).parent)) or shutil.which("ruff")
    if not ruff:
        pytest.skip("ruff is not installed")
    r = subprocess.run([ruff, "check", "--isolated", "--select", "S202", "--output-format", "concise",
                        "unguarded.py", "guarded.py"], cwd=FIXTURES, capture_output=True, text=True, timeout=60)
    got = sorted(line.split(":")[:2] for line in r.stdout.splitlines() if ": S202 " in line)
    assert got == sorted(["unguarded.py", str(i)] for i in _expected("unguarded.py", "# expect: S202 ruff")), r.stdout


@pytest.mark.parametrize(("line", "ok"), [
    ("tar.extractall(d)  # noqa: S202", False),
    ("tar.extractall(d)  # noqa: S202  # expect: S202", False),
    ("tar.extractall(d)  # noqa: S110 data_filter on every member", False),
    ("tar.extractall(d)  # noqa: S202 data_filter on every member", True),
])
def test_a_noqa_needs_a_reason(line: str, ok: bool) -> None:
    assert _reasoned_noqa(line) is ok


def test_repo_unpacks_archives_only_through_the_helper() -> None:
    files = repo_files()
    assert len(files) > 100, "the scan found too few files: REPO moved?"
    hits = [h for f in files for h in findings(f)]
    assert hits == [], "unpack with auditor.safe_paths.extract_tar, or add '# noqa: S202 <reason>'"


def test_the_join_rules_run_in_ci_with_nothing_grandfathered() -> None:
    base = json.loads((REPO / ".suite-rules-baseline.json").read_text(encoding="utf-8"))
    missing = JOIN_RULES - set(base["rules"])
    assert not missing, f"the suite-rules baseline doesn't record {sorted(missing)}"
    kept = [f"{e['rule']} {e['path']}" for e in base["entries"] if e["rule"] in JOIN_RULES]
    assert kept == [], "join it with argus_cortex.fs (safe_join, safe_name) instead of baselining it"


# ── the helpers ──────────────────────────────────────────────────────────────

def _tar(*members: tarfile.TarInfo, data: bytes = b"x") -> tarfile.TarFile:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for m in members:
            if m.isfile():
                m.size = len(data)
                tf.addfile(m, io.BytesIO(data))
            else:
                tf.addfile(m)
    buf.seek(0)
    return tarfile.open(fileobj=buf)


def _link(name: str, target: str) -> tarfile.TarInfo:
    m = tarfile.TarInfo(name)
    m.type, m.linkname = tarfile.SYMTYPE, target
    return m


def test_extract_tar_writes_a_plain_tree(tmp_path: Path) -> None:
    with _tar(tarfile.TarInfo("a/b.txt"), _link("a/c", "b.txt")) as tar:
        extract_tar(tar, tmp_path / "out")
    assert (tmp_path / "out" / "a" / "b.txt").read_bytes() == b"x"
    assert (tmp_path / "out" / "a" / "c").is_symlink()


@pytest.mark.parametrize("member", [tarfile.TarInfo("../evil.txt"), tarfile.TarInfo("a/../../evil.txt"),
                                    _link("up", "../../etc/passwd"), _link("abs", "/etc/passwd")])
def test_extract_tar_refuses_what_leaves_the_root(tmp_path: Path, member: tarfile.TarInfo) -> None:
    dest = tmp_path / "out"
    dest.mkdir()
    with _tar(member) as tar, pytest.raises(tarfile.FilterError):
        extract_tar(tar, dest)
    assert not (tmp_path / "evil.txt").exists()


def test_extract_tar_keeps_an_absolute_name_under_the_root(tmp_path: Path) -> None:
    with _tar(tarfile.TarInfo("/srv/evil.txt")) as tar:
        extract_tar(tar, tmp_path / "out")
    assert (tmp_path / "out" / "srv" / "evil.txt").exists()


def test_extract_tar_can_drop_escaping_links_but_not_escaping_files(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    with _tar(tarfile.TarInfo("ok.txt"), _link("up", "../../etc/passwd")) as tar:
        extract_tar(tar, dest, drop_escaping_links=True)
    # lexists: the link's target doesn't exist here, so exists() would be False for a link that was made
    assert (dest / "ok.txt").exists() and not os.path.lexists(dest / "up")
    with _tar(tarfile.TarInfo("../evil.txt")) as tar, pytest.raises(tarfile.FilterError):
        extract_tar(tar, tmp_path / "out2", drop_escaping_links=True)


def test_extract_tar_leaves_dest_unchanged_when_it_refuses(tmp_path: Path, monkeypatch) -> None:
    """A refused archive must not leave the members it already wrote. The post-check used to unlink only the
    escaping links and then raise, so a caller that caught the error and reused dest kept the rest of the tree."""
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "kept.txt").write_text("prior")
    planted = _tar(tarfile.TarInfo("planted.txt"), _link("up", "../../etc/passwd"))
    with planted as tar, pytest.raises(tarfile.TarError):
        extract_tar(tar, dest)
    assert [p.name for p in dest.iterdir()] == ["kept.txt"]
    assert (dest / "kept.txt").read_text() == "prior"
    missing = tmp_path / "missing"
    with _tar(tarfile.TarInfo("planted.txt"), _link("up", "../../etc/passwd")) as tar, pytest.raises(tarfile.TarError):
        extract_tar(tar, missing)
    assert not missing.exists()

    # A data filter that lets the link through (CPython 3.13.5 did, for a hard link to an escaping symlink)
    # still writes every earlier member before the post-check raises ExtractError.
    real = tarfile.data_filter

    def allow_escaping_links(member, path):
        try:
            return real(member, path)
        except tarfile.FilterError:
            if member.issym() or member.islnk():
                return member
            raise

    monkeypatch.setattr(tarfile, "data_filter", allow_escaping_links)
    with _tar(tarfile.TarInfo("planted.txt"), _link("up", "../../etc/passwd")) as tar:
        with pytest.raises(tarfile.ExtractError):
            extract_tar(tar, dest)
    assert [p.name for p in dest.iterdir()] == ["kept.txt"]
    assert not os.path.lexists(dest / "up")


@pytest.mark.parametrize(("path", "want"), [("a/./b/../c", "a/c"), (".", ""), ("a/..", ""), ("x", "x")])
def test_normalize_rel_collapses_inside_the_root(path: str, want: str) -> None:
    assert normalize_rel(path) == want


@pytest.mark.parametrize("path", ["..", "a/../../b", "/etc/passwd", "x/../../argus-ci/y.md"])
def test_normalize_rel_refuses_escapes(path: str) -> None:
    with pytest.raises(ValueError):
        normalize_rel(path)


def test_tree_file_keeps_paths_under_the_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "d").mkdir(parents=True)
    (root / "d" / "f").write_text("x")
    (tmp_path / "secret").write_text("x")
    (root / "out").symlink_to(tmp_path)
    assert tree_file(root, "d/../d/f") == (root / "d" / "f").resolve()
    for rel in ("../secret", str(tmp_path / "secret"), "out/secret", "d", ""):
        assert tree_file(root, rel) is None


def test_extract_tar_commit_falls_back_across_filesystems(tmp_path, monkeypatch):
    """rename(2) raising EXDEV (dest on another mount) must not fail the commit."""
    import errno
    import io
    import tarfile
    from pathlib import Path

    from auditor.safe_paths import extract_tar

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        data = b"hi"
        info = tarfile.TarInfo("sub/a.txt")
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    buf.seek(0)
    real = Path.rename

    def fake(self, target):
        if self.parent.name == "stage":
            raise OSError(errno.EXDEV, "cross-device")
        return real(self, target)

    monkeypatch.setattr(Path, "rename", fake)
    dest = tmp_path / "out"
    dest.mkdir()
    with tarfile.open(fileobj=buf) as t:
        extract_tar(t, dest)
    assert (dest / "sub" / "a.txt").read_text() == "hi"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can look into any directory")
def test_an_entry_that_cannot_be_checked_is_refused_as_a_tar_error(tmp_path: Path, monkeypatch) -> None:
    """A directory that can be listed but not searched: callers catch ``TarError``, not a bare ``PermissionError``."""
    with _tar(tarfile.TarInfo("shut/a.txt")) as tar:
        unpack = tar.extractall

        def unpack_and_shut(path, **kw) -> None:
            unpack(path, **kw)
            (Path(path) / "shut").chmod(0o400)  # the data filter never leaves one, whatever the archive says

        monkeypatch.setattr(tar, "extractall", unpack_and_shut)
        with pytest.raises(tarfile.ExtractError, match="can't check .*a.txt"):
            extract_tar(tar, tmp_path / "out")
    assert list(tmp_path.iterdir()) == []  # nothing unpacked, nothing left behind
