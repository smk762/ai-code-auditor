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
    """The #921 form: ``set(mirror_paths(...)) or None`` makes "no mirrors" mean every repo. Scope to
    ``suite_repos`` instead."""
    form = re.compile(r"mirror_paths\([^)]*\)\)?\s*or\s+None")
    hits = [f"{p.relative_to(ROOT)}:{n}" for base in ("auditor", "conductor", "scripts")
            for p in sorted((ROOT / base).rglob("*.py"))
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if form.search(line)]
    hits += [f"cli.py:{n}" for n, line in enumerate((ROOT / "cli.py").read_text(encoding="utf-8").splitlines(), 1)
             if form.search(line)]
    assert not hits, f"no mirrors read as every repo (#921): use repo_paths.suite_repos: {hits}"
