"""#921: a pass that scopes a forge query to the suite's repos never reads "no mirrors" as "every repo".

``repo_paths.suite_repos`` raises when the mirrors config can't be read or lists no mirror; the agent-PR fetch
(trust metrics) and the awaiting-evidence pass then refuse or skip, said why, instead of widening to every repo
under the owner. ``mirror_paths`` stays lenient for passes that walk the mirrors.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from auditor import awaiting_evidence as ae
from auditor import repo_paths
from auditor import trust_metrics as tm
from auditor.repo_paths import MirrorsUnreadable

ROOT = Path(__file__).resolve().parents[1]

# #921: ``mirror_paths(...) or None`` makes an empty mirror set mean "no filter". The call, a wrapper such as
# ``set(...)``, and the ``or None`` may sit on different lines. Bounded so a later unrelated ``or None`` is not a hit.
_MIRROR_OR_NONE = re.compile(
    r"\bmirror_paths\((?:[^()]|\([^()]*\))*\)(?:\s*\))*\s*or\s+None\b"
)


def _mirror_or_none_lines(text: str) -> list[int]:
    """1-based lines where ``mirror_paths(...)`` falls back to ``or None``, including when that is split across lines."""
    return [text.count("\n", 0, m.start()) + 1 for m in _MIRROR_OR_NONE.finditer(text)]


CONFIGS = {
    "broken_yaml": "mirrors: [oops\n",
    "not_a_mapping": "- a list\n",
    "mirrors_not_a_list": "mirrors: {name: x}\n",
    "no_mirror": "mirrors: []\n",
    "empty_file": "",
}


@pytest.fixture(params=sorted(CONFIGS) + ["missing"])
def bad_mirrors(request, tmp_path: Path) -> Path:
    p = tmp_path / "repo_mirrors.yaml"
    if request.param != "missing":
        p.write_text(CONFIGS[request.param])
    return p


def test_suite_repos_refuses_an_unreadable_or_empty_config_and_mirror_paths_stays_lenient(bad_mirrors: Path) -> None:
    with pytest.raises(MirrorsUnreadable):
        repo_paths.suite_repos(bad_mirrors)
    assert repo_paths.mirror_paths(bad_mirrors) == {}


def test_suite_repos_names_the_mirrors(tmp_path: Path) -> None:
    p = tmp_path / "repo_mirrors.yaml"
    p.write_text(f"mirrors:\n  - {{name: a, path: {tmp_path}/a}}\n  - {{name: b, path: {tmp_path}/b}}\n  - {{name: c}}\n")
    assert repo_paths.suite_repos(p) == {"a", "b"}


def test_the_agent_pr_refresh_refuses_rather_than_list_every_repo(bad_mirrors: Path, monkeypatch) -> None:
    import auditor.pr_intel

    asked: list[str] = []
    monkeypatch.setattr(auditor.pr_intel, "github_graphql", lambda tok: lambda q, v: asked.append(v.get("q")) or {})
    with pytest.raises(MirrorsUnreadable):
        tm.refresh_prs(bad_mirrors.parent, token="tok", mirrors_path=bad_mirrors)
    assert asked == []


def test_no_repos_searches_no_repo() -> None:
    asked: list[str] = []
    assert tm.fetch_agent_prs(lambda q, v: asked.append(v.get("q")) or {}, "o", repos=set()) == []
    assert asked == []


def test_awaiting_evidence_skips_rather_than_revalidate_every_labelled_pr(tmp_path: Path, monkeypatch) -> None:
    class Hub:
        def open_prs(self, owner, label):
            raise AssertionError("no PR is listed without the suite's repos")

    def unreadable(path=None):
        raise MirrorsUnreadable("the mirrors config can't be read: test")

    monkeypatch.setattr(repo_paths, "suite_repos", unreadable)
    rep = ae.run(tmp_path, hub=Hub(), post=lambda *a, **k: {})
    assert rep["skipped"].startswith("the mirrors config") and rep["outcomes"] == [] and rep["counts"] == {}
    monkeypatch.setattr(ae, "run", lambda *a, **k: rep)
    assert ae.run_quietly(tmp_path) == {"skipped": rep["skipped"]}


def test_no_pass_turns_an_empty_mirror_set_into_no_filter() -> None:
    """The #921 form: ``mirror_paths(...) or None`` makes "no mirrors" mean every repo, even when the call and the
    fallback are split across lines. Scope to ``suite_repos`` instead. Every first-party file is read, as the
    waiver ratchet does."""
    from tests.repo_files import repo_files

    me = Path(__file__).resolve()
    hits = [f"{p.relative_to(ROOT)}:{n}" for p in repo_files("*.py") if p.resolve() != me
            and "fixtures" not in p.relative_to(ROOT).parts
            for n in _mirror_or_none_lines(p.read_text(encoding="utf-8", errors="replace"))]
    assert not hits, f"no mirrors read as every repo (#921): use repo_paths.suite_repos: {hits}"


def test_the_guard_sees_the_nested_and_wrapped_forms() -> None:
    for line in ("repos = set(mirror_paths(Path(p))) or None", "r = sorted(mirror_paths()) or None",
                 "repos = list(repo_paths.mirror_paths(x)) or None"):
        assert _MIRROR_OR_NONE.search(line), line


def test_the_guard_sees_the_form_split_across_lines() -> None:
    """The #921 form is still a hit when ``or None`` is on the next line, or the call itself is broken across lines."""
    for text in (
        "paths = mirror_paths(cfg)\n    or None",
        "paths = mirror_paths(\n    cfg\n) or None",
        "repos = set(mirror_paths(Path(p)))\n    or None",
        "repos = list(\n    repo_paths.mirror_paths(x)\n) or None",
    ):
        assert _mirror_or_none_lines(text), text
    # a later, unrelated fallback is not this form: the match stays bounded to the call
    assert not _mirror_or_none_lines("paths = mirror_paths(cfg)\n\ndef f():\n    return name or None\n")


def test_an_error_the_loader_does_not_name_is_still_no_mirrors_to_walk(monkeypatch) -> None:
    import conductor.mirrors

    def boom(path=None):
        raise RecursionError("deeply nested")

    monkeypatch.setattr(conductor.mirrors, "load_mirrors_config", boom)
    assert repo_paths.mirror_paths() == {}
    with pytest.raises(RecursionError):  # a scoped pass gets no answer, not a guess
        repo_paths.suite_repos()


def test_the_refusal_names_the_file_and_whether_it_is_missing(tmp_path: Path) -> None:
    with pytest.raises(MirrorsUnreadable, match=r"repo_mirrors\.yaml is missing"):
        repo_paths.suite_repos(tmp_path / "repo_mirrors.yaml")
    (tmp_path / "repo_mirrors.yaml").write_text("mirrors: []\n")
    with pytest.raises(MirrorsUnreadable, match=r"repo_mirrors\.yaml lists no mirror"):
        repo_paths.suite_repos(tmp_path / "repo_mirrors.yaml")


@pytest.mark.parametrize("as_json", [False, True])
def test_the_cli_exits_non_zero_when_the_pass_is_skipped(monkeypatch, capsys, as_json: bool) -> None:
    import argparse

    import cli

    monkeypatch.setattr(ae, "run", lambda *a, **k: {"skipped": "x lists no mirror", "outcomes": [], "counts": {}})
    with pytest.raises(SystemExit) as exc:
        cli._run_awaiting_evidence(argparse.Namespace(limit=0, timeout=None, dry_run=True, json=as_json))
    assert exc.value.code == 1 and "lists no mirror" in capsys.readouterr().out
