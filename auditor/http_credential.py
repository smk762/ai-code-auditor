"""The one place a request is given a credential (``pack-class-secret-exposure``, CWE-200, #1148).

A bearer token or API key goes only where it can't be read on the way: over ``https://``, to this machine, or to a
host the operator listed in ``ARGUS_PLAIN_HTTP_KEY_HOSTS`` (the suite's list, read by
``argus_cortex.net.plaintext_credential_host``, which decides). Anywhere else the header is not built and
:class:`CredentialRefused` says which host and how to list it, before a byte is sent. Nothing is resolved: the
URL's host is judged as written.

:func:`request` also keeps the credential off a redirect: it is set as an unredirected header, which urllib sends
with the first request only, so a 3xx to another host (or the same one) is followed without it.
:func:`with_bearer` and :func:`with_header` return a header dict for a client that isn't urllib (``requests``,
which drops ``Authorization`` on a redirect to another host itself, and nothing else).

``tests/test_secret_exposure_guard.py`` refuses a credential header written anywhere else.
"""

from __future__ import annotations

import urllib.request
from collections.abc import Mapping

from argus_cortex.net import PLAIN_HTTP_KEY_HOSTS_VAR, plaintext_credential_host

#: The headers that carry a credential, lower-cased: the guard refuses any of them written outside this module.
CREDENTIAL_HEADERS = frozenset({"authorization", "proxy-authorization", "x-api-token", "x-api-key", "x-goog-api-key",
                                "x-auth-code", "private-token", "cookie"})


class CredentialRefused(ValueError):
    """The URL is plain http to a host that is neither this machine nor listed: no credential is sent there."""


def check(url: str, *, what: str = "a credential") -> str:
    """*url*, or :class:`CredentialRefused` when *what* would cross the network in the clear on its way there."""
    host = plaintext_credential_host(url)
    if host is not None:
        raise CredentialRefused(f"{what} is not sent over plain http to {host}: use an https URL, or list "
                                f"{host} in {PLAIN_HTTP_KEY_HOSTS_VAR} (the suite file) if that network is trusted")
    return url


def with_header(url: str, name: str, value: str, headers: Mapping[str, str] | None = None, *,
                what: str = "") -> dict[str, str]:
    """*headers* plus the credential header *name*, for a request to *url*. With no *value* there is no credential:
    *headers* come back as they are and *url* is not judged."""
    out = dict(headers or {})
    if value:
        check(url, what=what or f"the {name} header")
        out[name] = value
    return out


def with_bearer(url: str, token: str, headers: Mapping[str, str] | None = None, *, what: str = "") -> dict[str, str]:
    """*headers* plus ``Authorization: Bearer <token>``, for a request to *url* (:func:`with_header`)."""
    return with_header(url, "Authorization", f"Bearer {token}" if token else "", headers, what=what or "the bearer token")


def request(url: str, *, bearer: str = "", credential: tuple[str, str] | None = None,
            headers: Mapping[str, str] | None = None, data: bytes | None = None, method: str | None = None,
            what: str = "") -> urllib.request.Request:
    """A ``urllib`` request to *url* carrying *bearer* (a token) or *credential* (a header's name and value), neither
    of which follows a redirect. Open it with ``auditor.http_open.urlopen``."""
    req = urllib.request.Request(url, data=data, method=method, headers=dict(headers or {}))
    name, value = credential or ("Authorization", f"Bearer {bearer}" if bearer else "")
    if value:
        check(url, what=what or ("the bearer token" if credential is None else f"the {name} header"))
        req.add_unredirected_header(name, value)
    return req
