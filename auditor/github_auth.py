"""The GitHub tokens from the environment, in one leaf module so anything can read them without importing the
merge poller (and through it the merge hook).

Two settings, never mixed: :func:`github_token` is the API's read token (PRs, diffs, CI state, the nightly
lists); :func:`merge_token` is the merge route's own identity (``AI_AUDIT_MERGE_TOKEN``: a GitHub App installation
token or a fine-grained token with merge rights on the suite repos only, docs/deployment.md). The merge route
refuses to merge without the second and never falls back to the first."""

from __future__ import annotations

import os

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


MERGE_IDENTITY_ENV = "AI_AUDIT_MERGE_IDENTITY"
MERGE_OWNER_ENV = "AI_AUDIT_MERGE_OWNER"


def merge_identity() -> str:
    """The GitHub login the merge token acts as (``<app-slug>[bot]`` for an App), or "" until one is configured.
    The nightly reconciliation tells the route's merges from others' by it."""
    return os.getenv(MERGE_IDENTITY_ENV, "").strip()


def merge_owners() -> set[str]:
    """The owner's GitHub login(s), comma-separated: their merges into dev are a person's, never an alert."""
    return {x.strip() for x in os.getenv(MERGE_OWNER_ENV, "").split(",") if x.strip()}
