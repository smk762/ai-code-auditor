"""The shared-helper definition of done (#771, auditor/shared_helpers.py): a rule is done in a repo only when the
argus-ci ref the repo runs carries it and no unexempted copy is left on dev."""
from __future__ import annotations

import functools
import inspect
import json
import subprocess
import textwrap
from pathlib import Path
from types import ModuleType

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


def _cortex_modules() -> dict[str, ModuleType]:
    import argus_cortex.fs
    import argus_cortex.hashing
    import argus_cortex.limits
    import argus_cortex.moderation.nudenet
    import argus_cortex.numeric
    import argus_cortex.server
    import argus_cortex.timestamps

    return {
        "argus_cortex.fs": argus_cortex.fs,
        "argus_cortex.hashing": argus_cortex.hashing,
        "argus_cortex.limits": argus_cortex.limits,
        "argus_cortex.moderation.nudenet": argus_cortex.moderation.nudenet,
        "argus_cortex.numeric": argus_cortex.numeric,
        "argus_cortex.server": argus_cortex.server,
        "argus_cortex.timestamps": argus_cortex.timestamps,
    }


def _in_cortex(module: str) -> bool:
    return module == "argus_cortex" or module.startswith("argus_cortex.")


def _helper_origin(obj: object, module: ModuleType) -> str:
    """The module a registry helper is *defined* in, which is what says cortex, not the dotted path it is reached
    by: a module can re-export a helper from elsewhere (`join = os.path.join` in a cortex module), and then every
    module-level check above passes while the implementation is another package's. A function, class, builtin,
    bound method, partial or callable instance names its own module (failing closed with ``""`` when it cannot);
    a plain non-callable constant (a tuple of labels, say) carries no such name, so its origin is the module it is
    bound in, which the checks above already proved is cortex's."""
    if isinstance(obj, functools.partial):
        return _helper_origin(obj.func, module)
    if inspect.ismethod(obj):
        return _helper_origin(obj.__func__, module)
    if inspect.isclass(obj) or inspect.isfunction(obj) or inspect.isbuiltin(obj):
        origin = getattr(obj, "__module__", None)
        return origin if isinstance(origin, str) and origin else ""
    if callable(obj):
        origin = getattr(obj, "__module__", None)
        if isinstance(origin, str) and origin:
            return origin
        cls_origin = getattr(type(obj), "__module__", None)
        return cls_origin if isinstance(cls_origin, str) and cls_origin else ""
    return getattr(module, "__name__", "")


def test_every_registry_helper_is_one_cortex_ships() -> None:
    allowed = _cortex_modules()
    for rule, entry in sh.load_registry().items():
        for dotted in entry["helpers"]:
            module, _, name = dotted.rpartition(".")
            # The dotted path itself must name cortex: hasattr on any importable module (os.path.join) used to pass.
            assert _in_cortex(module), f"{rule}: {dotted} isn't in the installed cortex"
            imported = allowed.get(module)
            assert imported is not None, (
                f"{rule}: {dotted} isn't in the installed cortex allowlist; add {module} to _cortex_modules()"
            )
            # Identity, not a prefix on a name the entry already carries: the allowlist must hand back the module
            # the dotted path named. (`_in_cortex(module)` above already rules out another package's module.)
            assert getattr(imported, "__name__", None) == module, f"{rule}: {dotted} isn't in the installed cortex"
            file = getattr(imported, "__file__", None)
            assert file and "argus_cortex" in Path(file).parts, f"{rule}: {dotted} isn't in the installed cortex"
            assert hasattr(imported, name), f"{rule}: {dotted} isn't in the installed cortex"
            # The object itself, not only the path it is reached by: a cortex module re-exporting a helper
            # (`join = os.path.join`) names cortex in every check above while shipping someone else's code.
            origin = _helper_origin(getattr(imported, name), imported)
            assert _in_cortex(origin), f"{rule}: {dotted} isn't in the installed cortex"


def test_a_helper_sourced_outside_cortex_is_not_one_it_ships(monkeypatch) -> None:
    monkeypatch.setattr(sh, "load_registry", lambda: {"cortex-copy": {"helpers": ["os.path.join"]}})
    with pytest.raises(AssertionError, match="isn't in the installed cortex"):
        test_every_registry_helper_is_one_cortex_ships()


def test_a_helper_module_outside_the_allowlist_is_not_dynamically_imported(monkeypatch) -> None:
    import importlib

    def _forbid_dynamic_import(*args: object, **kwargs: object) -> None:
        raise AssertionError(f"unexpected dynamic import: {args!r} {kwargs!r}")

    monkeypatch.setattr(importlib, "import_module", _forbid_dynamic_import)
    monkeypatch.setattr(sh, "load_registry", lambda: {"cortex-copy": {"helpers": ["argus_cortex.unlisted.helper"]}})
    with pytest.raises(AssertionError, match="isn't in the installed cortex"):
        test_every_registry_helper_is_one_cortex_ships()


def test_a_helper_cortex_only_re_exports_from_elsewhere_is_not_one_it_ships(monkeypatch) -> None:
    """A cortex module re-exporting another package's callable (`join = os.path.join`) names cortex in the dotted
    path, in the module's `__name__`, in its `__file__` and in `hasattr`, so only the helper object's own origin
    tells the two apart."""
    import math

    from argus_cortex import fs

    monkeypatch.setattr(fs, "safe_join", math.ceil)  # a callable whose origin is math, not cortex
    monkeypatch.setattr(sh, "load_registry", lambda: {"cortex-copy": {"helpers": ["argus_cortex.fs.safe_join"]}})
    with pytest.raises(AssertionError, match="isn't in the installed cortex"):
        test_every_registry_helper_is_one_cortex_ships()


@pytest.mark.parametrize("kind", ["partial", "bound_method", "callable_instance"])
def test_non_function_callable_re_exported_from_elsewhere_is_not_one_cortex_ships(monkeypatch, kind: str) -> None:
    import math
    import operator
    from pathlib import PurePosixPath

    from argus_cortex import fs

    if kind == "partial":
        foreign: object = functools.partial(math.ceil)
    elif kind == "bound_method":
        foreign = PurePosixPath("a").joinpath
    else:
        foreign = operator.itemgetter(0)
    monkeypatch.setattr(fs, "safe_join", foreign)
    monkeypatch.setattr(sh, "load_registry", lambda: {"cortex-copy": {"helpers": ["argus_cortex.fs.safe_join"]}})
    with pytest.raises(AssertionError, match="isn't in the installed cortex"):
        test_every_registry_helper_is_one_cortex_ships()


def test_a_cortex_helper_that_is_no_callable_still_ships_with_its_module(monkeypatch) -> None:
    """A constant (a tuple of labels) carries no `__module__` of its own: bound in a cortex module it is cortex's."""
    from argus_cortex import fs

    monkeypatch.setattr(fs, "LABELS", ("a", "b"), raising=False)
    monkeypatch.setattr(sh, "load_registry", lambda: {"cortex-copy": {"helpers": ["argus_cortex.fs.LABELS"]}})
    test_every_registry_helper_is_one_cortex_ships()  # no AssertionError


def test_a_foreign_class_instance_uses_the_module_it_is_bound_in(monkeypatch) -> None:
    class ForeignRegistry:
        pass

    from argus_cortex import fs

    monkeypatch.setattr(fs, "REGISTRY", ForeignRegistry(), raising=False)
    monkeypatch.setattr(sh, "load_registry", lambda: {"cortex-copy": {"helpers": ["argus_cortex.fs.REGISTRY"]}})
    test_every_registry_helper_is_one_cortex_ships()  # the instance is bound in a cortex module


def test_every_silencing_nosemgrep_form_is_a_copy_unless_it_names_the_rule_with_a_reason(suite, tmp_path: Path) -> None:
    suite["forms"] = _repo(tmp_path, "forms", {"NAME": "forms\n", ".github/workflows/ci.yml": _workflow("v1.3.0"),
        "app/a.py": "def clamp01(x):  # nosemgrep: cortex-util-copy, cortex-copy\n    return x\n",
        "app/b.py": "def clamp01(x):  # nosemgrep\n    return x\n",
        "app/c.py": "def clamp01(x):  # nosemgrep: cortex-copy, cortex-util-copy kept: NaN passes through\n",
        "tests/t.py": 'SRC = "def f():  # nosemgrep: cortex-util-copy\\n"\n',  # the scan never reads tests/
    })
    helpers = {"since": "0.21.0", "helpers": ["argus_cortex.numeric.clamp01"]}
    data = sh.report(mirrors=suite, cdir=_catalogue(tmp_path, {}), registry={RULE: helpers, "cortex-copy": helpers})
    for rule in (RULE, "cortex-copy"):
        row = _rows(data, rule)["forms"]
        assert row["copies"] == ["app/a.py:1", "app/b.py:1"] and row["exempt"] == ["app/c.py:1"], rule


def test_a_commented_out_pin_is_no_pin_and_any_live_pin_carrying_the_rule_reaches(suite, tmp_path: Path) -> None:
    wf = ".github/workflows/"
    suite["commented"] = _repo(tmp_path, "commented", {"NAME": "commented\n", "app/m.py": "x = 1\n",
                                                       wf + "ci.yml": "#    " + _workflow("v1.3.0").splitlines()[2]})
    suite["two-pins"] = _repo(tmp_path, "two-pins", {"NAME": "two-pins\n", "app/m.py": "x = 1\n",
                                                     wf + "a.yml": _workflow("v1.2.0"), wf + "b.yml": _workflow("v1.3.0")})
    registry = {RULE: {"since": "0.21.0", "helpers": ["argus_cortex.numeric.clamp01"]}}
    rows = _rows(sh.report(mirrors=suite, cdir=_catalogue(tmp_path, {}), registry=registry))
    assert rows["commented"]["pin"] is None and not rows["commented"]["reaches"]
    assert rows["two-pins"]["pin"] == "v1.2.0, v1.3.0" and rows["two-pins"]["done"]


def test_a_branch_pin_is_read_from_the_remote_not_a_stale_local_branch(suite) -> None:
    ci = suite["argus-ci"]
    _git(ci, "branch", "release", "v1.2.0")  # a local branch the sync left behind
    _git(ci, "update-ref", "refs/remotes/origin/release", "v1.3.0")
    assert sh.rule_at(ci, "v1.3.0", RULE)
    assert not sh.rule_at(ci, "v1.2.0", RULE)
    assert sh.rule_at(ci, "release", RULE) == sh.rule_at(ci, "v1.3.0", RULE)


def test_a_mirror_without_dev_is_not_scanned_rather_than_left_out(suite, tmp_path: Path) -> None:
    _git(suite["clean-new"], "update-ref", "-d", "refs/remotes/origin/dev")
    registry = {RULE: {"since": "0.21.0", "helpers": ["argus_cortex.numeric.clamp01"]}}
    data = sh.report(mirrors=suite, cdir=_catalogue(tmp_path, {}), registry=registry)
    assert "clean-new" in data["rules"][RULE]["summary"]["not_scanned"] and not _rows(data)["clean-new"]["done"]


def test_a_registry_entry_that_is_not_a_mapping_is_a_config_error(tmp_path: Path) -> None:
    (tmp_path / "r.yaml").write_text("rules:\n  cortex-copy: [a, b]\n")
    with pytest.raises(ValueError):
        sh.load_registry(tmp_path / "r.yaml")


def test_a_registry_whose_top_level_is_not_a_mapping_is_a_config_error(tmp_path: Path) -> None:
    path = tmp_path / "r.yaml"
    path.write_text("- not-a-mapping\n")
    with pytest.raises(ValueError, match="top level must be a mapping"):
        sh.load_registry(path)


def test_nosemgrep_in_docstrings_or_strings_is_not_counted_as_a_copy(suite, tmp_path: Path) -> None:
    suite["docs"] = _repo(tmp_path, "docs", {
        "NAME": "docs\n",
        ".github/workflows/ci.yml": _workflow("v1.3.0"),
        "app/m.py": (
            '"""Silence one line with `# nosemgrep: rule`."""\n'
            'MSG = "use # nosemgrep to waive"\n'
            "def ok():\n    return 1\n"
        ),
        # Unclosed paren triggers tokenize.TokenError fallback without duplicating earlier comments
        "app/broken.py": "x = 1  # nosemgrep: cortex-util-copy\ny = (\n",
    })
    registry = {RULE: {"since": "0.21.0", "helpers": ["argus_cortex.numeric.clamp01"]}}
    row = _rows(sh.report(mirrors=suite, cdir=_catalogue(tmp_path, {}), registry=registry))["docs"]
    assert not row["done"] and row["copies"] == ["app/broken.py:1"] and row["exempt"] == []


def test_a_tokenize_failure_does_not_count_hash_inside_a_string_as_a_waiver(suite, tmp_path: Path) -> None:
    """A file tokenize cannot finish must not turn '#' inside a string or docstring into a nosemgrep waiver.

    Comments already yielded stay, including one before an unclosed string. A real comment on the dedent line
    (where '#' also sits inside a string) and one after it still count; the string and docstring mentions do not.
    """
    suite["untokenized"] = _repo(tmp_path, "untokenized", {
        "NAME": "untokenized\n",
        ".github/workflows/ci.yml": _workflow("v1.3.0"),
        "app/open_string.py": (
            "x = 1  # nosemgrep: cortex-util-copy\n"
            'y = """use a waiver below\n'
            "use # nosemgrep: cortex-util-copy kept on purpose\n"
        ),
        "app/open_doc.py": (
            "def g():\n"
            '    """use # nosemgrep: cortex-util-copy kept on purpose\n'
        ),
        "app/dedent.py": (
            '"""Doc: use # nosemgrep: cortex-util-copy kept on purpose"""\n'
            'msg = "use # nosemgrep: cortex-util-copy kept on purpose"\n'
            "def f():  # nosemgrep: cortex-util-copy\n"
            "    return 1\n"
            '  broken = "use # nosemgrep: cortex-util-copy kept"  # nosemgrep: cortex-util-copy\n'
            "z = 3  # nosemgrep: cortex-util-copy\n"
        ),
    })
    registry = {RULE: {"since": "0.21.0", "helpers": ["argus_cortex.numeric.clamp01"]}}
    row = _rows(sh.report(mirrors=suite, cdir=_catalogue(tmp_path, {}), registry=registry))["untokenized"]
    assert row["exempt"] == []
    assert sorted(row["copies"]) == [
        "app/dedent.py:3",
        "app/dedent.py:5",
        "app/dedent.py:6",
        "app/open_string.py:1",
    ]


def test_tokenize_fallback_line_numbers_do_not_drift_on_form_feed(suite, tmp_path: Path) -> None:
    suite["ff"] = _repo(tmp_path, "ff", {
        "NAME": "ff\n",
        ".github/workflows/ci.yml": _workflow("v1.3.0"),
        "app/ff.py": (
            'sep = "\x0c"\n'
            "def f():\n"
            "    return 1\n"
            "  bad = 2  # nosemgrep: cortex-util-copy\n"
        ),
    })
    registry = {RULE: {"since": "0.21.0", "helpers": ["argus_cortex.numeric.clamp01"]}}
    row = _rows(sh.report(mirrors=suite, cdir=_catalogue(tmp_path, {}), registry=registry))["ff"]
    assert row["copies"] == ["app/ff.py:4"]


def test_the_report_names_the_dev_commit_it_scanned(suite: dict[str, Path], tmp_path: Path) -> None:
    rep = sh.report(mirrors=suite, cdir=_catalogue(tmp_path, {}), registry={RULE: {"since": "1", "helpers": ["x"]}})
    for row in rep["rules"][RULE]["repos"]:
        mirror = suite[row["repo"]]
        assert row["dev_sha"] == subprocess.run(["git", "-C", str(mirror), "rev-parse", "origin/dev"],
                                                capture_output=True, text=True, check=True).stdout.strip()
        assert sh.contains(mirror, row["dev_sha"], row["dev_sha"])
        assert not sh.contains(mirror, row["dev_sha"], "0" * 40) and not sh.contains(mirror, "", "")


def test_an_escaped_quote_does_not_close_a_triple_quoted_string(suite, tmp_path: Path) -> None:
    suite["escaped"] = _repo(tmp_path, "escaped", {
        "NAME": "escaped\n", ".github/workflows/ci.yml": _workflow("v1.3.0"),
        # the bad dedent on line 3 stops the tokenizer, so the lines from there are read by the fallback
        "app/m.py": "if x:\n        a = 1\n    b = 2\n"
                    f's = """usage: \\""" # nosemgrep: {RULE} text, not a comment"""\n'
                    f"c = 3  # nosemgrep: {RULE} a real reason\n"})
    registry = {RULE: {"since": "0.21.0", "helpers": ["argus_cortex.numeric.clamp01"]}}
    row = _rows(sh.report(mirrors=suite, cdir=_catalogue(tmp_path, {}), registry=registry))["escaped"]
    assert row["exempt"] == ["app/m.py:5"]
