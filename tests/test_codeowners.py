"""``.github/CODEOWNERS``: the files that set or enforce the merge and tag policy each have an owner."""
from __future__ import annotations

from pathlib import Path

import pytest

from auditor import autonomy

ROOT = Path(__file__).resolve().parents[1]


def _rules() -> list[tuple[str, list[str]]]:
    lines = (ROOT / ".github/CODEOWNERS").read_text(encoding="utf-8").splitlines()
    tokens = [line.split("#", 1)[0].split() for line in lines]
    return [(t[0], t[1:]) for t in tokens if t]


def _matches(pattern: str, path: str) -> bool:
    """The three pattern shapes the file uses, as GitHub reads them: ``/dir/``, ``/exact/path`` and a bare ``name`` in
    any directory. Another shape fails here instead of being misread."""
    if "/" not in pattern and not set(pattern) & set("*?[\\"):
        return pattern in path.split("/")
    assert pattern.startswith("/") and not set(pattern) & set("*?[\\"), f"teach this test the pattern {pattern}"
    rooted = f"/{path}"
    return rooted.startswith(pattern) if pattern.endswith("/") else rooted == pattern or rooted.startswith(f"{pattern}/")


def _owners(path: str) -> list[str]:
    """The last matching rule's owners, as on GitHub: a later rule with none takes the owner away."""
    return next((owners for pattern, owners in reversed(_rules()) if _matches(pattern, path)), [])


def _named(glob: str) -> str:
    """*glob* spelled as the file it names, when it names one: ``web/dockerfile`` is ``web/Dockerfile``."""
    at, parts = ROOT, []
    for part in glob.split("/"):
        names = {p.name.lower(): p.name for p in at.iterdir()} if at.is_dir() else {}
        if part.lower() not in names:
            return glob
        parts.append(names[part.lower()])
        at /= names[part.lower()]
    return "/".join(parts)


def test_named_spells_a_mixed_case_glob_as_the_file_it_names() -> None:
    assert _named("WEB/Dockerfile") == "web/Dockerfile"
    assert _named("web/no-such-file") == "web/no-such-file"


@pytest.mark.parametrize("glob", autonomy.POLICY_PATHS)
def test_every_policy_path_has_an_owner(glob: str) -> None:
    # CODEOWNERS is case-sensitive and the globs are lower case: ask about a file by the name it has
    # fnmatch's * crosses "/", so "*/x" is x at any depth
    path_glob = _named(glob)
    for path in {path_glob.replace("*", "a"), path_glob.replace("*", "a/b")}:
        assert _owners(path), f"{path} (autonomy.POLICY_PATHS {glob!r}) has no owner in .github/CODEOWNERS"


def test_the_file_that_defines_the_policy_paths_has_an_owner() -> None:
    assert _owners(Path(autonomy.__file__).resolve().relative_to(ROOT).as_posix())


def test_a_path_no_rule_names_has_no_owner() -> None:
    assert not _owners("auditor/not_a_policy_file.py")
