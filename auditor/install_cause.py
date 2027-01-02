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
_MAX_ERR, _MAX_CHARS = 2000, 1000
_OWN_RE = re.compile(rf"no {_MANIFEST}(?: \(yarn and pnpm lockfiles aren't supported\))?|"
                     rf"{_MANIFEST} is a symlink, not followed")
# Each pattern wants the installer's own wording around a word or number: a package can be named pytest-timeout, and a
# version, a hash or a compiler's line number can hold 403. The network first: pip that can't reach its index goes on
# to say it could not find a version.
_CAUSES: tuple[tuple[re.Pattern[str], str], ...] = tuple((re.compile(p, re.IGNORECASE), cause) for p, cause in (
    # ensure_test_venv's own: nothing is wrong with the env or the patch, and the next run checks again
    (r"^the cached test env \S+ could not be checked on this host just now, ",
     "the cached test env could not be checked just now; validate again"),
    # Any "timeout" but a package's name (pytest-timeout, timeout==1): a missed one is never tried again, and npm has
    # many (idle, response, transfer, "Timeout connecting to host").
    (r"\btimed out\b|\bE[A-Z_]*TIMED?OUT\b|(?<![\w'\"./@-])time-?out\b(?!\S{0,80}[=@<>~])|Timeout(?:Error|Expired)\b",
     TIMED_OUT),
    (r"\b(?:ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ECONNRESET|ENETUNREACH)\b|name resolution|name or service not known|"
     r"getaddrinfo failed|NewConnectionError|connection (?:refused|reset|aborted)|network is unreachable",
     "the package index could not be reached"),
    (r"\bcode E40[13]\b|\berror:? 40[13]\b|\b40[13] (?:Client )?Error\b|\b401 Unauthorized|\b403 Forbidden|"
     r"\bENEEDAUTH\b", "the package index refused access (401 or 403)"),
    (r"no matching (?:distribution|version)|could not find a version|\bcode (?:ETARGET|E404)\b|\berror:? 404\b|"
     r"\b404 (?:Client Error|Not Found)", "a package or version was not found"),
    (r"^not installed: ", "the lockfile or package.json asks for something validate_patch doesn't install"),
))
_RETRIED_RE = re.compile(r"^.*WARNING: Retrying \(Retry\(.*$", re.MULTILINE)


def without_passed_retries(output: str) -> str:
    """pip's *output* without its "Retrying" warnings when it got through in the end: they aren't why it failed. Done
    before a caller keeps only the end of the output, which can start halfway through such a line."""
    return output if "Retry(total=0" in output else _RETRIED_RE.sub("", output)


def public_cause(err: str) -> str:
    """The cause to add after "did not build" or "npm ci failed": ``": <fixed text>"``, or "" for an unknown one."""
    # Cut short before any pattern runs: the text can quote a package.json of any size, and this runs in the API
    # process under no timeout. An installer's error is at its end, the validator's own refusal at its start.
    err = (err[:_MAX_ERR] if err.startswith("not installed: ") else without_passed_retries(err[-_MAX_ERR:])).strip()
    if _OWN_RE.fullmatch(err):
        return f": {err}"
    return next((f": {cause}" for rx, cause in _CAUSES if rx.search(err)), "")


_URL_RE = re.compile(r"\b[a-z][a-z0-9+.-]{0,30}://[^\s'\"]+", re.IGNORECASE)
_QUOTED_DIR_RE = re.compile(r"(?<=['\"(])/[^'\"()\n]*/")  # closed by a quote or bracket, so it may hold spaces
_HOST_DIR_RE = re.compile(r"(?<![\w./])/(?:[^\s/'\":()]+/)+")


def without_host_dirs(text: str, limit: int = _MAX_CHARS) -> str:
    """*text* with each absolute path cut to its last part and each URL gone: pytest names this host's folders."""
    # Cut short first: the text can be a line the patch's own code printed, and no test timeout covers this.
    return _HOST_DIR_RE.sub("", _QUOTED_DIR_RE.sub("", _URL_RE.sub("<url>", text[:limit])))
