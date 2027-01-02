"""What an API reply may say about an error: what failed and what to do, never where on the host.

An exception's text can hold git's or an installer's stderr, an absolute path of this host, or an internal URL. The
routes reply with :func:`public_error`, which logs what it leaves out. A git failure says its own words
(``git_ops.GitError.public``)."""
from __future__ import annotations

import logging

from auditor.git_ops import GitError, redact_secrets
from auditor.install_cause import without_host_dirs

logger = logging.getLogger(__name__)

CHECKOUT_UNRESOLVED = ("Cannot resolve the repo's checkout: its configured path is refused, or its clone or fetch failed; "
                       "see the audit-api log")
_TAIL_CHARS = 1000  # what without_host_dirs reads


def public_error(exc: BaseException) -> str:
    """*exc* in words a reply may carry, for an error this project words itself (a config or store error) or the OS's.
    For anything unexpected, answer a fixed sentence instead: its text was written for a log."""
    full = redact_secrets(str(exc))
    if isinstance(exc, GitError):
        said = exc.public
    elif isinstance(exc, OSError):  # str() names the file by its full path
        said = exc.strerror or type(exc).__name__
    else:
        said = without_host_dirs(full)
    if said != full:
        logger.warning("answered %r for %s: %s", said, type(exc).__name__, full)
    return said


def public_tail(output: str) -> str:
    """The end of a child's *output*, its host folders, URLs and credentials gone. Empty for no output."""
    return without_host_dirs(redact_secrets(output.strip())[-_TAIL_CHARS:])
