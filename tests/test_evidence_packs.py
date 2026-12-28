"""Regression tests for auditor/evidence.py audit packs."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from auditor import evidence, validator
from tests.toy_env import toy_python


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


@pytest.fixture
def host_python(monkeypatch):
    monkeypatch.setattr(validator, "ensure_test_venv", lambda root, cache_dir, extra=None: (toy_python(), ""))


BASE = {
    "svc/requirements.txt": "",
    "svc/app/__init__.py": "",
    "svc/app/calc.py": "def add(a, b):\n    return a - b\n",
}


def _fresh(base: Path, tmp_path: Path):
    target = tmp_path / "repro_base"

    def make() -> Path:
        if not target.exists():
            shutil.copytree(base, target)
        return target
    return make


def test_python_repro_through_a_symlinked_tree(tmp_path: Path, host_python) -> None:  # 0ce5198c62
    base, real = tmp_path / "base", tmp_path / "patched"
    _write(base, BASE)
    _write(real, {**BASE, "svc/app/calc.py": "def add(a, b):\n    return a + b\n",
                  "svc/tests/test_calc.py": "from app.calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"})
    link = tmp_path / "tree-link"
    link.symlink_to(real, target_is_directory=True)
    res = evidence.python_repro(link, _fresh(base, tmp_path), ["svc/tests/test_calc.py"], cache_dir=tmp_path / "c")
    assert res.repro == ["svc/tests/test_calc.py::test_add"], res.notes


@pytest.mark.parametrize("repro, name", [("python_repro", "test_calc.py"), ("node_repro", "calc.test.ts")])
def test_a_patch_test_path_that_leads_out_of_the_tree_is_refused(tmp_path: Path, host_python, repro, name) -> None:
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, BASE)
    _write(patched, {**BASE, f"svc/tests/{name}": "x\n"})
    _write(tmp_path, {f"outside/{name}": "x\n"})
    (patched / "svc/tests" / name).unlink()
    (patched / "svc/tests" / name).symlink_to(tmp_path / "outside" / name)
    tests = [f"../outside/{name}", str(tmp_path / "outside" / name), f"svc/tests/{name}"]
    res = getattr(evidence, repro)(patched, _fresh(base, tmp_path), tests, cache_dir=tmp_path / "c")
    outside, absolute = "test path: is outside its root", "test path: must be relative"
    assert res.notes == [f"{t}: {why}, not run" for t, why in zip(tests, (outside, absolute, outside), strict=True)]
    assert not res.repro and not res.patched and not res.tool
    assert not (tmp_path / "repro_base").exists()  # nothing was copied or run


def test_node_repro_skips_a_test_outside_its_project_with_a_note(tmp_path: Path, monkeypatch) -> None:  # 0ce5198c62
    pkg = json.dumps({"name": "w", "version": "1.0.0", "scripts": {"test": "vitest run"}})
    files = {"web/package.json": pkg, "web/package-lock.json": "{}", "web/src/sum.ts": "x\n"}
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, files)
    _write(patched, {**files, "web/src/ok.test.ts": "it('ok')\n"})
    outside = tmp_path / "elsewhere.test.ts"
    outside.write_text("it('x')\n", encoding="utf-8")
    (patched / "web/src/escape.test.ts").symlink_to(outside)
    monkeypatch.setattr(evidence.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr("auditor.validate_node.ensure_node_modules",
                        lambda root, cache: ((tmp_path / "nm").mkdir(exist_ok=True) or tmp_path / "nm", ""))
    seen: list[list[str]] = []

    def fake_vitest(root: Path, files: list[str], timeout_s: int):
        seen.append(files)
        return {"src/ok.test.ts::ok": "passed"}, "", {}
    monkeypatch.setattr(evidence, "_vitest", fake_vitest)
    res = evidence.node_repro(patched, _fresh(base, tmp_path), ["web/src/escape.test.ts", "web/src/ok.test.ts"],
                              cache_dir=tmp_path / "nc")
    assert seen and all(f == ["src/ok.test.ts"] for f in seen)
    assert any("escape.test.ts" in n and "outside" in n for n in res.notes), res.notes


def test_a_repo_file_name_is_never_a_vitest_option(tmp_path: Path, monkeypatch) -> None:
    from auditor import validate_node
    from auditor.validator import ValidationResult

    argv: list[list[str]] = []

    def fake_run(cmd, cwd, timeout_s, tool="", **_k):
        argv.append(cmd)
        return ValidationResult(passed=True, tool=tool, duration_ms=0, errors=[], raw_output="")

    monkeypatch.setattr(validate_node, "_run", fake_run)
    names = ["--outputFile=/tmp/owned.json", "-c=evil.config.ts", "src/ok.test.ts"]
    evidence._vitest(tmp_path, names, 10)
    own = argv[0][:4]  # vitest, run, --reporter=json, --outputFile=<report>
    files = argv[0][4:]
    assert [a for a in own if a.startswith("--outputFile=")] and len(files) == len(names)
    assert all(not f.startswith("-") and Path(f).is_absolute() for f in files)
    assert all(Path(f).is_relative_to(tmp_path.resolve()) for f in files)
    assert sum(a.startswith("--outputFile=") for a in argv[0]) == 1


GOOD_REPORT = {"testResults": [{"name": "src/a.test.ts", "assertionResults": [{"fullName": "a", "status": "passed"}]}]}


@pytest.mark.parametrize("swap", ["symlink", "fifo", "huge", "renamed", "kept"])
def test_the_vitest_report_is_read_only_if_it_is_the_file_this_process_made(tmp_path: Path, monkeypatch,
                                                                              swap: str) -> None:
    """pack-ai-code-auditor-990d1c1585: the sandboxed run controls the tree, so it can put a symlink (a host file,
    /dev/zero), a FIFO, a huge file or another regular file where the report was. Vitest's json reporter writes
    ``--outputFile`` with ``fs.writeFile`` (truncate in place, same inode). A write-then-rename leaves a different
    inode and is not read. Unlink-then-create can recycle the inode number, so the swap is a rename."""
    import json as _json
    import os as _os

    from auditor import validate_node
    from auditor.validator import ValidationResult

    secret = tmp_path / "host-secret.json"
    secret.write_text(_json.dumps(GOOD_REPORT))
    monkeypatch.setattr(evidence, "VITEST_REPORT_MAX_BYTES", 4096)

    def fake_run(cmd, cwd, timeout_s, tool="", **_k):
        report = Path(next(a for a in cmd if a.startswith("--outputFile="))[len("--outputFile="):])
        if swap == "kept":
            report.write_text(_json.dumps(GOOD_REPORT))  # truncate the inode this process created
        elif swap == "renamed":
            # The original has to still exist, or creating the replacement can recycle its inode number.
            swapped = report.with_name(report.name + ".swapped")
            swapped.write_text(_json.dumps(GOOD_REPORT))
            _os.rename(swapped, report)
        else:
            report.unlink()
            if swap == "symlink":
                report.symlink_to(secret)
            elif swap == "fifo":
                _os.mkfifo(report)
            else:
                report.write_text(" " * 10_000 + _json.dumps(GOOD_REPORT))
        return ValidationResult(passed=True, tool=tool, duration_ms=0, errors=[], raw_output="")

    monkeypatch.setattr(validate_node, "_run", fake_run)
    outcomes, _, _ = evidence._vitest(tmp_path, ["src/a.test.ts"], 10)
    assert outcomes == ({"src/a.test.ts::a": "passed"} if swap == "kept" else {})


@pytest.mark.parametrize("where", ["fstat", "read"])
def test_an_oserror_reading_the_vitest_report_is_no_results(tmp_path: Path, monkeypatch, where: str) -> None:
    """pack-ai-code-auditor-990d1c1585: ``read_text`` used to swallow ``OSError``. fstat or read failing must too,
    or one bad report escapes ``_vitest`` instead of counting as no results."""
    import os as _os

    report = tmp_path / "report.json"
    report.write_text(json.dumps(GOOD_REPORT), encoding="utf-8")
    made = _os.stat(report)
    if where == "fstat":
        # Restored before the test returns: conftest teardown still calls fstat, and a patch left in place
        # fails the test in fixture cleanup rather than in the read.
        real_fstat = evidence.os.fstat

        def boom(*_a, **_k):
            raise OSError(5, "Input/output error")

        evidence.os.fstat = boom
        try:
            assert evidence._read_report(report, made) == ""
        finally:
            evidence.os.fstat = real_fstat
        return

    real_fdopen = _os.fdopen

    class _BoomRead:
        def __init__(self, raw):
            self._raw = raw

        def fileno(self):
            return self._raw.fileno()

        def read(self, _n=-1):
            raise OSError(5, "Input/output error")

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self._raw.close()
            return False

    def fake_fdopen(fd, mode="rb", *args, **kwargs):
        return _BoomRead(real_fdopen(fd, mode, *args, **kwargs))

    monkeypatch.setattr(evidence.os, "fdopen", fake_fdopen)
    assert evidence._read_report(report, made) == ""
