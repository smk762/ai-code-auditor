"""What an API reply may say about an error: what failed and what to do, never where on the host.

An exception's text can hold git's or an installer's stderr, an absolute path of this host, or an internal address. The
routes reply with :func:`public_error`, which logs what it leaves out. Text passes only from an exception this project
words: one that carries its own ``public`` words (``git_ops.GitError``, ``rag_client.SearchFailed``), one of our types,
or a plain ``ValueError`` and the like where the handler named it. Everything else gets fixed words."""
from __future__ import annotations

import errno
import json
import logging
import os
import re
import socket
import ssl

from auditor.git_ops import failure_cause, redact_secrets
from auditor.install_cause import without_host_dirs

logger = logging.getLogger(__name__)

CHECKOUT_UNRESOLVED = ("Cannot resolve the repo's checkout: its configured path is refused, or its clone or fetch failed; "
                       "see the audit-api log")
SEE_LOG = "see the audit-api log"
LOG_CHARS = 50_000  # of a child's output: a long traceback whole, and no more of a flood
_OURS = frozenset({"auditor", "conductor", "wiki"})
# what our config and store readers raise where they have no type of their own; exact types, as a library's subclass
# (``requests.exceptions.InvalidURL`` is a ValueError) words its own text
_PLAIN = frozenset({ValueError, RuntimeError, TypeError, KeyError, AttributeError, json.JSONDecodeError, UnicodeDecodeError})


def _is_ours(exc: BaseException) -> bool:
    return type(exc).__module__.partition(".")[0] in _OURS


def _os_words(exc: OSError) -> str:
    """Why, in the OS's words for the error number: an OSError's own text names its file or its host."""
    if isinstance(code := getattr(exc, "code", None), int):  # urllib's HTTPError
        return f"HTTP {code}"
    if isinstance(reason := getattr(exc, "reason", None), OSError):  # urllib's URLError
        return _os_words(reason)
    if isinstance(exc, TimeoutError):
        return "timed out"
    if isinstance(exc, ssl.SSLError):
        return "the TLS connection failed"
    if isinstance(exc, socket.gaierror):
        return "the host name could not be resolved"
    if exc.errno is not None and exc.errno in errno.errorcode:
        return os.strerror(exc.errno)
    return f"unreachable or unreadable; {SEE_LOG}"


def public_error(exc: BaseException) -> str:
    """*exc* in words a reply may carry, in a handler that names the types it catches. Under a broad
    ``except Exception`` use :func:`unexpected_error`."""
    full = redact_secrets(str(exc))
    own = getattr(exc, "public", None)
    if isinstance(own, str):
        said = own
    elif _is_ours(exc) or type(exc) in _PLAIN:
        said = without_host_dirs(full)
    elif isinstance(exc, OSError):
        said = _os_words(exc)
    else:
        said = _unexpected(exc)
    if said != full:
        logger.warning("answered %r for %s: %s", said, type(exc).__name__, full)
    return said


def unexpected_error(exc: BaseException) -> str:
    """As :func:`public_error`, for a broad ``except Exception``: a plain ``RuntimeError`` can come from any library
    there, so only our own types and the OS's keep words of their own."""
    return _unexpected(exc) if type(exc) in _PLAIN else public_error(exc)


def _unexpected(exc: BaseException) -> str:
    return f"unexpected {type(exc).__name__}; {SEE_LOG}"


_OWN_FETCH_ERROR = re.compile(r"fetch disabled|mirror has no origin remote|git fetch timed out after [\d.]+s|"
                              r"[\w./-]+ not found on origin")


def public_fetch_error(error: str) -> str:
    """A ``validate_base.BaseRef.fetch_error`` as a reply may say it: the fetch's own output goes to the log."""
    if _OWN_FETCH_ERROR.fullmatch(error):
        return error
    logger.warning("the base was not fetched: %s", redact_secrets(error))
    return f"the fetch failed: {failure_cause(error, 'fetch')}"


def public_tail(output: str, chars: int) -> str:
    """The last *chars* of a child's *output*, its host folders, URLs and credentials gone. Empty for no output."""
    text = redact_secrets(output).strip()
    window = text[-4 * chars:]
    if len(window) < len(text):  # the cut may split a path or a URL, and half of one is not recognised
        window = window.partition("\n")[2] or window.partition(" ")[2]
    return without_host_dirs(window, limit=len(window))[-chars:].strip()


def log_output(output: str) -> str:
    """The end of a child's *output* for the server log: credentials gone, everything else kept."""
    return redact_secrets(output).strip()[-LOG_CHARS:]
