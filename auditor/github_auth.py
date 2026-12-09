"""The GitHub tokens from the environment, in one leaf module so anything can read them without importing the
merge poller (and through it the merge hook).

Two settings, never mixed: :func:`github_token` is the API's read token (PRs, diffs, CI state, the nightly
lists); the merge route's own identity is :func:`merge_credential`, one of two kinds, never both:

- a static token, :func:`merge_token` (``AI_AUDIT_MERGE_TOKEN``: a fine-grained token with merge rights on the suite
  repos only, docs/deployment.md);
- a GitHub App (``AI_AUDIT_MERGE_APP_ID`` and ``AI_AUDIT_MERGE_APP_KEY_FILE``, ``auditor/merge_app.py``), whose
  hour-long installation tokens the route mints itself, scoped to the one repo it merges.

Both set, or the App half-set, is a configuration error: the route refuses and the policy page says why. The merge
route refuses to merge without a credential and never falls back to the read token."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

logger = logging.getLogger(__name__)

MERGE_TOKEN_ENV = "AI_AUDIT_MERGE_TOKEN"


def github_token() -> str:
    return (
        os.getenv("GITHUB_TOKEN")
        or os.getenv("GH_TOKEN")
        or os.getenv("AI_AUDIT_GITHUB_TOKEN")
        or ""
    ).strip()


def merge_token() -> str:
    """The merge route's credential, or "" when it isn't set: then nothing merges (no fallback to the read token)."""
    return os.getenv(MERGE_TOKEN_ENV, "").strip()


NONE, STATIC, APP, MISCONFIGURED = "none", "static_token", "app", "misconfigured"


@dataclass(frozen=True)
class MergeCredential:
    """Which merge credential is configured, read from the settings alone (nothing minted, no secret held).
    ``problem`` says what to fix when ``kind`` is ``misconfigured``."""
    kind: str
    settings: tuple[str, ...] = ()
    problem: str = ""

    def as_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "settings": list(self.settings), "problem": self.problem or None}


def merge_credential() -> MergeCredential:
    """The merge route's credential kind: none, a static token, a GitHub App, or misconfigured (both, or an App
    missing its ID or key file). Never mixes them and never falls back to :func:`github_token`."""
    from auditor import merge_app

    app = merge_app.set_envs()
    if merge_token() and app:
        return MergeCredential(MISCONFIGURED, (MERGE_TOKEN_ENV, *app),
                               f"both {MERGE_TOKEN_ENV} and the GitHub App settings ({', '.join(app)}) are set: "
                               "the merge route uses one credential, never a mix. Unset one and restart the API")
    if merge_token():
        return MergeCredential(STATIC, (MERGE_TOKEN_ENV,))
    if not app:
        return MergeCredential(NONE)
    missing = [n for n in (merge_app.APP_ID_ENV, merge_app.APP_KEY_FILE_ENV) if n not in app]
    if missing:
        return MergeCredential(MISCONFIGURED, tuple(app),
                               f"the GitHub App settings are incomplete: {', '.join(missing)} unset")
    return MergeCredential(APP, tuple(app))


MERGE_IDENTITY_ENV = "AI_AUDIT_MERGE_IDENTITY"
MERGE_OWNER_ENV = "AI_AUDIT_MERGE_OWNER"


def merge_identity() -> str:
    """The GitHub login the merge credential acts as, or "" until one is known. The nightly reconciliation tells
    the route's merges from others' by it. ``AI_AUDIT_MERGE_IDENTITY`` when set (a machine user, or
    ``<app-slug>[bot]``); else, with a GitHub App configured, ``<app-slug>[bot]`` from ``GET /app`` (cached);
    "" when that can't be read (logged, by reason only)."""
    explicit = os.getenv(MERGE_IDENTITY_ENV, "").strip()
    if explicit or merge_credential().kind != APP:
        return explicit
    from auditor import merge_app

    settings = merge_app.settings_from_env()
    try:
        return merge_app.tokens_for(settings).identity() if settings else ""
    except merge_app.MintError as exc:
        logger.warning("merge identity: the GitHub App's slug couldn't be read: %s", exc.reason)
        return ""


def merge_owners() -> set[str]:
    """The owner's GitHub login(s), comma-separated: their merges into dev are a person's, never an alert."""
    return {x.strip() for x in os.getenv(MERGE_OWNER_ENV, "").split(",") if x.strip()}
