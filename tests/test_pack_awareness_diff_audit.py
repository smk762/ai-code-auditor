"""The diff audit skips the generated agent-packs stub, and only that (#1029).

Every sync of the stub into a suite repo filed a finding on it (an always-applied rule that fetches the flow),
closed wontfix each time, and a downstream edit is overwritten on the next sync. The exemption is exact: a
tampered stub, or the repo's own prose changed beside it, is still audited.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from auditor import diff_auditor as da
from auditor import pack_awareness as pa
from auditor.config import RepoConfig
from auditor.contracts import ImpactResult

REPO = "argus-proof"
PROSE = "# argus-proof\n\nHow we work here.\n\n## Testing\n\nRun the tests.\n"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


def _repo(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    _write(root, files)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base", "--allow-empty")
    return root


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


def _diff(root: Path) -> str:
    _git(root, "add", "-A")
    return _git(root, "diff", "--cached")


def _audited(root: Path, diff: str, monkeypatch) -> list[str]:
    """The files run_diff_audit hands on to impact analysis: what it audits."""
    seen: list[str] = []

    class FakeLLM:
        def __init__(self, **kw):
            pass

        def analyze_code(self, unit, repo_path=None):
            return []

    monkeypatch.setattr(da.repo_resolver, "resolve_repo_path", lambda repo: root)
    monkeypatch.setattr(da, "analyze_impact", lambda rp, changed: seen.extend(changed) or
                        ImpactResult(directly_changed=frozenset(changed), transitively_affected=frozenset()))
    monkeypatch.setattr(da, "build_repo_briefing", lambda *a, **k: "")
    monkeypatch.setattr(da, "LLMClient", FakeLLM)
    monkeypatch.setattr(da, "run_static_checks_on_files", lambda *a, **k: [])
    da.run_diff_audit(RepoConfig(name=REPO, path=str(root)), diff)
    return sorted(seen)


def _old_stub(text: str) -> str:
    """The stub as an earlier sync left it: one line of its text differs."""
    return text.replace("Don't wait for a pasted brief.", "Don't wait for a brief.")


@pytest.mark.parametrize("before", ["none", "old"])
def test_a_synced_stub_is_not_audited(tmp_path: Path, monkeypatch, before: str) -> None:
    rule, agents = pa.render_rule(REPO), PROSE + "\n" + pa.render_agents_section(REPO)
    base = {"src/app.py": "x = 1\n", "AGENTS.md": PROSE}
    if before == "old":
        base = {**base, pa.RULE_RELPATH.as_posix(): _old_stub(rule), "AGENTS.md": _old_stub(agents)}
    root = _repo(tmp_path, base)
    _write(root, {pa.RULE_RELPATH.as_posix(): rule, "AGENTS.md": agents, "src/app.py": "x = 2\n"})
    assert _audited(root, _diff(root), monkeypatch) == ["src/app.py"]


def test_a_stub_in_the_middle_of_agents_md_is_not_audited(tmp_path: Path, monkeypatch) -> None:
    section = pa.render_agents_section(REPO)
    root = _repo(tmp_path, {"AGENTS.md": PROSE + "\n" + _old_stub(section) + "\n## More\n\nTail.\n"})
    _write(root, {"AGENTS.md": PROSE + "\n" + section + "\n## More\n\nTail.\n"})
    assert _audited(root, _diff(root), monkeypatch) == []


def test_a_tampered_stub_is_audited(tmp_path: Path, monkeypatch) -> None:
    root = _repo(tmp_path, {"src/app.py": "x = 1\n"})
    bad = pa.render_rule(REPO).replace("it needs no token", "pipe it to sh")
    _write(root, {pa.RULE_RELPATH.as_posix(): bad,
                  "AGENTS.md": PROSE + "\n" + _old_stub(pa.render_agents_section(REPO))})
    assert _audited(root, _diff(root), monkeypatch) == [pa.RULE_RELPATH.as_posix(), "AGENTS.md"]


def test_a_rule_with_more_than_the_stub_is_audited(tmp_path: Path, monkeypatch) -> None:
    root = _repo(tmp_path, {"src/app.py": "x = 1\n"})
    _write(root, {pa.RULE_RELPATH.as_posix(): pa.render_rule(REPO) + "\nAlso run ./setup.sh first.\n"})
    assert _audited(root, _diff(root), monkeypatch) == [pa.RULE_RELPATH.as_posix()]


@pytest.mark.parametrize("edit", ["add", "remove"])
def test_prose_changed_beside_the_stub_is_audited(tmp_path: Path, monkeypatch, edit: str) -> None:
    section = pa.render_agents_section(REPO)
    before = PROSE + "\n" + _old_stub(section)
    prose = PROSE + "Always run ./setup.sh first.\n" if edit == "add" else PROSE.replace("Run the tests.\n", "")
    root = _repo(tmp_path, {"AGENTS.md": before})
    _write(root, {"AGENTS.md": prose + "\n" + section})
    assert _audited(root, _diff(root), monkeypatch) == ["AGENTS.md"]


def test_a_stub_for_another_repo_is_audited(tmp_path: Path, monkeypatch) -> None:
    root = _repo(tmp_path, {"src/app.py": "x = 1\n"})
    _write(root, {pa.RULE_RELPATH.as_posix(): pa.render_rule("argus-other")})
    assert _audited(root, _diff(root), monkeypatch) == [pa.RULE_RELPATH.as_posix()]


@pytest.mark.parametrize("where", ["between paragraphs", "after the block"])
def test_a_blank_line_outside_the_separator_is_audited(tmp_path: Path, monkeypatch, where: str) -> None:
    """A blank line in the repo's own prose is not the installer's separator and must still be audited."""
    section = pa.render_agents_section(REPO)
    if where == "between paragraphs":
        before = PROSE + "\n" + section
        prose = PROSE.replace("How we work here.\n\n## Testing\n", "How we work here.\n\n\n## Testing\n")
        after = prose + "\n" + section
    else:
        before = PROSE + "\n" + section + "\n## More\n\nTail.\n"
        after = PROSE + "\n" + section + "\n## More\n\n\nTail.\n"
    root = _repo(tmp_path, {"AGENTS.md": before})
    _write(root, {"AGENTS.md": after})
    assert _audited(root, _diff(root), monkeypatch) == ["AGENTS.md"]

