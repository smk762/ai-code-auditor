"""The served app: every route put on ``api_core.app``, in one place. ``uvicorn auditor.api_app:app`` starts it.

``audit_api`` only fills a router: it never holds the app, so an edit there can't add to it, take a check off it or
change the order. The protected routes each come from an ``api_*`` module beside this one. What the served app must look
like (each write's auth, the person-only routes, the middleware, who serves what) is held by
``tests/test_api_authority.py``.

On the protected list (``auditor/protected_paths.py``).
"""
from __future__ import annotations

from collections.abc import Iterator

from starlette.routing import BaseRoute

from auditor import (
    api_evidence,
    api_harm,
    api_hooks,
    api_merge,
    api_packs,
    api_prs,
    api_tokens,
    audit_api,
    governance_surfaces,
    mcp_server,
)
from auditor.api_core import _require_person_auth, app
from auditor.routes import agents as agents_routes
from auditor.routes import decisions as decisions_routes
from auditor.routes import findings as findings_routes
from auditor.routes import labelling as labelling_routes
from auditor.routes import moved as moved_routes
from auditor.routes import ops as ops_routes
from auditor.routes import packs as packs_routes
from auditor.routes import prs as prs_routes
from auditor.routes import review as review_routes
from auditor.routes import runs as runs_routes
from auditor.routes import search as search_routes
from auditor.routes import spend as spend_routes
from auditor.routes import structure as structure_routes
from auditor.routes import trust as trust_routes
from auditor.routes import wiki as wiki_routes
from auditor.routes import work as work_routes

UI_ROUTERS = (runs_routes.router, labelling_routes.router, trust_routes.router, spend_routes.router, ops_routes.router, findings_routes.router, packs_routes.router, structure_routes.router, review_routes.router, wiki_routes.router, work_routes.router, agents_routes.router, search_routes.router, prs_routes.router,)

# Each protected router, and the ordinary route it is served just before: the order the routes had in one file.
SERVED_BEFORE = (
    (api_tokens.router, audit_api.post_usage_credit),
    (api_harm.router, audit_api.post_introduced_label),
    (api_hooks.router, audit_api.audit_diff),
    (api_evidence.router, audit_api.repos_status),
    (api_prs.router, audit_api.post_cleanup_run),
    (api_merge.router, audit_api.get_pr_summary),
    (api_packs.router, audit_api.get_pack_feedback_json),
)


def _in_order() -> Iterator[BaseRoute]:
    """``audit_api``'s routes with the protected ones in their places. Stops the start when a place is gone."""
    places = {id(endpoint): router for router, endpoint in SERVED_BEFORE}
    for route in audit_api.router.routes:
        if router := places.pop(id(getattr(route, "endpoint", None)), None):
            yield from router.routes
        yield route
    if places:
        raise RuntimeError("a route named in api_app.SERVED_BEFORE is no longer served: name the one after it instead")


# The web app's read routes (auditor/routes). Added as plain routes: FastAPI keeps an included router as one opaque
# entry, so the checks that walk ``app.routes`` (every write route's auth, the action log's route names) would miss it.
for _router in (*UI_ROUTERS, moved_routes.router):
    app.router.routes.extend(_router.routes)
mcp_server.mount(app)  # the agent pack loop as MCP tools at /mcp (#239), calling the routes below
app.router.routes.extend(governance_surfaces.build_router(person_auth=_require_person_auth).routes)
app.router.routes.extend(decisions_routes.build_router(person_auth=_require_person_auth).routes)
app.router.routes.extend(_in_order())
app.state.wiki_regenerating = audit_api.wiki_regenerating  # for auditor/routes/wiki.py
