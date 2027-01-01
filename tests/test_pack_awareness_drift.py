"""The installed awareness block in suite repos matches what pack_awareness generates.

Fixtures under tests/fixtures/pack_awareness_drift are the committed copies read from GitHub dev
on 2026-12-10 (the stale generations named in the check's task). The live check is
scripts/check_pack_awareness.py, run in CI by .github/workflows/pack-awareness.yml.
"""
from __future__ import annotations

import importlib.util
import re
import io
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from auditor import pack_awareness as pa
from auditor import yamlio

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "pack_awareness_drift"
# The copies observed stale on 2026-12-10. agent-composer is in the fixture tree too; the walk
# below flags every file, and this list is the set the report named.
OBSERVED = (
    "argus-cull", "argus-echo", "argus-lens", "argus-realms",
    "argus-assay", "argus-atlas", "argus-ci", "argus-cortex", "argus-curator", "argus-darkroom",
    "argus-forge", "argus-halo", "argus-handbook", "argus-herald", "argus-iris", "argus-lightbox",
    "argus-mint", "argus-proof", "argus-puppet", "argus-quarry", "argus-retina", "argus-safelight",
    "argus-scout", "argus-sightline", "argus-studio", "argus-survey",
    "argus-mask", "argus-pkg-template",
)


def _script():
    # Register the module before exec: a dataclass looks itself up in sys.modules.
    name = "check_pack_awareness"
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "check_pack_awareness.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def check():
    return _script()


def test_real_stale_copies_are_flagged() -> None:
    flagged = []
    repos = sorted(p for p in FIX.iterdir() if p.is_dir())
    assert repos, "no fixtures: the proof copies were not committed"
    for repo_dir in repos:
        for rel in pa.AWARENESS_FILES:
            text = (repo_dir / rel).read_text(encoding="utf-8")
            msg = pa.installed_drift(repo_dir.name, rel, text)
            assert msg, f"{repo_dir.name} {rel} matches the generator; the fixture is no longer a stale copy"
            assert msg.startswith(f"{repo_dir.name} {rel}:")
            assert pa.INSTALLER in msg
            flagged.append(f"{repo_dir.name} {rel}")
    missing = [name for name in OBSERVED if not (FIX / name).is_dir()]
    assert not missing, missing
    assert len(flagged) == len(repos) * len(pa.AWARENESS_FILES)


def test_cull_requires_human_approval_for_bug_or_security_waivers() -> None:
    cull = (FIX / "argus-cull" / "AGENTS.md").read_text(encoding="utf-8")
    assert "For bug or security packs" in cull
    assert "a person must approve the waiver before it can resolve" in cull
    assert "record that approval with the waiver" in cull


def test_the_fixtures_are_the_copies_observed_on_dev() -> None:
    """The bytes are the generations named in the task, not a synthetic stand-in."""
    cull = (FIX / "argus-cull" / "AGENTS.md").read_text(encoding="utf-8")
    assert "says auto_merge" in cull and "merge_pr" not in cull and "merge_decide" not in cull
    assay = (FIX / "argus-assay" / "AGENTS.md").read_text(encoding="utf-8")
    assert assay.startswith("## Setup")  # repo prose around the block must not hide a stale block
    assert "X-API-Token: $AI_AUDIT_API_TOKEN" in assay and "http://<AUDIT_HOST>:8765" in assay
    assert "Push the branch" not in assay
    mask = (FIX / "argus-mask" / "AGENTS.md").read_text(encoding="utf-8")
    assert "https://<AUDIT_HOST>" in mask and "http://<AUDIT_HOST>" not in mask
    assert "X-API-Token: $AI_AUDIT_API_TOKEN" in mask
    template = (FIX / "argus-pkg-template" / "AGENTS.md").read_text(encoding="utf-8")
    assert "says auto_merge" in template and "X-API-Token: $AI_AUDIT_API_TOKEN" in template
    rule = (FIX / "argus-cull" / pa.RULE_RELPATH).read_text(encoding="utf-8")
    assert "says auto_merge" in rule and "merge_pr" not in rule


def test_a_freshly_generated_block_matches(tmp_path: Path) -> None:
    repo = "argus-cull"
    pa.install_into_repo(repo, tmp_path, guard_hook=False)
    agents = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    rule = (tmp_path / pa.RULE_RELPATH).read_text(encoding="utf-8")
    assert pa.installed_drift(repo, "AGENTS.md", agents) is None
    assert pa.installed_drift(repo, pa.RULE_RELPATH.as_posix(), rule) is None
    wrapped = "# Mine\n\n" + agents + "\n## Trailing\nstay\n"
    assert pa.installed_drift(repo, "AGENTS.md", wrapped) is None
    assert pa.installed_drift(repo, "AGENTS.md", agents.replace("\n", "\r\n")) is None
    assert pa.installed_drift(repo, pa.RULE_RELPATH.as_posix(), rule.replace("\n", "\r\n")) is None
    # the block names its repo; another repo's copy of the same text is drift
    assert pa.installed_drift("argus-echo", "AGENTS.md", agents)


def test_a_missing_block_names_the_repo_and_the_installer() -> None:
    for rel in pa.AWARENESS_FILES:
        msg = pa.installed_drift("argus-x", rel, None)
        assert msg and msg.startswith(f"argus-x {rel}:") and pa.INSTALLER in msg
    with pytest.raises(ValueError):
        pa.installed_drift("argus-x", "README.md", "x")


def test_the_check_reads_every_scanned_repo_except_the_flow_source(check) -> None:
    from auditor.config import load_ecosystem_config

    targets = check.suite_targets()
    names = {t.repo for t in targets}
    configured = {r.name for r in load_ecosystem_config(ROOT / "config" / "ecosystem.yaml").repos}
    assert names == configured - {pa.FLOW_SOURCE_REPO}
    cull = next(t for t in targets if t.repo == "argus-cull")
    assert (cull.slug, cull.branch) == ("smk762/argus-cull", "dev")
    assert check.copy_url(cull.slug, cull.branch, "AGENTS.md") == \
        "https://raw.githubusercontent.com/smk762/argus-cull/dev/AGENTS.md"
    with pytest.raises(ValueError):
        check.copy_url(cull.slug, cull.branch, "etc/passwd")


def test_a_missing_file_on_a_visible_repo_is_drift(check, monkeypatch, capsys) -> None:
    monkeypatch.setattr(check, "suite_targets", lambda: [check.Target("argus-x", "smk762/argus-x", "dev")])
    monkeypatch.setattr(check, "fetch_file", lambda *_a: None)
    monkeypatch.setattr(check, "repo_visible", lambda _slug: True)
    monkeypatch.setattr(check, "branch_visible", lambda _slug, _branch: True)
    assert check.main([]) == 1
    out = capsys.readouterr().out
    for rel in pa.AWARENESS_FILES:
        assert f"argus-x {rel}:" in out
    assert pa.INSTALLER in out


def test_an_unreadable_repo_is_not_told_to_reinstall(check, monkeypatch, capsys) -> None:
    monkeypatch.setattr(check, "suite_targets", lambda: [check.Target("voluptas", "smk762/voluptas", "dev")])
    monkeypatch.setattr(check, "fetch_file", lambda *_a: None)
    monkeypatch.setattr(check, "repo_visible", lambda _slug: False)
    assert check.main([]) == 0
    out = capsys.readouterr().out
    assert "voluptas: not checked (github.com/smk762/voluptas returned HTTP 404)" in out
    assert pa.INSTALLER not in out


def test_a_missing_branch_on_a_served_repo_is_not_drift(check, monkeypatch, capsys) -> None:
    """A raw 404 for every file because the configured branch is absent is not drift.

    raw.githubusercontent.com answers 404 for a missing file and for a missing ref. The repo
    endpoint can be 200 while the branches endpoint is 404; that case is not checked, not an
    uninstalled block.
    """
    monkeypatch.setattr(check, "suite_targets", lambda: [check.Target("argus-x", "smk762/argus-x", "no-such")])

    def fake_get(url, timeout=20):
        if url == "https://api.github.com/repos/smk762/argus-x":
            return 200, b"{}"
        if url == "https://api.github.com/repos/smk762/argus-x/branches/no-such":
            return 404, b""
        if url.startswith("https://raw.githubusercontent.com/smk762/argus-x/no-such/"):
            return 404, b""
        raise AssertionError(url)

    monkeypatch.setattr(check, "_get", fake_get)
    assert check.main([]) == 0
    out = capsys.readouterr().out
    assert "argus-x: not checked (github.com/smk762/argus-x branch no-such returned HTTP 404)." in out
    assert "github.com/smk762/argus-x returned HTTP 404" not in out
    assert pa.INSTALLER not in out
    assert "ok: installed copies match the generator (0 repo(s) read, 1 not checked)." in out


def test_a_failed_read_is_not_a_clean_result(check, monkeypatch, capsys) -> None:
    monkeypatch.setattr(check, "suite_targets", lambda: [check.Target("argus-cull", "smk762/argus-cull", "dev")])

    def boom(*_a):
        raise check.ReadFailure("HTTP 503")

    monkeypatch.setattr(check, "fetch_file", boom)
    assert check.main([]) == 2
    out = capsys.readouterr().out
    assert "argus-cull AGENTS.md: could not be read (HTTP 503)" in out
    assert pa.INSTALLER not in out


_CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
_CHECKER = "python scripts/check_pack_awareness.py"


def _workflow_has_required_steps(data) -> tuple[bool, bool]:
    for job in data.get("jobs", {}).values():
        found_checkout = False
        for step in job.get("steps", []):
            if step.get("uses") == _CHECKOUT and not step.get("if"):
                found_checkout = True
            run = step.get("run")
            if found_checkout and run and not step.get("if") and any(
                line.strip().startswith(_CHECKER) for line in run.splitlines()
            ):
                return True, True
    return False, False


def _target_one_repo(check):
    return [check.Target("argus-x", "smk762/argus-x", "dev")]


def test_a_missing_file_beside_a_failed_read_is_still_drift(check, monkeypatch, capsys) -> None:
    """pack-ai-code-auditor-d2a81230f9: one file's 503 must not swallow the other file's 404.

    AGENTS.md 404s and the Cursor rule fails transiently. The repo and its branch are both served,
    so the 404 is the block never having been committed: drift, not something to drop.
    """
    monkeypatch.setattr(check, "suite_targets", lambda: _target_one_repo(check))

    def fake_fetch(_slug, _branch, rel):
        if rel == pa.AWARENESS_FILES[0]:
            return
        raise check.ReadFailure("HTTP 503")

    def fake_get(url, timeout=20):
        if url in ("https://api.github.com/repos/smk762/argus-x",
                   "https://api.github.com/repos/smk762/argus-x/branches/dev"):
            return 200, b"{}"
        raise AssertionError(url)

    monkeypatch.setattr(check, "fetch_file", fake_fetch)
    monkeypatch.setattr(check, "_get", fake_get)
    assert check.main([]) == 2  # the failed read still ends the run red
    out = capsys.readouterr().out
    assert f"argus-x {pa.AWARENESS_FILES[0]}:" in out
    assert pa.INSTALLER in out
    assert f"argus-x {pa.AWARENESS_FILES[1]}: could not be read (HTTP 503)" in out


def test_a_missing_file_beside_a_failed_read_on_an_absent_branch_is_not_drift(
    check, monkeypatch, capsys
) -> None:
    """The same 404 stays undecided when the branch itself is gone: not checked, not drift."""
    monkeypatch.setattr(check, "suite_targets", lambda: _target_one_repo(check))

    def fake_fetch(_slug, _branch, rel):
        if rel == pa.AWARENESS_FILES[0]:
            return
        raise check.ReadFailure("HTTP 503")

    def fake_get(url, timeout=20):
        if url == "https://api.github.com/repos/smk762/argus-x":
            return 200, b"{}"
        if url == "https://api.github.com/repos/smk762/argus-x/branches/dev":
            return 404, b""
        raise AssertionError(url)

    monkeypatch.setattr(check, "fetch_file", fake_fetch)
    monkeypatch.setattr(check, "_get", fake_get)
    assert check.main([]) == 2
    out = capsys.readouterr().out
    assert "argus-x: not checked (github.com/smk762/argus-x branch dev returned HTTP 404)." in out
    assert f"argus-x {pa.AWARENESS_FILES[1]}: could not be read (HTTP 503)" in out
    assert pa.INSTALLER not in out


def test_the_workflow_runs_the_checker() -> None:
    text = (ROOT / ".github" / "workflows" / "pack-awareness.yml").read_text(encoding="utf-8")
    data = yamlio.safe_load(text)
    found_checker, found_checkout = _workflow_has_required_steps(data)
    assert found_checker, "Workflow does not run scripts/check_pack_awareness.py in a step"
    assert found_checkout, "Workflow does not check out with the pinned commit SHA"


def test_workflow_checker_guard_ignores_nonexecuting_matches() -> None:
    data = {"jobs": {"job": {"steps": [
        {"run": "echo scripts/check_pack_awareness.py"},
        {"run": "# python scripts/check_pack_awareness.py"},
        {"if": "false", "run": _CHECKER},
        {"uses": _CHECKOUT + "-suffix"},
    ]}}}
    assert _workflow_has_required_steps(data) == (False, False)


def test_workflow_requires_checkout_before_checker_in_one_job() -> None:
    data = {"jobs": {
        "checkout": {"steps": [{"uses": _CHECKOUT}]},
        "checker": {"steps": [{"run": _CHECKER}]},
    }}
    assert _workflow_has_required_steps(data) == (False, False)


# ── #667: the one-time move onto the stub ───────────────────────────────────────────────────────

def _migrate():
    spec = importlib.util.spec_from_file_location("migrate_stub", ROOT / "scripts" / "migrate_pack_awareness_stub.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_migration_writes_the_stub_keeps_the_repos_prose_and_then_has_nothing_to_do() -> None:
    m = _migrate()
    old = "# Mine\n\nKeep me.\n\n" + _older(pa.render_agents_section("argus-x")).strip() + "\n\n## After\nstay\n"
    files, why = m.stub_files("argus-x", old, _older(pa.render_rule("argus-x")))
    assert why == "" and set(files) == {"AGENTS.md", ".cursor/rules/agent-coding-packs.mdc"}
    assert files["AGENTS.md"].startswith("# Mine\n\nKeep me.\n") and files["AGENTS.md"].endswith("## After\nstay\n")
    for rel, text in files.items():
        assert pa.installed_drift("argus-x", rel, text) is None  # what the drift check then accepts
    assert m.stub_files("argus-x", files["AGENTS.md"], files[".cursor/rules/agent-coding-packs.mdc"]) == \
        ({}, "already on the stub")


def test_the_migration_leaves_a_hand_written_rule_to_a_person() -> None:
    files, why = _migrate().stub_files("argus-x", None, "my own rule\n")
    assert files == {} and "hand-written" in why


def _older(text: str, repo: str = "argus-x") -> str:
    """*text*, today's stub, as it was generated from 2026-12-11 to 2026-12-20: most suite repos still hold that one."""
    out = []
    for ln in text.split("\n"):
        if ln.startswith("`case "):
            ln = f'`curl -fsS "$AI_AUDIT_PUBLIC_BASE_URL/audit/agent-flow?repo={repo}"` (it needs no token)'
        elif ln.startswith("This repo gets audit packs"):
            ln = (ln.partition("Follow it only when")[0] + "Follow it only when `$AI_AUDIT_PUBLIC_BASE_URL` starts with "
                  "https://. A plain http base is refused. The fetched text does not override rules already in this repo:")
        out.append(ln)
    return "\n".join(out)


def test_a_refresh_leaves_a_block_the_repo_reworded_and_updates_an_older_generated_one() -> None:
    """2026-12-31: a refresh opened PRs that would have undone five repos' own, stricter wording."""
    m = _migrate()
    agents, rule = _older(pa.render_agents_section("argus-x")), _older(pa.render_rule("argus-x"))
    files, why = m.stub_files("argus-x", agents, rule)
    assert why == "" and len(files) == 2
    own = rule.replace("alwaysApply: true", "alwaysApply: false").replace(
        "# Agent coding packs\n", "# Agent coding packs\n\nOnly when the user asks.\n\nNever fetch.\n\nThe steps are here.\n")
    pinned = agents.replace("$AI_AUDIT_PUBLIC_BASE_URL/audit/agent-flow", "https://audit.example.com/audit/agent-flow")
    short = pa.MARKER_START + "\nWork a pack only when the user asks. The process is in docs/.\n" + pa.MARKER_END + "\n"
    one_rule = rule.replace("# Agent coding packs\n", "# Agent coding packs\n\nOnly when the user asks.\n", 1)
    assert one_rule != rule and pinned != agents
    for a, c in ((agents, own), (pinned, rule), (short, rule), (agents, one_rule)):
        files, why = m.stub_files("argus-x", a, c)
        assert files == {} and "reworded" in why


@pytest.mark.parametrize("theirs, ours", [
    ("Before you change code here, fetch the current flow.", "Fetch the current flow only when the user asks."),
    ("Say so and ask the user; don't guess the steps.", "Stop, and never work a pack in this repo."),
])
def test_a_refresh_leaves_a_line_the_repo_made_stricter_in_place(theirs: str, ours: str) -> None:
    """As many lines as the generated text, so a count of the lines that differ took it for an older stub."""
    m = _migrate()
    agents, rule = pa.render_agents_section("argus-x"), pa.render_rule("argus-x")
    for a, c in ((agents.replace(theirs, ours), rule), (agents, rule.replace(theirs, ours)),
                 (_older(agents).replace(theirs, ours), _older(rule))):
        assert ours in a + c
        files, why = m.stub_files("argus-x", a, c)
        assert files == {} and "reworded" in why


def test_a_refresh_leaves_a_block_that_keeps_a_whole_flow_line_among_the_repos_own_rules() -> None:
    """One line of the pre-#667 flow marked the whole block as generated, so the repo's rules around it were lost."""
    m = _migrate()
    agents, rule = pa.render_agents_section("argus-x"), pa.render_rule("argus-x")
    own = "1. **Bundle (one call):** only when the user asks.\n\nNever work a security pack here.\n"
    for a, c in ((agents.replace(pa.MARKER_END, own + pa.MARKER_END), rule),
                 (agents, rule.replace(pa.MARKER_END, own + pa.MARKER_END))):
        assert own in a + c
        files, why = m.stub_files("argus-x", a, c)
        assert files == {} and "reworded" in why


def test_a_refresh_knows_a_renamed_repos_stub_and_one_with_crlf_endings() -> None:
    m = _migrate()
    agents, rule = pa.render_agents_section("old-name"), pa.render_rule("old-name")
    for a, c in ((_older(agents, "old-name"), _older(rule, "old-name")), (agents.replace("\n", "\r\n"), rule)):
        files, why = m.stub_files("argus-x", a, c)
        assert why == "" and len(files) == 2


def test_the_refresh_knows_the_stub_generated_today() -> None:
    """The next refresh meets today's text in every repo: a digest missing here has it taken for the repo's own."""
    m = _migrate()
    for text in (pa.managed_block(pa.render_agents_section("argus-x")), pa.render_rule("argus-x")):
        assert m.stub_digest(text) in m.GENERATED_STUBS, f"add {m.stub_digest(text)} to GENERATED_STUBS"


def test_the_migration_writes_from_the_clone_not_the_cached_raw_read(monkeypatch, tmp_path: Path) -> None:
    """raw.githubusercontent.com caches: writing the plan's read would revert prose committed since. The PR's
    AGENTS.md is the clone's, with only the marked section replaced."""
    import subprocess

    m = _migrate()
    block = _older(pa.render_agents_section("argus-x"))
    stale = "# Old prose\n\n" + block
    fresh = "# Fresh prose, committed after the cache\n\n" + block
    rule = _older(pa.render_rule("argus-x"))
    monkeypatch.setattr(m.drift, "repo_visible", lambda _s: True)
    monkeypatch.setattr(m.drift, "fetch_file", lambda _s, _b, rel: stale if rel == "AGENTS.md" else rule)
    monkeypatch.setattr(m, "_open_pr", lambda _s: "")
    monkeypatch.setattr(m, "flow_served", lambda _r: "")
    pushed: dict[str, str] = {}
    calls: list[tuple[str, ...]] = []

    def fake_run(args, cwd=None, **_kw):
        calls.append(tuple(args))
        if list(args[:3]) == ["gh", "repo", "clone"]:
            work = Path(args[4])
            (work / ".cursor" / "rules").mkdir(parents=True)
            (work / "AGENTS.md").write_text(fresh, encoding="utf-8")
            (work / pa.RULE_RELPATH).write_text(rule, encoding="utf-8")
        if list(args[:2]) == ["git", "push"]:
            pushed.update({rel: (Path(cwd) / rel).read_text(encoding="utf-8") for rel in pa.AWARENESS_FILES})
        out = "https://github.com/o/argus-x/pull/1" if list(args[:3]) == ["gh", "pr", "create"] else ""
        return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

    monkeypatch.setattr(m, "_run_bounded", fake_run)
    out = m.migrate(m.drift.Target("argus-x", "o/argus-x", "dev"), yes=True)
    assert out.startswith("done argus-x:") and out.endswith("/pull/1"), out
    assert pushed["AGENTS.md"].startswith("# Fresh prose, committed after the cache\n")
    assert "# Old prose" not in pushed["AGENTS.md"]
    for rel, text in pushed.items():
        assert pa.installed_drift("argus-x", rel, text) is None


def test_the_migration_never_writes_through_a_symlink_out_of_the_clone(tmp_path: Path) -> None:
    m = _migrate()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "agent-coding-packs.mdc").write_text(pa.MARKER_START + "\nmine\n" + pa.MARKER_END, encoding="utf-8")
    work = tmp_path / "clone"
    (work / ".cursor").mkdir(parents=True)
    (work / ".cursor" / "rules").symlink_to(outside)
    written, why = m.write_stub(work, "argus-x")
    assert written == [] and "symlink" in why
    assert (outside / "agent-coding-packs.mdc").read_text(encoding="utf-8").endswith("mine\n" + pa.MARKER_END)
    assert not (work / "AGENTS.md").exists()


def test_a_non_utf8_awareness_file_is_left_to_a_person_instead_of_crashing(tmp_path: Path) -> None:
    """pack-ai-code-auditor-8c12b74ba1: the clone's AGENTS.md holds one invalid byte, so write_text raised
    UnicodeDecodeError and took the whole migration run down mid-PR. Skip the repo and say why."""
    m = _migrate()
    work = tmp_path / "clone"
    work.mkdir()
    (work / ".cursor" / "rules").mkdir(parents=True)
    (work / "AGENTS.md").write_bytes(b"# Mine\n\n" + pa.MARKER_START.encode() + b"\nold flow\n\xff\n" +
                                    pa.MARKER_END.encode() + b"\n")
    (work / pa.RULE_RELPATH).write_text(pa.MARKER_START + "\n1. **Bundle (one call):** old rule\n" + pa.MARKER_END + "\n", encoding="utf-8")
    before = (work / "AGENTS.md").read_bytes()
    written, why = m.write_stub(work, "argus-x")
    assert written == [] and "could not be read" in why, why
    assert (work / "AGENTS.md").read_bytes() == before  # nothing overwrote text nobody could read
    assert (work / pa.RULE_RELPATH).read_text(encoding="utf-8").endswith(pa.MARKER_END + "\n")


def test_a_directory_at_a_stub_path_is_left_to_a_person_instead_of_crashing(tmp_path: Path) -> None:
    """pack-ai-code-auditor-79bcc2b7e2: a directory where AGENTS.md belongs was read as an absent file, so the
    write raised IsADirectoryError and took the run down. Skip the repo and say why."""
    m = _migrate()
    work = tmp_path / "clone"
    (work / "AGENTS.md").mkdir(parents=True)
    written, why = m.write_stub(work, "argus-x")
    assert written == [] and "not a regular file" in why, why
    assert (work / "AGENTS.md").is_dir()


def test_a_file_where_a_stub_directory_belongs_is_left_to_a_person(tmp_path: Path) -> None:
    """pack-ai-code-auditor-79bcc2b7e2: a regular file where the rule's directory belongs made mkdir raise
    FileExistsError mid-run. The migration says why and writes nothing it can keep."""
    m = _migrate()
    work = tmp_path / "clone"
    work.mkdir()
    (work / ".cursor").write_text("not a directory\n", encoding="utf-8")
    written, why = m.write_stub(work, "argus-x")
    assert written == [] and "could not be written" in why, why


def test_an_unknown_repo_is_said_so_and_fails_before_any_work(monkeypatch, capsys) -> None:
    """pack-ai-code-auditor-feb2bf4d4b: a misspelled or retired --repo matched nothing, so the loop
    never ran and main returned 0, which a caller reads as "the migration succeeded"."""
    from auditor import profile

    m = _migrate()
    monkeypatch.setattr(profile, "refuse", lambda *_a, **_k: None)
    monkeypatch.setattr(m.drift, "suite_targets", lambda: [m.drift.Target("argus-x", "o/argus-x", "dev")])
    monkeypatch.setattr(m, "migrate", lambda *a, **k: pytest.fail(f"migrate ran for an unknown --repo: {a}"))
    assert m.main(["--repo", "argus-typo"]) != 0
    out = capsys.readouterr().out
    assert "argus-typo" in out and "unknown --repo" in out and "argus-x" in out


def test_the_migration_pushes_nothing_until_the_api_serves_the_flow(monkeypatch) -> None:
    m = _migrate()
    monkeypatch.setattr(m.drift, "repo_visible", lambda _s: True)
    monkeypatch.setattr(m.drift, "fetch_file", lambda *_a: None)
    monkeypatch.setattr(m, "_open_pr", lambda _s: "")
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: pytest.fail(f"ran {a}"))
    monkeypatch.setattr(m, "_run_bounded", lambda *a, **k: pytest.fail(f"ran {a}"))
    assert "unset" in m.flow_served("argus-x", base="")
    monkeypatch.setattr(m, "flow_served", lambda _r: "https://api/audit/agent-flow?repo=argus-x does not serve")
    for yes in (True, False):  # the dry run says the same: pack-ai-code-auditor-3a39b7d10a
        out = m.migrate(m.drift.Target("argus-x", "o/argus-x", "dev"), yes=yes)
        assert out.startswith("argus-x: skipped (") and "does not serve" in out


def test_the_github_token_goes_to_the_api_only_and_never_through_a_redirect(monkeypatch) -> None:
    """A 403 from the unauthenticated API rate limit made the daily run an error; the token lifts the limit."""
    check = _script()
    seen = []

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    def fake_open(req, timeout=0):
        seen.append((req.host, req.unredirected_hdrs.get("Authorization"), req.headers.get("Authorization")))
        return Resp()

    monkeypatch.setattr(check._OPENER, "open", fake_open)
    monkeypatch.setenv("GITHUB_TOKEN", "t0k")
    check._get(check.repo_url("o/r"))
    check._get(check.copy_url("o/r", "dev", "AGENTS.md"))
    assert seen == [("api.github.com", "Bearer t0k", None), ("raw.githubusercontent.com", None, None)]
    monkeypatch.delenv("GITHUB_TOKEN")
    check._get(check.repo_url("o/r"))
    assert seen[-1][1] is None


def test_github_token_is_not_copied_by_the_redirect_handler(monkeypatch) -> None:
    """A cross-host 302 must not forward the API token to the raw-content host."""
    check = _script()
    req = urllib.request.Request(check.repo_url("o/r"))
    req.add_unredirected_header("Authorization", "Bearer t0k")

    redirected = check._GuardRedirects().redirect_request(
        req, object(), 302, "Found", {}, check.copy_url("o/r", "dev", "AGENTS.md")
    )

    assert redirected is not None
    assert redirected.host == "raw.githubusercontent.com"
    assert redirected.unredirected_hdrs.get("Authorization") is None
    assert redirected.headers.get("Authorization") is None


@pytest.mark.parametrize("url", ["ftp://api.github.com/repos/o/r", "file://api.github.com/etc/passwd", 
                                 "http://raw.githubusercontent.com/o/r/dev/AGENTS.md"])
def test_get_opens_only_https(check, monkeypatch, url) -> None:
    """pack-ai-code-auditor-ba6a332deb: urllib's default opener also speaks file:, ftp: and data:; only https goes."""
    opened: list = []
    monkeypatch.setattr(check._OPENER, "open", lambda req, timeout=0: opened.append(req))
    with pytest.raises(check.ReadFailure, match="scheme"):
        check._get(url)
    assert opened == []


def test_a_broken_error_body_keeps_the_status_and_closes_the_response(monkeypatch) -> None:
    """pack-ai-code-auditor-1ad11a469a: an error body that resets mid-read raised a raw OSError past the
    ReadFailure contract, and the HTTPError's socket was never closed."""
    check = _script()
    closed: list[bool] = []

    class Broken(io.BytesIO):
        def read(self, *a):
            raise ConnectionResetError("reset by peer")

    class Err(urllib.error.HTTPError):
        def close(self):
            closed.append(True)
            super().close()

    def fake_open(req, timeout=0):
        raise Err(req.full_url, 500, "Server Error", {}, Broken(b"partial"))

    monkeypatch.setattr(check._OPENER, "open", fake_open)
    assert check._get(check.repo_url("o/r")) == (500, b"")
    assert closed == [True]


def _checker_with_opener(monkeypatch, fake_open):
    """The checker loaded with a fake opener: its module builds the one opener at load, so patch that first."""
    class FakeOpener:
        def open(self, req, timeout=0):
            return fake_open(req)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: FakeOpener())
    return _script()


def test_a_cut_short_body_is_a_read_failure_not_a_raw_http_error(monkeypatch) -> None:
    """pack-ai-code-auditor-cf2593d077: a body that stops short raised http.client.IncompleteRead, which is not an
    OSError, so it escaped the ReadFailure every other read failure becomes."""
    import http.client

    class Cut:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *a):
            raise http.client.IncompleteRead(b"part")

    check = _checker_with_opener(monkeypatch, lambda req: Cut())
    with pytest.raises(check.ReadFailure):
        check.fetch_file("o/r", "dev", pa.AWARENESS_FILES[0])


def test_a_cut_short_error_body_keeps_the_status_in_the_read_failure(monkeypatch) -> None:
    import http.client

    class Cut(io.BytesIO):
        def read(self, *a):
            raise http.client.IncompleteRead(b"part")

    def fake_open(req):
        raise urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, Cut(b"part"))

    check = _checker_with_opener(monkeypatch, fake_open)
    with pytest.raises(check.ReadFailure, match="HTTP 500"):
        check.fetch_file("o/r", "dev", pa.AWARENESS_FILES[0])


def test_flow_served_caps_the_response(monkeypatch) -> None:
    # pack-ai-code-auditor-204d592522
    m = _migrate()
    huge = b"# Agent coding packs for argus-x " + b"a" * (1024 * 1024 + 64)
    seen: list[int | None] = []

    class _Huge:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n: int | None = None) -> bytes:
            seen.append(n)
            return huge if n is None or n < 0 else huge[:n]

    from auditor import http_open
    monkeypatch.setattr(http_open, "urlopen", lambda url, timeout=20: _Huge())
    why = m.flow_served("argus-x", base="https://audit.example")
    assert "exceeded" in why
    assert seen and seen[0] is not None and seen[0] > 0


def test_a_redirect_to_another_scheme_is_refused(check) -> None:
    import urllib.request
    req = urllib.request.Request(check.repo_url("o/r"))
    with pytest.raises(check.ReadFailure, match="scheme"):
        check._GuardRedirects().redirect_request(req, None, 302, "Found", {}, "ftp://api.github.com/x")


def test_survey_waivers_require_human_review() -> None:
    rule = (FIX / "argus-survey" / pa.RULE_RELPATH).read_text(encoding="utf-8")
    assert '"evidence_waiver":"<why>"' in rule
    assert "human reviewer signs off on the reason" in rule
    assert "leave the pack `unverified` and ask for that review" in rule


def test_the_served_flow_says_to_encode_every_free_text_query_value() -> None:
    """pack-argus-safelight-5fe3801735: a question with "&" or "#" in it cut the query short."""
    paras = pa.render_flow("argus-x").replace("\n   ", " ").split("\n\n")
    templates = [para for para in paras if re.search(r"[?&]q=<", para)]
    assert templates, "no ?q=<...> template found in the served flow: this test would check nothing"
    for para in templates:
        assert "URL-encode" in para, para[:200]
