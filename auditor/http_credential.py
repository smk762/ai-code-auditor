"""The one place a request is given a credential (``pack-class-secret-exposure``, CWE-200, #1148).

A bearer token or API key goes only where it can't be read on the way: over ``https://``, to this machine, or to a
host the operator listed in ``ARGUS_PLAIN_HTTP_KEY_HOSTS`` (the suite's list, read by
``argus_cortex.net.plaintext_credential_host``, which decides). Anywhere else the header is not built and
:class:`CredentialRefused` says which host and how to list it, before a byte is sent. Nothing is resolved: the
URL's host is judged as written.

:func:`request` also keeps the credential off a redirect to anywhere else: it is set as an unredirected header,
which urllib sends with the first request only, and ``auditor.http_open`` adds it again only when the redirect goes
to the same scheme, host and port (GitHub answers a renamed repo's old path that way).
:func:`with_bearer` and :func:`with_header` return a header dict for a client that isn't urllib (``requests``,
which drops ``Authorization`` on a redirect to another host itself, and nothing else).

``tests/test_secret_exposure_guard.py`` refuses a credential header written anywhere else.
"""

from __future__ import annotations

import urllib.request
from collections.abc import Iterable, Mapping
from urllib.parse import urlsplit

from argus_cortex.net import PLAIN_HTTP_KEY_HOSTS_VAR, plaintext_credential_host

#: The headers that carry a credential, lower-cased: the guard refuses any of them written outside this module.
CREDENTIAL_HEADERS = frozenset({"authorization", "proxy-authorization", "x-api-token", "x-api-key", "x-goog-api-key",
                                "x-auth-code", "private-token", "cookie"})


class CredentialRefused(ValueError):
    """The URL is plain http to a host that is neither this machine nor listed, or its host can't be read: no
    credential is sent there."""


class UnreadableURL(CredentialRefused):
    """The URL's host can't be read at all (an unclosed ``[``): listing a host or moving to https changes nothing."""


def check(url: str, *, what: str = "a credential") -> str:
    """*url*, or :class:`CredentialRefused` when *what* would cross the network in the clear on its way there, or
    when the URL has no host that can be judged."""
    try:
        host = plaintext_credential_host(url)
        _ = urlsplit(url).port
    except ValueError:
        # urlsplit refuses the URL (an unclosed "[", a bracketed host that is no address) or its port (an unexpanded
        # ${PORT}): nothing to judge, so no credential, and one error type for every caller. Its message can quote
        # the netloc, so it isn't repeated. Listing a host never clears this one.
        raise UnreadableURL(f"{what} is not sent to a URL whose host or port can't be read") from None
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
            credentials: Iterable[tuple[str, str]] = (), headers: Mapping[str, str] | None = None,
            data: bytes | None = None, method: str | None = None, what: str = "") -> urllib.request.Request:
    """A ``urllib`` request to *url* carrying its credentials: *bearer* (a token, sent as ``Authorization``),
    *credential* (one header's name and value) and *credentials* (several such pairs). Every one given is sent;
    an empty value is no credential. None follows a redirect to another origin. Open the request with
    ``auditor.http_open.urlopen``, which is what keeps them on a redirect to the same one. ValueError for a URL that
    isn't http(s): urllib also opens ``file:`` and ``ftp:``, and :func:`check` judges plain http only.
    :class:`CredentialRefused` for one that can't be read. ValueError for a header name given twice."""
    try:
        urlsplit(url)
    except ValueError:
        raise UnreadableURL("no request is made to a URL whose host can't be read") from None
    if urlsplit(url).scheme not in ("http", "https"):  # written out: argus-ci's urllib-scheme-allowlist reads this form
        raise ValueError("only http(s) URLs are requested")
    req = urllib.request.Request(url, data=data, method=method, headers=dict(headers or {}))
    pairs = [*credentials, *([credential] if credential else []), *([("Authorization", f"Bearer {bearer}")] if bearer else [])]
    sent: dict[str, str] = {}
    for name, value in pairs:
        if not value:  # an empty value is no credential
            continue
        if any(name.lower() == other.lower() for other in sent):  # one of two would be dropped: refuse both
            raise ValueError(f"the {name} header is given twice: each credential needs its own header")
        sent[name] = value
    if sent:
        check(url, what=what or ("the bearer token" if bearer and len(sent) == 1
                                 else f"the {', '.join(sent)} header"))
        for name, value in sent.items():
            req.add_unredirected_header(name, value)
        setattr(req, "same_origin_headers", sent)  # http_open keeps them on a same-origin redirect
    return req
