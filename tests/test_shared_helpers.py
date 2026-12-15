"""The shared-helper definition of done (#771, auditor/shared_helpers.py): a rule is done in a repo only when the
argus-ci ref the repo runs carries it and no unexempted copy is left on dev."""
from __future__ import annotations

import importlib
import json
import subprocess
import textwrap
from pathlib import Path

import pytest

from auditor import shared_helpers as sh

RULE = "cortex-util-copy"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args], check=True,
                   capture_output=True)


def _repo(root: Path, name: str, files: dict[str, str], *, tag: str | None = None) -> Path:
    repo = root / name
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "x")
    _git(repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
    if tag:
        _git(repo, "tag", tag)
    return repo


def _workflow(ref: str) -> str:
    return f"jobs:\n  suite-rules:\n    uses: smk762/argus-ci/.github/workflows/suite-rules.yml@{ref}\n"


def _catalogue(tmp_path: Path, hits: dict[str, list[dict]]) -> Path:
    """A stand-in for argus-ci's check.py: `scan --root R --json` prints the hits configured for R's repo name."""
    cdir = tmp_path / "catalogue"
    cdir.mkdir()
    (cdir / "catalogue.toml").write_text("")
    (cdir / "hits.json").write_text(json.dumps(hits))
    (cdir / "check.py").write_text(textwrap.dedent("""
        import json, sys
        from pathlib import Path
        root = Path(sys.argv[sys.argv.index("--root") + 1])
        hits = json.loads((Path(__file__).parent / "hits.json").read_text())
        marker = root / "NAME"
        print(json.dumps({"rules": {}, "hits": hits.get(marker.read_text().strip() if marker.exists() else "", [])}))
    """))
    return cdir


@pytest.fixture
def suite(tmp_path: Path) -> dict[str, Path]:
    """argus-ci with the rule only from v1.3.0 on, and repos pinned before it, at it, and not at all."""
    ci = tmp_path / "argus-ci"
    (ci / "suite-rules").mkdir(parents=True)
    (ci / "suite-rules" / "catalogue.toml").write_text('[[rules]]\nid = "cortex-copy"\n')
    _git(ci, "init", "-q", "-b", "dev")
    _git(ci, "add", ".")
    _git(ci, "commit", "-qm", "v1.2.0")
    _git(ci, "tag", "v1.2.0")
    (ci / "suite-rules" / "catalogue.toml").write_text(f'[[rules]]\nid = "cortex-copy"\n\n[[rules]]\nid = "{RULE}"\n')
    _git(ci, "commit", "-qam", "v1.3.0")
    _git(ci, "tag", "v1.3.0")
    _git(ci, "update-ref", "refs/remotes/origin/dev", "HEAD")
    mod = {"app/m.py": "x = 1\n"}
    return {
        "argus-ci": ci,
        "clean-new": _repo(tmp_path, "clean-new", {**mod, "NAME": "clean-new\n",
                                                   ".github/workflows/ci.yml": _workflow("v1.3.0")}),
        "clean-old": _repo(tmp_path, "clean-old", {**mod, "NAME": "clean-old\n",
                                                   ".github/workflows/ci.yml": _workflow("v1.2.0")}),
        "clean-none": _repo(tmp_path, "clean-none", {**mod, "NAME": "clean-none\n"}),
        "copy-new": _repo(tmp_path, "copy-new", {**mod, "NAME": "copy-new\n",
                                                 ".github/workflows/ci.yml": _workflow("v1.3.0")}),
        "kept": _repo(tmp_path, "kept", {
            "NAME": "kept\n", ".github/workflows/ci.yml": _workflow("v1.3.0"),
            "app/m.py": "def clamp01(x):  # nosemgrep: cortex-util-copy NaN passes through to the guard\n"
                        "    return x\n"}),
        "bare": _repo(tmp_path, "bare", {
            "NAME": "bare\n", ".github/workflows/ci.yml": _workflow("v1.3.0"),
            "app/m.py": "def clamp01(x):  # nosemgrep: cortex-util-copy\n    return x\n"}),
        "ts-only": _repo(tmp_path, "ts-only", {"src/a.ts": "export {}\n", "NAME": "ts-only\n"}),
    }


def _rows(data: dict, rule: str = RULE) -> dict[str, dict]:
    return {r["repo"]: r for r in data["rules"][rule]["repos"]}


def test_a_rule_is_done_only_where_it_reaches_and_no_copy_is_left(suite, tmp_path: Path) -> None:
    cdir = _catalogue(tmp_path, {"copy-new": [{"rule": RULE, "path": "app/m.py", "line": 1}]})
    registry = {RULE: {"since": "0.21.0", "helpers": ["argus_cortex.numeric.clamp01"]}}
    data = sh.report(mirrors=suite, cdir=cdir, registry=registry)
    rows = _rows(data)
    assert rows["clean-new"]["done"]
    # clean today, but the ref it runs doesn't carry the rule, or it runs none: nothing stops the next copy
    assert not rows["clean-old"]["done"] and rows["clean-old"]["pin"] == "v1.2.0"
    assert not rows["clean-none"]["done"] and rows["clean-none"]["pin"] is None
    assert not rows["copy-new"]["done"] and rows["copy-new"]["copies"] == ["app/m.py:1"]
    assert data["rules"][RULE]["summary"]["not_reached"] == ["clean-none", "clean-old"]


def test_a_reasoned_nosemgrep_is_an_exemption_and_a_bare_one_is_a_copy(suite, tmp_path: Path) -> None:
    registry = {RULE: {"since": "0.21.0", "helpers": ["argus_cortex.numeric.clamp01"]}}
    rows = _rows(sh.report(mirrors=suite, cdir=_catalogue(tmp_path, {}), registry=registry))
    assert rows["kept"]["done"] and rows["kept"]["exempt"] == ["app/m.py:1"]
    assert not rows["bare"]["done"] and rows["bare"]["copies"] == ["app/m.py:1"]


def test_a_scan_that_cannot_run_is_never_done(suite, tmp_path: Path) -> None:
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "check.py").write_text("import sys\nsys.exit(2)\n")
    registry = {RULE: {"since": "0.21.0", "helpers": ["argus_cortex.numeric.clamp01"]}}
    data = sh.report(mirrors=suite, cdir=broken, registry=registry)
    assert not _rows(data)["clean-new"]["done"]
    assert "clean-new" in data["rules"][RULE]["summary"]["not_scanned"]


def test_a_repo_without_python_is_left_out(suite, tmp_path: Path) -> None:
    registry = {RULE: {"since": "0.21.0", "helpers": ["argus_cortex.numeric.clamp01"]}}
    data = sh.report(mirrors=suite, cdir=_catalogue(tmp_path, {}), registry=registry)
    assert "ts-only" not in _rows(data) and "argus-ci" not in _rows(data)


def test_a_pin_that_is_not_a_ref_carries_nothing(suite) -> None:
    assert not sh.rule_at(suite["argus-ci"], "--output=/tmp/x", RULE)
    assert not sh.rule_at(suite["argus-ci"], "v9.9.9", RULE)
    assert sh.rule_at(suite["argus-ci"], "dev", RULE)  # a branch, read as the mirror's remote has it


def test_every_registry_helper_is_one_cortex_ships() -> None:
    for rule, entry in sh.load_registry().items():
        for dotted in entry["helpers"]:
            module, _, name = dotted.rpartition(".")
            assert hasattr(importlib.import_module(module), name), f"{rule}: {dotted} isn't in the installed cortex"
