"""A repo's ``exclude`` globs (config/ecosystem.yaml): test samples no scan pass reads as product code.

argus-ci's ``suite-rules/fixtures/<rule>/positive*.py`` must trigger the suite rules, so third-party semgrep
reported them as SSRF (24 false-positive packs). The model scan, every static pass and the diff audit skip them;
the rules.fixtures gate still runs ``check.py fixtures`` on them from the catalogue.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from auditor import static_tools
from auditor.config import RepoConfig, load_ecosystem_config
from auditor.contracts import Finding
from auditor.repo_auditor import drop_excluded
from auditor.repo_paths import excluded
from auditor.repo_scanner import scan_repo

FIXTURE = "suite-rules/fixtures/request-url-outbound/positive.py"
PRODUCT = "suite-rules/check.py"


def _argus_ci() -> RepoConfig:
    return next(r for r in load_ecosystem_config().repos if r.name == "argus-ci")


def test_argus_ci_excludes_its_suite_rules_fixtures_and_nothing_else() -> None:
    patterns = _argus_ci().exclude
    assert excluded(FIXTURE, patterns)
    assert excluded("suite-rules/fixtures/agpl-import/negative_ok.py", patterns)
    assert excluded("adr/fixtures/some-rule/positive.md", patterns)  # ADR linter samples, not product code
    for rel in (PRODUCT, "scripts/check_workflows.py", "suite-rules/_generate.py", "fixtures/x.py", "adr/lint.py"):
        assert not excluded(rel, patterns), rel


# Guard and checker fixtures: seeded bad code that must trigger its guard or checker (#655). The tests beside them,
# and fixtures that aren't a guard's, are scanned.
_FIXTURES = {
    "ai-code-auditor": (
        ("tests/fixtures/undecodable_input_guard/unguarded.py", True),
        ("tests/fixtures/path_traversal_guard/guarded.py", True),
        ("tests/fixtures/blind_except_guard/a/b.py", True),
        ("tests/fixtures/pack_awareness_drift/argus-iris/AGENTS.md", True),
        ("tests/fixtures/pack_awareness_drift/argus-iris/.cursor/rules/agent-coding-packs.mdc", True),
        ("tests/test_pack_awareness_drift.py", False),
        ("AGENTS.md", False),
        (".cursor/rules/agent-coding-packs.mdc", False),
        ("tests/fixtures/semgrep/canary.py", False),
        ("tests/fixtures/review_keys/corpus.py", False),
        ("tests/test_blind_except_guard.py", False),
        ("tests/fixtures_guard.py", False),
        ("auditor/guard.py", False),
    ),
    "agent-composer": (
        ("scripts/tests/fixtures/fail_open_flag_guard/unguarded.py", True),
        ("scripts/tests/fixtures/blocking_io_async_guard/guarded.py", True),
        ("scripts/tests/test_debug_print_guard.py", False),
        ("scripts/tests/_guard_scan.py", False),
        ("scripts/fixtures/x.py", False),
        ("tests/fixtures/x.py", False),
    ),
    "argus-ci": (
        ("scripts/fixtures/dockerfile-user/argus-cull-157-before.Dockerfile", True),
        ("scripts/fixtures/unpinned/argus-pkg-template-33-before.yml", True),
        ("scripts/fixtures/image-latest/argus-pkg-template-release.yml.jinja", True),
        ("scripts/check_dockerfile_user.py", False),
        ("scripts/test_check_dockerfile_user.py", False),
        ("scripts/fixtures-old/x.yml", False),
    ),
}


def test_guard_and_checker_fixtures_are_excluded_and_the_tests_beside_them_are_not() -> None:
    by_name = {r.name: r for r in load_ecosystem_config().repos}
    for name, cases in _FIXTURES.items():
        for rel, want in cases:
            assert excluded(rel, by_name[name].exclude) is want, (name, rel)


# Generated or synced copies. Each is scanned in the repo that owns it.
_COPIED = {
    "argus-assay": (
        ("web/vendor/dh/theme.css", True),
        ("web/public/dh-theme.js", True),
        ("fixture/frames/a/b.png", True),
        ("web/schema/mint-wire.schema.json", True),
        ("web/src/app.js", False),
    ),
    "argus-cull": (
        ("web/vendor/dh/a.js", True),
        ("web/public/dh-theme.js", True),
        ("web/content/curator/page.md", True),
        ("web/src/app.js", False),
    ),
    "argus-handbook": (
        ("web/vendor/dh/a.js", True),
        ("web/public/dh-theme.js", True),
        ("web/src/content/packages/mint/index.md", True),
        ("web/public/package-docs/mint/index.html", True),
        ("web/src/app.js", False),
    ),
    "argus-studio": (
        ("web/vendor/dh/a.js", True),
        ("web/public/dh-theme.js", True),
        ("schema/forge-parity.json", True),
        ("schema/forge-wire.schema.json", True),
        ("schema/own.json", False),
    ),
}
_DH_ONLY = (
    "argus-halo", "argus-lightbox", "argus-mask", "argus-proof", "argus-quarry",
    "argus-realms", "argus-safelight", "argus-sightline",
)


def test_synced_copies_are_excluded_and_product_code_is_not() -> None:
    by_name = {r.name: r for r in load_ecosystem_config().repos}
    for name, cases in _COPIED.items():
        for rel, want in cases:
            assert excluded(rel, by_name[name].exclude) is want, (name, rel)
    for name in _DH_ONLY:
        patterns = by_name[name].exclude
        assert excluded("web/vendor/dh/a.js", patterns)
        assert excluded("web/public/dh-theme.js", patterns)
        assert not excluded("web/src/app.js", patterns), name
        assert not excluded("web/public/dh-theme.jsx", patterns), name


@pytest.mark.parametrize(("rel", "want"), [
    ("suite-rules/fixtures/a/positive.py", True),
    ("./suite-rules/fixtures/a/positive.py", True),
    ("suite-rules/fixtures-old/a.py", False),
    ("other/suite-rules/fixtures/a.py", False),
    ("suite-rules/check.py", False),
])
def test_globs_match_the_whole_repo_relative_path(rel: str, want: bool) -> None:
    assert excluded(rel, ("suite-rules/fixtures/**",)) is want
    assert excluded(rel, ("suite-rules/fixtures",)) is want  # a bare directory covers what is below it


def test_no_globs_exclude_nothing() -> None:
    assert not excluded(FIXTURE, ())


def _tree(root: Path) -> Path:
    for rel in (FIXTURE, PRODUCT):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("import requests\n")
    return root


def test_the_model_scan_skips_excluded_files(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    repo = RepoConfig(name="argus-ci", path=str(root), exclude=_argus_ci().exclude)
    assert {p.relative_to(root).as_posix() for p in scan_repo(repo)} == {PRODUCT}
    # A subpath scan matches the globs from the repo root still.
    sub = RepoConfig(name="argus-ci", path=str(root), subpath="suite-rules", exclude=repo.exclude)
    assert {p.relative_to(root).as_posix() for p in scan_repo(sub)} == {PRODUCT}


def _finding(path: str, source: str) -> Finding:
    return Finding(id=f"{source}:x:{path}:1", type="security", severity="HIGH", repo="argus-ci", file_path=path,
                   line=1, title="python.flask.security.injection.ssrf-requests.ssrf-requests", description="",
                   evidence="", recommendation="", source=source)


def test_static_findings_on_excluded_files_are_dropped_whatever_path_form_the_tool_reports(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    found = [_finding(str(root / FIXTURE), "semgrep"), _finding(str(root / FIXTURE), "bandit"),
             _finding(FIXTURE, "suite_rules"), _finding(str(root / PRODUCT), "semgrep"), _finding(PRODUCT, "workaround")]
    kept = drop_excluded(found, str(root), _argus_ci().exclude)
    assert [(f.source, f.file_path) for f in kept] == [("semgrep", str(root / PRODUCT)), ("workaround", PRODUCT)]
    assert drop_excluded(found, str(root), ()) == found


def test_the_full_repo_audit_drops_static_findings_on_excluded_files(tmp_path: Path, monkeypatch) -> None:
    from auditor import repo_auditor

    root = _tree(tmp_path)

    class FakeLLM:
        unreviewed_files: set[str] = set()
        lease_events: list = []

        def __init__(self, **kw):
            pass

        def gpu_lease(self, name):
            import contextlib
            return contextlib.nullcontext()

        def analyze_code(self, unit, repo_path=None):
            return []

        def report_gpu_progress(self, *a, **k):
            pass

    monkeypatch.setattr(repo_auditor, "LLMClient", FakeLLM)
    monkeypatch.setattr(repo_auditor, "build_repo_briefing", lambda *a, **k: "")
    monkeypatch.setattr(repo_auditor, "run_static_checks", lambda name, path: [
        _finding(str(root / FIXTURE), "semgrep"), _finding(str(root / PRODUCT), "semgrep")])
    units, findings = repo_auditor.run_repo_audit(RepoConfig(name="argus-ci", path=str(root),
                                                             exclude=_argus_ci().exclude))
    assert [f.file_path for f in findings] == [str(root / PRODUCT)]
    assert all(u.file_path.endswith(PRODUCT) for u in units)


def test_a_diff_audit_never_scans_an_excluded_file(tmp_path: Path, monkeypatch) -> None:
    root = _tree(tmp_path)
    ran: list[list[str]] = []
    monkeypatch.setattr(static_tools, "_run_bandit", lambda name, files, **_: ran.append(list(files)) or [])
    monkeypatch.setattr(static_tools, "_run_semgrep", lambda name, files, **kw: [])
    import auditor.suite_rules as sr
    import auditor.workaround as wa
    monkeypatch.setattr(sr, "scan", lambda *a, **k: [])
    monkeypatch.setattr(wa, "scan", lambda *a, **k: [])
    static_tools.run_static_checks_on_files("argus-ci", [str(root / FIXTURE), str(root / PRODUCT)], root=str(root),
                                            exclude=_argus_ci().exclude)
    assert ran == [[str(root / PRODUCT)]]
    assert static_tools.run_static_checks_on_files("argus-ci", [str(root / FIXTURE)], root=str(root),
                                                   exclude=_argus_ci().exclude) == []
    assert all(str(root / FIXTURE) not in files for files in ran), ran  # every scanner stub returns []: check the calls


def test_excluded_normalizes_dotdot_segments_and_rejects_escaping_paths() -> None:
    """pack-ai-code-auditor-19ed2be90c: unnormalized '..' segments must not bypass exclude patterns, and
    paths escaping above the repo root or absolute paths must be treated as excluded."""
    patterns = ("suite-rules/fixtures/**",)
    assert excluded("suite-rules/../suite-rules/fixtures/x.py", patterns) is True
    assert excluded("a/../suite-rules/fixtures/sub/y.py", patterns) is True
    assert excluded("../secret.py", patterns) is True
    assert excluded("..", patterns) is True
    assert excluded("/etc/passwd", patterns) is True
    assert excluded("suite-rules/../suite-rules/check.py", patterns) is False
    assert excluded("/etc/passwd", ()) is False
