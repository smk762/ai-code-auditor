#!/usr/bin/env python3
"""Fail when a suite repo's installed agent-pack awareness block has drifted.

The installer (``scripts/install_agent_pack_awareness.sh``) writes two files into each scanned
repo's working checkout, and those copies are what agents read once they are committed. Nothing
else compares them to ``auditor/pack_awareness.py``. This reads each enabled repo in
``config/ecosystem.yaml`` except ai-code-auditor (its AGENTS.md is the hand-written source of the
flow, and its Cursor rule is hand-written) from GitHub: the mirror URL in ``config/repo_mirrors.yaml``
and the repo's ``branch`` (``dev``). ``AGENTS.md`` must contain the marked section
``render_agents_section`` renders; ``.cursor/rules/agent-coding-packs.mdc`` must equal ``render_rule``.

A file that differs, or that is absent on a branch GitHub does serve, is drift: the line names the
repo and the file and says to re-run the installer. A repo GitHub answers 404 for, or a branch it
does not serve, is not called drift (this token cannot see a private repo, and a missing branch is
not an uninstalled block); it is printed as not checked. A failed read (timeout, 5xx) is an error,
not a match and not drift.

Exit 0 when every readable copy matches, 1 when any has drifted, 2 when a copy could not be read
or the config is wrong. CI runs it (``.github/workflows/pack-awareness.yml``). Suite-only: a profile
is refused.
"""
from __future__ import annotations

import argparse
import http.client
import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auditor.pack_awareness import (
    AWARENESS_FILES,
    FLOW_SOURCE_REPO,
    INSTALLER,
    installed_drift,
)

_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH = re.compile(r"^[A-Za-z0-9._-]+$")
_HOSTS = frozenset({"raw.githubusercontent.com", "objects.githubusercontent.com", "api.github.com"})
_RAW = "raw.githubusercontent.com"
_API = "api.github.com"


class ReadFailure(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _GuardRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urllib.parse.urlparse(newurl)
        host = parts.hostname or ""
        if parts.scheme != "https":
            raise ReadFailure(f"redirect scheme {parts.scheme!r} is not https")
        if host not in _HOSTS:
            raise ReadFailure(f"redirect host {host!r} is not GitHub")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_GuardRedirects)


@dataclass(frozen=True)
class Target:
    repo: str
    slug: str
    branch: str


def copy_url(slug: str, branch: str, rel: str) -> str:
    """The public raw URL of one awareness file. Refuses anything that is not a configured shape."""
    if not _SLUG.match(slug) or not _BRANCH.match(branch) or rel not in AWARENESS_FILES:
        raise ValueError(f"refusing to build a URL for {slug!r} {branch!r} {rel!r}")
    return f"https://{_RAW}/{slug}/{branch}/{rel}"


def repo_url(slug: str) -> str:
    if not _SLUG.match(slug):
        raise ValueError(f"refusing to build a URL for {slug!r}")
    return f"https://{_API}/repos/{slug}"


def _get(url: str, timeout: float = 20) -> tuple[int, bytes]:
    parts = urllib.parse.urlparse(url)
    host = parts.hostname or ""
    if parts.scheme != "https":  # urllib's default opener also opens file:, ftp: and data:
        raise ReadFailure(f"refusing scheme {parts.scheme!r}")
    if host not in {_RAW, _API}:
        raise ReadFailure(f"refusing {host!r}")
    req = urllib.request.Request(url, headers={"User-Agent": "ai-code-auditor-pack-awareness-check"})
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token and host == _API:
        # Unauthenticated, the API allows 60 requests an hour per IP, which shared CI runners use up: the
        # "is the repo served" lookup then fails with 403. Unredirected: a redirect never carries it.
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except ReadFailure:
        raise
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read() if exc.fp is not None else b""
        except (OSError, http.client.HTTPException):  # the server failed mid-body: report the status, not a raw socket error
            body = b""
        finally:
            if exc.fp is not None:
                exc.close()
        return exc.code, body
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:  # a cut or malformed response too
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        raise ReadFailure(str(reason) or type(exc).__name__) from exc


def fetch_file(slug: str, branch: str, rel: str) -> str | None:
    """The file's text, or None when GitHub answers 404. Any other failure raises ReadFailure."""
    code, body = _get(copy_url(slug, branch, rel))
    if code == 404:
        return None
    if code != 200:
        raise ReadFailure(f"HTTP {code}")
    try:
        return body.decode("utf-8")
    except UnicodeError as exc:
        raise ReadFailure("response was not utf-8") from exc


def repo_visible(slug: str) -> bool:
    """Whether GitHub serves the repo. 404 is not visible (private or absent); anything else raises."""
    code, _body = _get(repo_url(slug))
    if code == 200:
        return True
    if code == 404:
        return False
    raise ReadFailure(f"HTTP {code}")


def branch_url(slug: str, branch: str) -> str:
    if not _SLUG.match(slug) or not _BRANCH.match(branch):
        raise ValueError(f"refusing to build a URL for {slug!r} {branch!r}")
    return f"https://{_API}/repos/{slug}/branches/{branch}"


def branch_visible(slug: str, branch: str) -> bool:
    """Whether GitHub serves ``branch``. 404 is absent; anything else raises.

    The branches endpoint also 404s for a private or absent repo, so this does not replace
    ``repo_visible``. A raw-file 404 cannot tell a missing file from a missing branch.
    """
    code, _body = _get(branch_url(slug, branch))
    if code == 200:
        return True
    if code == 404:
        return False
    raise ReadFailure(f"HTTP {code}")


def suite_targets(ecosystem: str | Path | None = None, mirrors: str | Path | None = None) -> list[Target]:
    """Enabled scanned repos except the flow source, at each mirror's GitHub slug and scan branch.

    The paths go through ``profile.config_path``. ``main`` refuses in a profile before calling this, so
    the CLI only ever reads the suite's set; a direct call follows the active profile.
    """
    from auditor.config import load_ecosystem_config
    from auditor.merge_poll import parse_github_slug
    from auditor.profile import config_path
    from conductor.mirrors import load_mirrors_config

    root = Path(__file__).resolve().parents[1]
    eco = load_ecosystem_config(ecosystem or config_path("ecosystem.yaml", root / "config" / "ecosystem.yaml"))
    mir = load_mirrors_config(mirrors or config_path("repo_mirrors.yaml", root / "config" / "repo_mirrors.yaml"))
    by_name = {str(m.get("name") or ""): m for m in mir.get("mirrors") or []}
    default_branch = str(mir.get("default_branch") or "dev")
    out: list[Target] = []
    for repo in eco.repos:
        if repo.name == FLOW_SOURCE_REPO:
            continue
        item = by_name.get(repo.name)
        if not item:
            raise ValueError(f"{repo.name}: no mirror in repo_mirrors.yaml")
        slug = parse_github_slug(str(item.get("url") or ""))
        if not slug:
            raise ValueError(f"{repo.name}: mirror URL is not a github.com repo")
        branch = repo.branch or default_branch
        if not _BRANCH.match(branch):
            raise ValueError(f"{repo.name}: branch {branch!r} is not a single ref name")
        out.append(Target(repo.name, slug, branch))
    out.sort(key=lambda t: t.repo)
    return out


def drift_report(
    targets: Sequence[Target],
    fetch: Callable[[str, str, str], str | None],
    visible: Callable[[str], bool],
    branch_visible: Callable[[str, str], bool],
) -> tuple[list[str], list[str], list[str]]:
    """``(drift lines, repos not checked, read errors)``.

    A 404 file on a branch GitHub serves is drift (the block was never committed). A 404 for the
    repo itself, or for its branch, is "not checked", one line, not a request to re-run the installer.
    A failed read is an error, and it decides only its own file: a 404 beside it is still reported.
    """
    drifts: list[str] = []
    unseen: list[str] = []
    errors: list[str] = []
    for target in targets:
        missing: list[str] = []
        saw_file = False
        for rel in AWARENESS_FILES:
            try:
                text = fetch(target.slug, target.branch, rel)
            except ReadFailure as exc:
                errors.append(f"{target.repo} {rel}: could not be read ({exc.reason}).")
                continue
            if text is None:
                missing.append(rel)
                continue
            saw_file = True
            if msg := installed_drift(target.repo, rel, text):
                drifts.append(msg)
        if not missing:
            continue
        # One file failing to read does not decide the others: a 404 beside a failed read is still drift
        # once the repo (and, with no file read at all, the branch) is known to be served.
        if not saw_file:
            try:
                served = visible(target.slug)
            except ReadFailure as exc:
                for rel in missing:
                    errors.append(f"{target.repo} {rel}: could not be read ({exc.reason}).")
                continue
            if not served:
                unseen.append(f"{target.repo}: not checked (github.com/{target.slug} returned HTTP 404).")
                continue
            # raw 404s every file when the ref is absent too. A served repo does not make that drift.
            try:
                on_branch = branch_visible(target.slug, target.branch)
            except ReadFailure as exc:
                for rel in missing:
                    errors.append(f"{target.repo} {rel}: could not be read ({exc.reason}).")
                continue
            if not on_branch:
                unseen.append(
                    f"{target.repo}: not checked "
                    f"(github.com/{target.slug} branch {target.branch} returned HTTP 404)."
                )
                continue
        for rel in missing:
            line = installed_drift(target.repo, rel, None)
            if line:
                drifts.append(line)
    return drifts, unseen, errors


def main(argv: list[str] | None = None) -> int:
    from auditor.profile import refuse

    refuse("the agent-pack awareness drift check")
    argparse.ArgumentParser(description=__doc__.split("\n\n")[0]).parse_args(argv)
    try:
        targets = suite_targets()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    drifts, unseen, errors = drift_report(targets, fetch_file, repo_visible, branch_visible)
    for line in (*drifts, *unseen, *errors):
        print(line)
    if errors:
        return 2
    if drifts:
        print(f"{len(drifts)} file(s) drifted. Re-run {INSTALLER} and commit the result in each repo.")
        return 1
    read = len(targets) - len(unseen)
    print(f"ok: installed copies match the generator ({read} repo(s) read, {len(unseen)} not checked).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
