"""Where a repo's files are: its mirror on this host, and a finding's path inside it.

It imports nothing else from ``auditor`` so anything can use it. These lived in ``trust_metrics``,
which tied packs and the suite rules into one import cycle with everything trust metrics reads (#154).
"""
from __future__ import annotations

import logging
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
    """The mirror set as name -> path, or :class:`MirrorsUnreadable` when the config can't be read or parsed. A
    missing file is no mirrors, not an error (``load_mirrors_config``)."""
    import yaml

    from conductor.mirrors import load_mirrors_config

    try:
        cfg = load_mirrors_config(mirrors_path)
    except (OSError, ValueError, yaml.YAMLError, AttributeError, TypeError) as exc:  # unreadable, undecodable, not a mapping
        raise MirrorsUnreadable(f"the mirrors config can't be read: {type(exc).__name__}: {exc}") from exc
    items = cfg.get("mirrors") if isinstance(cfg, dict) else None
    if items is not None and not isinstance(items, list):
        raise MirrorsUnreadable("the mirrors config's mirrors is not a list")
    return {str(m["name"]): Path(m["path"]) for m in items or [] if isinstance(m, dict) and m.get("name") and m.get("path")}


def suite_repos(mirrors_path: str | Path | None = None) -> set[str]:
    """The suite's repos, for a pass that scopes a forge query to them, or :class:`MirrorsUnreadable`. Never empty:
    to such a pass "no repos" reads as "no filter", every repo under the owner, the opposite of no mirrors (#921).
    :func:`mirror_paths` stays lenient for passes that walk the mirrors, where none means nothing to do."""
    repos = set(_mirrors(mirrors_path))
    if not repos:
        raise MirrorsUnreadable("the mirrors config lists no mirror: no repo to scope to")
    return repos


def mirror_paths(mirrors_path: str | Path | None = None) -> dict[str, Path]:
    """Mirror name -> path; ``{}`` when there are none or the config can't be read (said in the log). Fine for a pass
    that walks the mirrors; a pass that scopes a query to the suite's repos reads :func:`suite_repos` instead."""
    try:
        return _mirrors(mirrors_path)
    except MirrorsUnreadable as exc:
        logger.warning("no mirrors: %s", exc)
        return {}
