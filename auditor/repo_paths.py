"""Where a repo's files are: its mirror on this host, and a finding's path inside it.

It imports nothing else from ``auditor`` so anything can use it. These lived in ``trust_metrics``,
which tied packs and the suite rules into one import cycle with everything trust metrics reads (#154).
"""
from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

logger = logging.getLogger(__name__)


def rel_path(repo: str, path: str) -> str:
    """Repo-relative path. Stored paths are absolute and differ by checkout (mirror or home)."""
    p = str(path or "")
    marker = f"/{repo}/"
    if marker in p:
        # The first occurrence is the checkout root; a same-named subdirectory must survive.
        return p.split(marker, 1)[1]
    # Strip a literal "./" prefix only: lstrip("./") would eat the dot of ".github/" or ".env".
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def anchored(repo: str, path: str) -> bool:
    """Whether ``rel_path`` can be sure where the repo root is in *path* (#171).

    Not when an absolute path never names the repo, the name comes up more than once, or a relative
    path starts with the repo's name (a checkout, or a package named after the repo)."""
    p = str(path or "")
    if p.startswith("/"):
        return p.split("/")[:-1].count(repo) == 1
    while p.startswith("./"):
        p = p[2:]
    return repo not in p.split("/")[:-1]


def excluded(rel: str, patterns: Iterable[str]) -> bool:
    """Whether repo-relative *rel* matches one of a repo's ``exclude`` globs (``config/ecosystem.yaml``).

    A glob is matched against the whole posix path, and ``*`` crosses ``/``, so ``suite-rules/fixtures/**``
    covers every file below that directory. A bare directory (``suite-rules/fixtures``) covers it too."""
    path = PurePosixPath(str(rel or "").replace("\\", "/")).as_posix()
    while path.startswith("./"):
        path = path[2:]
    for pat in patterns:
        pat = str(pat).strip().strip("/")
        if pat and (fnmatchcase(path, pat) or path.startswith(pat + "/")):
            return True
    return False


class MirrorsUnreadable(RuntimeError):
    """The mirror set can't be read, or lists no mirror: :func:`suite_repos` has no answer to give."""


def _mirrors(mirrors_path: str | Path | None) -> dict[str, Path]:
    """The mirror set as name -> path, or :class:`MirrorsUnreadable` naming the file when it can't be read or isn't
    the expected shape (``load_mirrors_config``). A missing file is no mirrors here; :func:`suite_repos` says which."""
    import yaml

    from conductor.mirrors import load_mirrors_config, mirrors_config_path

    try:
        cfg = load_mirrors_config(mirrors_path)
    except (OSError, ValueError, yaml.YAMLError) as exc:  # unreadable, undecodable, the wrong shape
        raise MirrorsUnreadable(f"{mirrors_config_path(mirrors_path)} can't be read: {type(exc).__name__}: {exc}") from exc
    return {str(m["name"]): Path(m["path"]) for m in cfg.get("mirrors") or [] if m.get("name") and m.get("path")}


def suite_repos(mirrors_path: str | Path | None = None) -> set[str]:
    """The suite's repos, for a pass that scopes a forge query to them, or :class:`MirrorsUnreadable`. Never empty:
    to such a pass "no repos" reads as "no filter", every repo under the owner, the opposite of no mirrors (#921).
    :func:`mirror_paths` stays lenient for passes that walk the mirrors, where none means nothing to do."""
    from conductor.mirrors import mirrors_config_path

    repos = set(_mirrors(mirrors_path))
    if not repos:
        p = mirrors_config_path(mirrors_path).resolve()
        raise MirrorsUnreadable(f"{p} lists no mirror: no repo to scope to" if p.exists() else
                                f"{p} is missing (run from the checkout, or give the profile its own): no repo to scope to")
    return repos


def mirror_paths(mirrors_path: str | Path | None = None) -> dict[str, Path]:
    """Mirror name -> path; ``{}`` when there are none or the config can't be read (said in the log). Fine for a pass
    that walks the mirrors; a pass that scopes a query to the suite's repos reads :func:`suite_repos` instead."""
    try:
        return _mirrors(mirrors_path)
    except MirrorsUnreadable as exc:
        logger.warning("no mirrors: %s", exc)
    except Exception:  # any other failure is still no mirrors to walk, with its traceback
        logger.warning("no mirrors: the mirrors config failed to load", exc_info=True)
    return {}


def is_test_path(path: str, root: str | None = None) -> bool:
    """A test file: hard-coded passwords and SQL strings in fixtures are the test's data, not a finding.

    Only the path inside the repo counts: with *root*, an absolute *path* is read relative to it, so a checkout
    that sits under a ``tests`` directory doesn't make every file in it a test."""
    if root and os.path.isabs(path):
        path = os.path.relpath(path, os.path.abspath(root))
    parts = Path(path).parts
    name = parts[-1] if parts else ""
    return (any(p in ("tests", "test") for p in parts[:-1]) or name.startswith("test_")
            or name.endswith("_test.py") or name == "conftest.py")
