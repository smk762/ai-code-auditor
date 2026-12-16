"""The web pages' addresses on the API's own port. The pages are the web app's (``web/``, the ``audit-web`` container);
a link handed out with the API's address still finds them: with ``AI_AUDIT_WEB_URL`` set it is redirected there, and
without it the answer says where the pages are. Addresses that changed are the app's to map (``REDIRECTS`` in
``web/routes.mjs``)."""
from __future__ import annotations

import os
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

WEB_URL_ENV = "AI_AUDIT_WEB_URL"
PAGES = ("/", "/ui", "/ui/{page:path}", "/audit/usage", "/audit/prs", "/audit/agents/usage", "/audit/agents/tokens")

router = APIRouter(include_in_schema=False)


def web_url() -> str:
    """The web app's address from ``AI_AUDIT_WEB_URL``, or "" when it is unset or not an http(s) address."""
    base = os.getenv(WEB_URL_ENV, "").strip().rstrip("/")
    parts = urlsplit(base)
    return base if parts.scheme in ("http", "https") and parts.netloc else ""


def get_page(request: Request) -> Response:
    base = web_url()
    # This address itself, set by mistake: a redirect there would come straight back.
    if not base or urlsplit(base).netloc.lower() == request.url.netloc.lower():
        return JSONResponse({"detail": f"This is the API. The web pages are in the web app (the audit-web container): "
                                       f"set {WEB_URL_ENV} to its address and this link leads there."}, status_code=404)
    query = f"?{request.url.query}" if request.url.query else ""
    # the decoded path: ``request.url.path`` keeps an id's %3F and %23, which quoting would encode again
    return RedirectResponse(base + quote(request.scope["path"]) + query, status_code=302)


for _path in PAGES:
    router.add_api_route(_path, get_page, methods=["GET"], include_in_schema=False)
