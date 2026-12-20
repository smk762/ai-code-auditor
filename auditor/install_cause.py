"""Why a test env or ``npm ci`` failed to build, in fixed words that may be posted.

``validate_patch``'s pack reasons, repro notes and skip reasons end up in public PR comments, and an installer's output
can name a private index, its credentials or this host's paths. So those texts carry only :func:`public_cause`; the
output itself stays in ``raw_output`` and the log.

The words matter to the readers downstream: "timed out" makes ``awaiting_evidence.classify`` try again another night
and ends a fix-loop session, and ``outcome_causes`` files a reason by them."""
from __future__ import annotations

import re

TIMED_OUT = "the install timed out"
_MANIFEST = r"(?:package|package-lock|npm-shrinkwrap)\.json"
# ensure_node_modules' own refusals, whole: they hold nothing of the installer's
_OWN_RE = re.compile(rf"no {_MANIFEST}(?: \(yarn and pnpm lockfiles aren't supported\))?|"
                     rf"{_MANIFEST} is a symlink, not followed")
_CAUSES: tuple[tuple[re.Pattern[str], str], ...] = tuple((re.compile(p, re.IGNORECASE), cause) for p, cause in (
    (r"timed out|time-?out\b|ETIMEDOUT", TIMED_OUT),
    (r"\b(?:E?401|E?403)\b|ENEEDAUTH", "the package index refused access (401 or 403)"),
    (r"no matching (?:distribution|version)|could not find a version|\bETARGET\b|\bE?404\b",
     "a package or version was not found"),
    (r"^not installed: ", "the lockfile or package.json asks for something validate_patch doesn't install"),
))


def public_cause(err: str) -> str:
    """The cause to add after "did not build" or "npm ci failed": ``": <fixed text>"``, or "" for an unknown one."""
    if _OWN_RE.fullmatch(err.strip()):
        return f": {err.strip()}"
    return next((f": {cause}" for rx, cause in _CAUSES if rx.search(err)), "")


_HOST_DIR_RE = re.compile(r"(?<![\w.:/])/(?:[^\s/'\":()]+/)+")


def without_host_dirs(text: str) -> str:
    """*text* with each absolute path cut to its last part: pytest names this host's temp folders."""
    return _HOST_DIR_RE.sub("", text)
