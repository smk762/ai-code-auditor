"""``urllib.request.urlopen`` for http(s) URLs only, in one leaf module.

``urlopen`` also opens ``file://`` (and ``ftp://``) URLs, so a base URL taken from config or the
environment (the audit API base, a GitHub API base) that was set to ``file:///…`` would read a local
file instead of calling a service. Every caller that sends a request built from such a value opens it
here, and anything but ``http``/``https`` is refused before a byte is read. Redirects are already held
to http(s)/ftp by urllib's own redirect handler.
"""

from __future__ import annotations

import urllib.request
from typing import Any
from urllib.parse import urlsplit

SCHEMES = ("http", "https")


def urlopen(req: urllib.request.Request | str, *, timeout: float) -> Any:
    """``urllib.request.urlopen(req, timeout=timeout)``, refusing a URL whose scheme isn't http(s) (ValueError)."""
    url = req.full_url if isinstance(req, urllib.request.Request) else req
    scheme = urlsplit(url).scheme.lower()
    if scheme not in SCHEMES:
        raise ValueError(f"refusing to open {scheme or 'scheme-less'} URL {url!r}: only http(s) is allowed")
    # the one dynamic urlopen in the auditor's own calls: the scheme was checked just above. urllib-scheme-allowlist
    # can't see that `url` is `req`'s own URL (req.full_url, or req itself), so it takes the check for another URL's.
    return urllib.request.urlopen(req, timeout=timeout)  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected, urllib-scheme-allowlist
