"""package.json ``bin`` is part of the CLI surface wiki/critical.py reads from a mirror commit."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from auditor.config import RepoConfig
from wiki import critical

_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid", "PATH": "/usr/bin:/bin"}


def _surface(tmp_path: Path, pkg: object) -> dict[str, set[str]]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "dev", str(repo)], check=True, env=_ENV)
    (repo / "package.json").write_text(json.dumps(pkg) + "\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=_ENV)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True, env=_ENV)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, env=_ENV,
                         capture_output=True, text=True).stdout.strip()
    got = critical.surface(RepoConfig("svc", str(repo)), sha)
    assert got is not None
    return got


def test_string_bin_is_a_cli_named_after_the_package(tmp_path: Path) -> None:
    got = _surface(tmp_path, {"name": "my-tool", "bin": "./cli.js", "dependencies": {"left-pad": "1.0.0"}})
    assert got["cli"] == {"cli:my-tool"}
    assert "js:left-pad" in got["deps"]


def test_scoped_string_bin_drops_the_scope_the_way_npm_does(tmp_path: Path) -> None:
    got = _surface(tmp_path, {"name": "@acme/my-tool", "bin": "./cli.js"})
    assert got["cli"] == {"cli:my-tool"}


def test_string_bin_without_a_package_name_adds_no_cli(tmp_path: Path) -> None:
    assert _surface(tmp_path, {"bin": "./cli.js"})["cli"] == set()
    assert _surface(tmp_path / "noname", {"name": 1, "bin": "./cli.js"})["cli"] == set()


def test_dict_bin_still_records_each_command_name(tmp_path: Path) -> None:
    got = _surface(tmp_path, {"name": "@acme/my-tool", "bin": {"tool": "./cli.js", "tool-extra": "./x.js"}})
    assert got["cli"] == {"cli:tool", "cli:tool-extra"}


def _committed(tmp_path: Path, files: dict[str, str]) -> tuple[str, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "dev", str(repo)], check=True, env=_ENV)
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=_ENV)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True, env=_ENV)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, env=_ENV,
                         capture_output=True, text=True).stdout.strip()
    return str(repo), sha


@pytest.mark.parametrize("bad", [1, True, 1.5, "left-pad", ["left-pad"], None])
@pytest.mark.parametrize("key", ["dependencies", "peerDependencies", "optionalDependencies"])
def test_a_dependency_table_of_another_shape_is_read_as_none(tmp_path: Path, key: str, bad: object) -> None:
    """One repo's malformed manifest must not stop the plan for every repo; its other tables still count."""
    good = "peerDependencies" if key == "dependencies" else "dependencies"
    got = _surface(tmp_path, {"name": "x", key: bad, good: {"react": "19"}})
    assert got["deps"] == {"js:react"}


@pytest.mark.parametrize("rel", ["app/route.ts", "src/app/route.ts"])
def test_a_root_app_router_handler_is_a_route(tmp_path: Path, rel: str) -> None:
    """Next.js App Router allows app/route.ts at the root; file handlers use `export function GET`, so no
    routes pattern catches them and the route file itself has to."""
    path, sha = _committed(tmp_path, {rel: "export function GET() { return new Response('ok') }\n"})
    got = critical.surface(RepoConfig("svc", path), sha)
    assert got is not None
    assert f"file:{rel}" in got["routes"]


def test_non_ascii_paths_are_read_unquoted_from_ls_tree(tmp_path: Path) -> None:
    """ls-tree without -z C-quotes "pkg/café/helper.py" as "pkg/caf\303\251/helper.py", so the module dir and
    the route file stop matching; the paths must arrive raw."""
    path, sha = _committed(tmp_path, {"pkg/café/helper.py": "x = 1\n", "app/café/route.ts": "export {}\n"})
    got = critical.surface(RepoConfig("svc", path), sha)
    assert got is not None
    assert "pkg/café" in got["modules"]
    assert "file:app/café/route.ts" in got["routes"]
