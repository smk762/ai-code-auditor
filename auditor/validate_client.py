"""A client for the audit API's ``POST /audit/validate_patch``, for the jobs that re-validate merged or waiting fixes
(``revalidate``, ``awaiting_evidence``). A leaf: it imports neither of them, nor the trust metrics, so the merge-trust
module can read PRs through ``awaiting_evidence`` while the trust metrics read merge trust (#546)."""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from auditor import http_credential, http_open

Poster = Callable[[dict[str, Any]], dict[str, Any]]


def test_timeout_s() -> int:
    """The validator's per-run test limit (``validate.test_timeout_s`` in config/limits.yaml)."""
    from auditor import limits

    return limits.count("validate.test_timeout_s")


def request_timeout_s(per_run_s: int | None = None) -> int:
    """How long a client waits for one validate_patch answer: three test runs of *per_run_s* (the patched run, the
    base run that judges its failures, and a repro or flake rerun), plus ten minutes for exports, envs and scans.
    Shorter, the client gives up on a run the server is still doing, and a resend starts a duplicate."""
    return 3 * (per_run_s or test_timeout_s()) + 600


def _token(origin: str) -> str:
    """What a job's requests are sent with. ``ai-audit revalidate`` run in an agent session sends that session's own
    token, alone: if the server refuses it, the run fails instead of going out as someone else. Everything else sends
    the host jobs' token (#310). ``awaiting-evidence`` always does: it validates other agents' open PRs, and a run is
    credited to its token's agent (``merge_trust.credited_agent``), so a session's token there would take or cancel
    the credit of the agent that wrote the fix. A revalidation credits nobody whatever token sends it."""
    from auditor.agent_tokens import ENV_VAR, job_token

    own = os.getenv(ENV_VAR, "").strip() if origin == "revalidate" else ""
    return own or job_token()


def api_poster(api_base: str = "", timeout_s: int | None = None, busy_wait_s: float | None = None,
               sleep: Callable[[float], None] = time.sleep, origin: str = "revalidate") -> Poster:
    """POST to validate_patch. When every validation slot is taken (429), wait as long as the API's
    ``Retry-After`` says and try again, for up to *busy_wait_s* in all (``AI_AUDIT_REVALIDATE_BUSY_WAIT_S``,
    default 1800): agents' own validations come first, and a refusal says nothing about the fix. *timeout_s* is the
    HTTP wait for one answer (default :func:`request_timeout_s`)."""
    from conductor.publish import public_base_url

    timeout_s = timeout_s or request_timeout_s()
    budget = busy_wait_s if busy_wait_s is not None else float(os.getenv("AI_AUDIT_REVALIDATE_BUSY_WAIT_S", "1800"))

    base = (api_base or public_base_url()).rstrip("/")
    from auditor import action_log

    # *origin* and one session id per run, so the action log tells this job's validations from agents'
    run = f"{origin}-{datetime.now(UTC):%Y%m%dT%H%M%S}-{os.getpid()}"
    headers = {"Content-Type": "application/json", **action_log.origin_headers(origin, run)}
    tok = _token(origin)

    def post(body: dict[str, Any]) -> dict[str, Any]:
        if not base:  # no built-in host: refuse rather than guess where the API is
            raise ValueError("revalidate needs the audit API: set AI_AUDIT_PUBLIC_BASE_URL or pass api_base")
        waited = 0.0
        while True:
            req = http_credential.request(f"{base}/audit/validate_patch", credential=("X-API-Token", tok),
                                          data=json.dumps(body).encode(), headers=headers, method="POST",
                                          what="the audit API token")
            try:
                with http_open.urlopen(req, timeout=timeout_s) as resp:  # http(s) only: the base comes from env
                    raw = resp.read(10 * 1024 * 1024 + 1)
                    if len(raw) > 10 * 1024 * 1024:
                        raise ValueError(f"validate_patch response exceeded {10 * 1024 * 1024} bytes")
                    return json.loads(raw.decode("utf-8", errors="replace"))  # bad bytes: a ValueError
            except urllib.error.HTTPError as exc:
                if exc.code != 429 or waited >= budget:
                    raise
                try:
                    pause = float(exc.headers.get("Retry-After") or 30)
                except ValueError:
                    pause = 30.0
                pause = max(1.0, min(pause, budget - waited))
                sleep(pause)
                waited += pause

    return post
