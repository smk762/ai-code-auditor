"""``urllib.request.urlopen`` for http(s) URLs only, in one leaf module.

``urlopen`` also opens ``file://`` (and ``ftp://``) URLs, so a base URL taken from config or the
environment (the audit API base, a GitHub API base) that was set to ``file:///…`` would read a local
file instead of calling a service. Every caller that sends a request built from such a value opens it
here, and anything but ``http``/``https`` is refused before a byte is read. Redirects are already held
to http(s)/ftp by urllib's own redirect handler.

A request may carry ``same_origin_headers`` (``auditor.http_credential.request`` sets it: the credential). Those
are sent with the first request and again on a redirect to the same scheme, host and port, and to nothing else:
urllib by itself either copies a header to every redirect target or to none. Opening such a request installs this
module's redirect handler as the process's urllib opener.
"""

from __future__ import annotations

import urllib.request
from typing import Any
from urllib.parse import urlsplit

SCHEMES = ("http", "https")
_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, str, int | None] | None:
    """Scheme, host and port of *url*; None when they can't be read, which is no origin's."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    return scheme, (parts.hostname or "").lower().rstrip("."), _PORTS.get(scheme) if port is None else port


class SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    """Follows a redirect as urllib does, and gives the new request the first one's ``same_origin_headers`` when
    it goes to the same scheme, host and port. A URL whose host or port can't be read is no origin's."""

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any,
                         newurl: str) -> urllib.request.Request | None:
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        kept = getattr(req, "same_origin_headers", None)
        origin = _origin(newurl)
        if new is not None and kept and origin is not None and origin == _origin(req.full_url):
            for name, value in kept.items():
                new.add_unredirected_header(name, value)
            setattr(new, "same_origin_headers", kept)
        return new


_OPENER = urllib.request.build_opener(SameOriginRedirect)


def urlopen(req: urllib.request.Request | str, *, timeout: float) -> Any:
    """``urllib.request.urlopen(req, timeout=timeout)``, refusing a URL whose scheme isn't http(s) (ValueError)."""
    url = req.full_url if isinstance(req, urllib.request.Request) else req
    scheme = urlsplit(url).scheme.lower()
    if scheme not in SCHEMES:
        raise ValueError(f"refusing to open {scheme or 'scheme-less'} URL {url!r}: only http(s) is allowed")
    # the one dynamic urlopen in the auditor's own calls: the scheme was checked just above. urllib-scheme-allowlist
    # can't see that `url` is `req`'s own URL (req.full_url, or req itself), so it takes the check for another URL's.
    if getattr(req, "same_origin_headers", None):
        # Installed, not called: the request still goes through urllib.request.urlopen (which a test patches, and the
        # rule below reads). The handler does what urllib's own does for a request without same_origin_headers, so
        # every other urlopen in the process is unchanged. An opener installed over it later only loses the
        # credential on a same-origin redirect.
        urllib.request.install_opener(_OPENER)
    return urllib.request.urlopen(req, timeout=timeout)  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected, urllib-scheme-allowlist
