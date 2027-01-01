"""config/semgrep_exclude.yaml: the semgrep rules and paths the scans leave out, each with the reason it was cut,
reach the semgrep command line as ``--exclude-rule`` / ``--exclude``; a rule it scopes by path (``rule_paths``) still
runs and is not reported in the files its globs name."""
from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from auditor import static_tools


def _entries() -> dict:
    data = yaml.safe_load(static_tools.SEMGREP_EXCLUDE_FILE.read_text(encoding="utf-8"))
    assert isinstance(data, dict) and set(data) <= {"rules", "paths", "rule_paths"}, data
    return data


def _path_glob_ok(glob: object) -> bool:
    """A path exclude glob must be a non-blank string. YAML null (``glob:`` with no value) is None, and
    ``str(None)`` is ``"None"``, which a non-empty check would accept."""
    return isinstance(glob, str) and bool(glob.strip())


def test_the_exclude_file_parses_and_every_entry_has_a_reason() -> None:
    data = _entries()
    rules, paths = data.get("rules") or [], data.get("paths") or []
    assert rules, "an empty rules list would run all of p/default"
    for entry in rules:
        assert set(entry) == {"id", "reason"}, entry
        # a full semgrep check id, as semgrep prints it in check_id and --exclude-rule matches it
        assert entry["id"].count(".") >= 2 and " " not in entry["id"], entry
    for entry in paths:
        assert set(entry) == {"glob", "reason"} and _path_glob_ok(entry["glob"]), entry
    scoped = data.get("rule_paths") or []
    for entry in scoped:
        assert set(entry) == {"id", "globs", "reason"}, entry
        assert entry["id"].count(".") >= 2 and " " not in entry["id"], entry
        assert isinstance(entry["globs"], list) and entry["globs"] and all(_path_glob_ok(g) for g in entry["globs"]), entry
        # a glob that matches every path would be an exclusion without the name: that goes under `rules`
        assert not any(set(g.strip()) <= set("*/") for g in entry["globs"]), entry
    scoped_ids = [e["id"] for e in scoped]
    assert len(scoped_ids) == len(set(scoped_ids)), "a rule is scoped twice"
    assert not set(scoped_ids) & {e["id"] for e in rules}, "a rule is both excluded and scoped"
    for entry in [*rules, *paths, *scoped]:
        assert isinstance(entry["reason"], str) and len(entry["reason"].strip()) >= 10, entry
        assert "\n" not in entry["reason"].strip(), f"a reason is one line: {entry}"
    ids = [e["id"] for e in rules]
    assert len(ids) == len(set(ids)), "a rule is listed twice"


def test_a_yaml_null_glob_is_not_a_path_exclude() -> None:
    """``glob:`` with no value loads as None. ``str(None).strip()`` is ``"None"``, so that cast must not be the check."""
    entry = yaml.safe_load("glob:\nreason: a null glob must not pass\n")
    assert entry["glob"] is None and str(entry["glob"]).strip()
    assert not _path_glob_ok(entry["glob"])
    assert not _path_glob_ok("") and not _path_glob_ok("   ") and not _path_glob_ok(["vendor"])
    assert _path_glob_ok("vendor/**")


def test_the_scanners_canary_rules_are_never_excluded() -> None:
    """The watchdog's canary (#364) proves semgrep runs by the rules it must flag; excluding one would fail it."""
    ids = " ".join(e["id"] for e in [*_entries()["rules"], *(_entries().get("rule_paths") or [])])
    assert "subprocess-shell-true" not in ids and "eval-detected" not in ids


def test_the_command_carries_every_excluded_rule_and_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    monkeypatch.delenv("AI_AUDIT_SEMGREP_CONFIG", raising=False)
    cmd = static_tools.semgrep_command("semgrep", ["/repo"])
    assert cmd[:3] == ["semgrep", "--config=p/default", "--json"] and cmd[-1] == "/repo"
    for entry in _entries()["rules"]:
        assert f"--exclude-rule={entry['id']}" in cmd

    custom = tmp_path / "exclude.yaml"
    custom.write_text(yaml.safe_dump({
        "rules": [{"id": "a.b.c", "reason": "noise across rounds"}],
        "paths": [{"glob": "suite-rules/fixtures", "reason": "deliberate lint fixtures"}]}), encoding="utf-8")
    monkeypatch.setattr(static_tools, "SEMGREP_EXCLUDE_FILE", custom)
    assert static_tools.semgrep_command("semgrep", ["/repo"]) == [
        "semgrep", "--config=p/default", "--json", f"--jobs={min(4, os.cpu_count() or 1)}", "--exclude-rule=a.b.c", "--exclude=suite-rules/fixtures", "/repo"]


def test_the_scan_runs_the_command_with_the_excludes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    seen: list[list[str]] = []
    monkeypatch.setattr(static_tools, "tool_path", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(static_tools.subprocess, "run",
                        lambda cmd, **kw: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, "{}", ""))
    static_tools._run_semgrep("r", ["/x"])
    assert any(a.startswith("--exclude-rule=") for a in seen[0]) and seen[0][-1] == "/x"


SCRIPT_TAG = "javascript.lang.security.audit.unknown-value-with-script-tag.unknown-value-with-script-tag"
OTHER_RULE = "javascript.browser.security.insecure-document-method.insecure-document-method"


def _semgrep_reports(monkeypatch: pytest.MonkeyPatch, hits: list[tuple[str, str]]) -> None:
    """Semgrep's JSON for *hits* (``(check_id, path)``), as a scan would read it; bandit reports nothing."""
    payload = {"results": [{"check_id": rule, "path": path, "start": {"line": 3}, "extra": {"severity": "WARNING"}}
                           for rule, path in hits]}
    real = subprocess.run

    def run(cmd, **kw):
        tool = Path(str(cmd[0])).name
        if tool not in ("semgrep", "bandit"):
            return real(cmd, **kw)
        return subprocess.CompletedProcess(cmd, 1, json.dumps(payload if tool == "semgrep" else {}), "")

    monkeypatch.setattr(static_tools, "tool_path", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(static_tools.subprocess, "run", run)


def _semgrep_paths(found: list) -> list[tuple[str, str]]:
    return [(f.title, f.file_path) for f in found if f.source == "semgrep"]


def test_the_script_tag_rule_is_reported_in_page_code_and_not_in_a_test_file(monkeypatch: pytest.MonkeyPatch,
                                                                             tmp_path: Path) -> None:
    """#653: 14 of the rule's 16 sites were ``*.test.*`` files (a test asserting on an HTML string it defines), none
    real. With the real config, the rule still reports a page builder or a component and no longer a test file,
    from a full scan and from a scan of named files alike."""
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    assert static_tools.semgrep_rule_paths()[SCRIPT_TAG] == ("*.test.*",)
    assert SCRIPT_TAG not in static_tools.semgrep_excludes()[0], "scoped, not excluded: the rule still runs"
    root = str(tmp_path)
    hits = [
        (SCRIPT_TAG, f"{root}/web/src/lib/csp.test.ts"),        # the noisy shape, as semgrep reports it (absolute)
        (SCRIPT_TAG, "tests/scripts/serve.test.mjs"),           # ... or relative to the repo
        (SCRIPT_TAG, f"{root}/web/src/components/Embed.tsx"),   # the true-positive shape: code that builds a page
        (SCRIPT_TAG, f"{root}/web/scripts/build.mjs"),
        (OTHER_RULE, f"{root}/web/src/lib/csp.test.ts"),        # another rule in the same test file is untouched
    ]
    for _, path in hits:
        file = Path(root, path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("export {};\n", encoding="utf-8")
    _semgrep_reports(monkeypatch, hits)
    want = [(SCRIPT_TAG, f"{root}/web/src/components/Embed.tsx"), (SCRIPT_TAG, f"{root}/web/scripts/build.mjs"),
            (OTHER_RULE, f"{root}/web/src/lib/csp.test.ts")]
    assert _semgrep_paths(static_tools.run_static_checks("demo", root)) == want
    # a named scan reports the rule for the file it was given, not hits semgrep's output also carried for other files
    named = static_tools.run_static_checks_on_files("demo", [f"{root}/web/scripts/build.mjs"], root=root)
    assert _semgrep_paths(named) == [(SCRIPT_TAG, f"{root}/web/scripts/build.mjs")]
    named_test = static_tools.run_static_checks_on_files("demo", [f"{root}/web/src/lib/csp.test.ts"], root=root)
    assert _semgrep_paths(named_test) == [(OTHER_RULE, f"{root}/web/src/lib/csp.test.ts")]


def test_a_path_scope_reads_the_path_inside_the_repo_and_never_drops_what_it_cannot_place(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    custom = tmp_path / "exclude.yaml"
    custom.write_text(yaml.safe_dump({"rules": [], "rule_paths": [
        {"id": "a.b.c", "globs": ["tests/*", "*.test.*"], "reason": "its hits in tests are the test's own data"},
        {"id": "two.reasons", "globs": ["docs/*"], "reason": "its hits in docs are examples"},
        {"id": "two.reasons", "globs": ["demo/*", "docs/*"], "reason": "its hits in the demo are recorded output"},
        {"id": "no.globs.rule", "globs": [], "reason": "an entry without a glob scopes nothing"},
        {"id": "null.glob.rule", "globs": [None, " "], "reason": "a null or blank glob scopes nothing"}]}),
        encoding="utf-8")
    monkeypatch.setattr(static_tools, "SEMGREP_EXCLUDE_FILE", custom)
    assert static_tools.semgrep_rule_paths() == {"a.b.c": ("tests/*", "*.test.*"), "two.reasons": ("docs/*", "demo/*")}
    # a checkout that sits under a `tests` directory, or whose name looks like a test file, scopes nothing
    root = tmp_path / "tests" / "checkout.test.d" / "demo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    hits = [("a.b.c", f"{root}/tests/test_x.py"), ("a.b.c", f"{root}/src/app.py"), ("a.b.c", f"{root}/src/a.test.ts"),
            ("a.b.c", "/elsewhere/tests/test_y.py"), ("a.b.c", "../tests/test_z.py"), ("x.y.z", f"{root}/tests/t.py")]
    _semgrep_reports(monkeypatch, hits)

    def scan(with_root: bool) -> list[str]:
        # path scope reads whatever semgrep returned; name every hit so a named scan still
        # places a path inside or outside the repo instead of dropping it as unrequested
        found = static_tools.run_static_checks_on_files("demo", [path for _, path in hits],
                                                        root=str(root) if with_root else None)
        return [f.file_path for f in found if f.source == "semgrep"]

    assert scan(True) == [f"{root}/src/app.py", "/elsewhere/tests/test_y.py", "../tests/test_z.py",
                          f"{root}/tests/t.py"]
    # with no root an absolute path can't be placed inside the repo: reported (more findings, never fewer)
    assert f"{root}/tests/test_x.py" in scan(False) and f"{root}/src/a.test.ts" in scan(False)
    assert len(scan(False)) == len(hits)
    # `none` runs every rule everywhere, for a re-measure; a list of rules leaves the scopes alone
    monkeypatch.setenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", "none")
    assert static_tools.semgrep_rule_paths() == {} and len(scan(True)) == len(hits)
    monkeypatch.setenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", "p.q.r")
    assert static_tools.semgrep_rule_paths() == {"a.b.c": ("tests/*", "*.test.*"), "two.reasons": ("docs/*", "demo/*")}
    assert static_tools.semgrep_rule_paths(tmp_path / "gone.yaml") == {}


def test_absolute_semgrep_paths_are_kept_for_relative_targets_when_there_is_no_root(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Semgrep's JSON names files by absolute path. A named scan of relative targets with no root cannot
    place one against the other; dropping the hit reports zero findings and no error."""
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    _semgrep_reports(monkeypatch, [
        ("py.rule", "/repo/src/app.py"),
        ("py.other", "src/other.py"),
        ("py.abs-other", "/repo/src/other.py"),
        ("py.rel", "src/app.py"),
    ])

    def paths(file_paths: list[str]) -> set[str]:
        found = static_tools.run_static_checks_on_files("demo", file_paths, root=None)
        return {f.file_path for f in found if f.source == "semgrep"}

    # absolute semgrep output, relative targets, no root: kept, including a path we cannot prove is another file
    relative = paths(["src/app.py"])
    assert "/repo/src/app.py" in relative and "/repo/src/other.py" in relative
    assert "src/app.py" in relative and "src/other.py" not in relative
    # a relative path cannot be placed against absolute targets without a root: kept; a different absolute is not
    absolute = paths(["/repo/src/app.py"])
    assert {"/repo/src/app.py", "src/app.py", "src/other.py"} <= absolute
    assert "/repo/src/other.py" not in absolute


def test_non_literal_import_is_excluded_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """#653: 0 of the rule's 23 packs was an import of a name from outside, in 7 repos."""
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    rule = "python.lang.security.audit.non-literal-import.non-literal-import"
    assert f"--exclude-rule={rule}" in static_tools.semgrep_command("semgrep", ["/repo"])
    assert static_tools.dropped_rules()[rule].startswith("0 of 23 packs")


def test_the_env_override_replaces_the_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", " x.y.z, p.q.r ")
    assert static_tools.semgrep_excludes()[0] == ["x.y.z", "p.q.r"]
    monkeypatch.setenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", "none")
    assert static_tools.semgrep_excludes()[0] == []
    assert not any(a.startswith("--exclude-rule") for a in static_tools.semgrep_command("semgrep", ["/x"]))


def test_a_bare_string_entry_is_the_rule_or_glob_it_names(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A file written as ``rules: [python.lang.security.foo]`` names the rule in the entry itself. Reading only
    ``entry["id"]`` dropped it, so the rule kept running and the config mistake stayed invisible."""
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    custom = tmp_path / "exclude.yaml"
    custom.write_text(yaml.safe_dump({"rules": ["a.b.c", "  d.e.f  "], "paths": ["suite-rules/fixtures"],
                                      "rule_paths": [{"id": "a.b.c", "globs": ["*.test.*"], "reason": "scoped"}]}),
                      encoding="utf-8")
    monkeypatch.setattr(static_tools, "SEMGREP_EXCLUDE_FILE", custom)
    assert static_tools.semgrep_excludes() == (["a.b.c", "d.e.f"], ["suite-rules/fixtures"])
    cmd = static_tools.semgrep_command("semgrep", ["/repo"])
    assert "--exclude-rule=a.b.c" in cmd and "--exclude-rule=d.e.f" in cmd and "--exclude=suite-rules/fixtures" in cmd
    assert static_tools.semgrep_exclude_reasons() == {"a.b.c": "excluded by semgrep exclude config (no reason given)",
                                                     "d.e.f": "excluded by semgrep exclude config (no reason given)"}
    monkeypatch.setenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", "x.y.z")
    assert static_tools.semgrep_excludes() == (["x.y.z"], ["suite-rules/fixtures"])


def test_an_entry_that_names_no_id_or_glob_is_dropped_with_a_warning(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                                    caplog: pytest.LogCaptureFixture) -> None:
    """Whatever it is—a mapping without the key, a null, a list, a number—an entry that names no id or glob is
    left out; the warning is the only sign, or the exclusion would look applied while the rule kept running."""
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    custom = tmp_path / "exclude.yaml"
    custom.write_text(yaml.safe_dump({"rules": [{"reason": "no id at all"}, {"id": None, "reason": "a null id"},
                                                ["a.b.c"], 7],
                                      "paths": [{"reason": "no glob at all"}, None]}), encoding="utf-8")
    monkeypatch.setattr(static_tools, "SEMGREP_EXCLUDE_FILE", custom)
    with caplog.at_level(logging.WARNING, logger="auditor.static_tools"):
        assert static_tools.semgrep_excludes() == ([], [])
    assert caplog.text.count("names no id") == 4
    assert caplog.text.count("names no glob") == 2
    assert "a.b.c" in caplog.text, "the entry is named in the warning, so the mistake can be found"


def test_a_missing_exclude_file_excludes_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    assert static_tools.semgrep_excludes(tmp_path / "gone.yaml") == ([], [])


def test_unreadable_exclude_config_has_a_distinct_reason(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    config = tmp_path / "exclude.yaml"
    config.write_text("rules: [a.b.c,", encoding="utf-8")
    # semgrep_exclude_reasons calls semgrep_excludes first. Feed that call a readable
    # config, then let the function under test parse the malformed file itself.
    reads = iter(("rules:\n  - a.b.c\n", "rules: [a.b.c,"))
    original_read_text = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda path, **kwargs: next(reads) if path == config
                        else original_read_text(path, **kwargs))
    assert static_tools.semgrep_exclude_reasons(config) == {
        "a.b.c": "excluded by semgrep exclude config (config unreadable)"
    }


def test_a_test_reaching_the_registry_fails_fast_instead_of_stalling(tmp_path: Path, monkeypatch) -> None:
    # In validate_patch's sandbox (no network) the real semgrep stalled ~97 s fetching p/default, three times a run,
    # and put ai-code-auditor's suite past the validator's limit (#545). conftest refuses it at once.
    import time

    from tests.conftest import semgrep_registry_config

    fake = tmp_path / "semgrep"
    fake.write_text("#!/bin/sh\nsleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setattr(static_tools, "tool_path", lambda name: str(fake) if name == "semgrep" else None)
    monkeypatch.delenv("AI_AUDIT_SEMGREP_CONFIG", raising=False)
    t0 = time.monotonic()
    with pytest.raises(pytest.fail.Exception, match="local_semgrep_rules"):
        static_tools._run_semgrep("demo", [str(tmp_path)])
    assert time.monotonic() - t0 < 5
    for config, hit in (("p/default", True), ("r/python.x", True), ("auto", True), ("https://x/r.yml", True),
                        (str(tmp_path / "rules.yaml"), False)):
        assert bool(semgrep_registry_config(["/opt/semgrep/bin/semgrep", f"--config={config}", "--json"])) is hit
    assert semgrep_registry_config(["bandit", "--config=p/default"]) == ""


def test_the_registry_guard_sees_the_space_separated_and_short_config_forms() -> None:
    # Semgrep takes --config VALUE and -c VALUE as two argv elements, as well as --config=VALUE and -c=VALUE.
    # The guard in conftest must recognise each, or a registry fetch in those forms slips past it.
    from tests.conftest import semgrep_registry_config

    for cmd in (["semgrep", "--config", "p/python"], ["semgrep", "-c", "auto"], ["semgrep", "-c=p/default"],
                ["semgrep", "--json", "--config", "https://x/r.yml"]):
        assert semgrep_registry_config(cmd), cmd
    assert semgrep_registry_config(["semgrep", "--config", "/tmp/rules.yaml"]) == ""
    assert semgrep_registry_config(["semgrep", "-c", "rules/local.yaml"]) == ""
    assert semgrep_registry_config(["bandit", "-c", "p/default"]) == ""


def test_the_local_ruleset_flags_the_canary_where_semgrep_is_installed(local_semgrep_rules, tmp_path: Path) -> None:
    from auditor import watchdog

    target = tmp_path / "canary.py"
    target.write_text(watchdog.CANARY_PY, encoding="utf-8")
    if static_tools.tool_path("semgrep") is None:  # CI has no semgrep: the canary test there covers bandit alone
        assert static_tools._run_semgrep("demo", [str(target)]) == []
        return
    found = static_tools._run_semgrep("demo", [str(target)])
    assert found, "the local ruleset must flag the canary's shell=True call"
