"""Is everything a scheduled job needs up, and is every schedule still going to fire? (the watchdog's ``services`` and
``jobs`` checks)

Wiki search was down on 2026-12-19 because one address in ``.env`` had changed. Nothing said so: each caller logged its
own failure, and the watchdog looked at models, spend and scanners, not at the services under them.

- ``services``: one free, read-only probe per service this host is configured to use (:func:`dependencies`; one whose
  setting is unset is left out, not failed). Each names the jobs that need it, so an alert says what will break. A probe
  that fails is tried once more before it counts. A service a job can do without (``needed=False``) is a warning.
- ``jobs``: from the timers snapshot the watchdog has just written (``auditor/timers.py``): a job whose last run failed,
  whose timer is off, or whose timer is on with no next run or one that is long past. A job paused on purpose is left
  out, and so is the watchdog itself: it exits 1 when it finds something, which is it working. When it stops, the age of
  its report says so (``auditor/alerts.py``).

The GPU broker isn't probed: a lease fails open by design, so no job stops without it. A model provider's key is probed
with its free model list; Anthropic's is the ``model`` check's. Nothing here calls a paid model or writes anything, and
a webhook is never posted to (a test event would be a real one): its route only has to answer.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import requests
import yaml

logger = logging.getLogger(__name__)

TIMEOUT_S = 10.0
RETRY_AFTER_S = 3.0
LATE_S = 3600.0  # a next run this far in the past never came
SNAPSHOT_STALE_S = 3 * 3600.0
WATCHDOG_UNIT = "ai-audit-watchdog"
NIGHT_LOOP_UNIT = "ai-audit-pack-loop"
PACK_LOOPS = ("pack-loop", "pack-loop-day")
BOTS = ("merge-bot", "red-ci-bot", "review-bot", "conflict-resolution-bot")

Probe = Callable[[], str]  # "" when the service is up, else why not


@dataclass(frozen=True, slots=True)
class Dependency:
    id: str
    label: str
    probe: Probe
    affects: tuple[str, ...]  # the jobs (or pages) that stop or lose something without it
    next_step: str
    needed: bool = True  # False: the jobs go on without it, so it is a warning


def step_text(next_step: str, commands: list[str]) -> str:
    """A next step and its commands as one line, for where they can't be shown apart (a webhook, a terminal)."""
    said = "; ".join(f"`{c}`" for c in commands)
    return f"{next_step} ({said})" if next_step and said else next_step or said


# ── probes ──────────────────────────────────────────────────────────────────

def http_problem(url: str, *, any_answer: bool = False) -> str:
    """Why *url* isn't serving, or "". A redirect is followed to its answer: a proxy's own redirect (to https, to a
    login) says nothing of the service behind it. With *any_answer*, a redirect or a refusal (401, 403, 405) is a service
    that is up; a 404 never is, since a reverse proxy answers that for a name it doesn't map."""
    from conductor.webhook import redact_url

    try:
        r = requests.get(url, timeout=TIMEOUT_S, allow_redirects=not any_answer)
    except requests.RequestException as exc:  # its text can quote the whole URL, and a webhook's holds its credential
        return f"{redact_url(url)}: {type(exc).__name__}"
    up = r.status_code < 400 or (any_answer and r.status_code in (400, 401, 403, 405, 422))
    return "" if up else f"{redact_url(url)} answered HTTP {r.status_code}"


def _database() -> str:
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import SQLAlchemyError

    from auditor.settings import get_settings

    url = get_settings().database_url
    args = {"connect_timeout": int(TIMEOUT_S)} if url.startswith("postgres") else {}
    engine = None
    try:
        try:
            engine = create_engine(url, connect_args=args)
        except SQLAlchemyError as exc:  # a bad URL: its message quotes the URL, which can hold the password
            return f"{type(exc).__name__}: the database URL is not usable"
        except ImportError as exc:  # create_engine imports the URL's DBAPI driver: missing, it is not a SQLAlchemyError
            return f"{type(exc).__name__}: the database driver is not installed"
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        return f"{type(exc).__name__}: {str(exc).splitlines()[0][:200]}"
    finally:
        if engine is not None:
            engine.dispose()
    return ""


def _redis() -> str:
    import redis

    from auditor.settings import get_settings

    client = redis.from_url(get_settings().redis_url, socket_connect_timeout=TIMEOUT_S, socket_timeout=TIMEOUT_S)
    try:
        client.ping()
    except redis.RedisError as exc:
        return f"{type(exc).__name__}: {str(exc)[:200]}"
    finally:
        client.close()
    return ""


def _github() -> str:
    """GitHub's API with the configured token. ``/rate_limit`` is free and doesn't count against the limit."""
    from auditor.github_auth import github_token

    try:
        r = requests.get("https://api.github.com/rate_limit", timeout=TIMEOUT_S,
                         headers={"Authorization": f"Bearer {github_token()}"})
    except requests.RequestException as exc:
        return f"api.github.com: {type(exc).__name__}"
    if r.status_code != 200:
        return f"api.github.com answered HTTP {r.status_code}" + (" (the token is dead)" if r.status_code == 401 else "")
    try:
        body = r.json()
    except ValueError:
        return "api.github.com answered HTTP 200 with a body that is not JSON"
    if not isinstance(body, dict):
        return "api.github.com answered HTTP 200 with JSON that is not an object"
    resources = body.get("resources")
    core = (resources.get("core") if isinstance(resources, dict) else None) or {}
    if not isinstance(core, dict):
        core = {}
    return "the token's hourly request limit is used up" if core.get("remaining") == 0 else ""


def _rag_search() -> str:
    """One real search: a wrong address, a missing key, the embedder and the collection all fail here."""
    from auditor import rag_client

    try:
        rag_client.search("health check", top_k=1, timeout=30)
    except (RuntimeError, ValueError) as exc:
        return str(exc).split(": HTTP", 1)[0][:300]  # without the pool and retry text urllib3 adds
    return ""


def _token_kept_back(url: str, token_env: str) -> str:
    """Why a webhook's sender keeps *token_env*'s token from *url* and so sends nothing (plain http to a host that is
    neither this machine nor listed, ``auditor/http_credential.py``), or "" when it would send."""
    from auditor import http_credential

    if not (token_env and os.getenv(token_env, "").strip()):
        return ""
    try:
        http_credential.check(url.strip(), what=token_env)
    except http_credential.CredentialRefused as exc:
        return f"{exc}: until then nothing is sent to it"
    return ""


def _configured_rag() -> bool:
    return any(os.getenv(k, "").strip() for k in ("RAG_CHAT_URL", "AI_AUDIT_RAG_INGEST_URL", "RAG_INGEST_URL"))


# ── what this host depends on ───────────────────────────────────────────────

def dependencies() -> list[Dependency]:
    from auditor import limits, rag_client
    from auditor.finding_embeddings import load_embedder
    from auditor.github_auth import github_token
    from auditor.llm_client import probe_provider_key
    from auditor.profile import active
    from auditor.providers import BY_ID, key_set, key_var
    from auditor.settings import get_settings
    from conductor.publish import public_base_url
    from conductor.webhook import (
        MITHRANDIR_TOKEN_ENV,
        extra_webhook_targets,
        mithrandir_webhook_url,
    )

    cfg = get_settings()
    out = [Dependency("database", "Audit database", _database, ("batch-review", "docker-ecosystem", "this site"),
                      "Start the database container, or fix DATABASE_URL in .env")]
    if base := public_base_url():
        out.append(Dependency("api", "Audit API, at the address agents use",
                              lambda: http_problem(f"{base}/audit/health"), (*PACK_LOOPS, *BOTS, "tag-nightly"),
                              "docker compose up -d --build audit-api audit-web; if both are up, the reverse proxy's entry for "
                              "AI_AUDIT_PUBLIC_BASE_URL is the fault"))
    if github_token():
        out.append(Dependency("github", "GitHub API", _github,
                              ("merge-poll", "batch-review", "tag-nightly", *PACK_LOOPS, *BOTS),
                              "Check githubstatus.com; if GitHub is up, renew GITHUB_TOKEN"))
    if os.getenv("REDIS_URL", "").strip():
        out.append(Dependency("redis", "Redis (the run lock)", _redis, ("batch-review", "docker-ecosystem"),
                              "Start Redis, or fix REDIS_URL in .env", needed=cfg.redis_lock_required))
    if cfg.s3_endpoint_url and cfg.s3_bucket:
        out.append(Dependency("s3", "Report archive (S3)", lambda: http_problem(cfg.s3_endpoint_url, any_answer=True),
                              ("batch-review", "docker-ecosystem"), "Start MinIO, or fix S3_ENDPOINT_URL in .env"))
    if _configured_rag() and active() is None:  # a profile never uses the suite's search
        ingest = rag_client.ingest_url().rstrip("/").removesuffix("/ingest")
        out.append(Dependency("rag-ingest", "Wiki and pack indexing (rag-ingest)", lambda: http_problem(f"{ingest}/health"),
                              ("batch-review", "wiki-refresh"),
                              "Start rag-ingest (agent-composer), or fix AI_AUDIT_RAG_INGEST_URL in .env", needed=False))
        out.append(Dependency("rag-search", "Wiki and pack search (rag-chat)", _rag_search,
                              ("agents' search", "wiki search"),
                              "Start rag-chat (agent-composer), or fix RAG_CHAT_URL in .env and recreate audit-api"))
    try:
        emb = load_embedder()
    except (ValueError, yaml.YAMLError) as exc:  # its own failure: the other services are still probed
        emb, bad = None, f"its settings can't be read: {exc}"
        out.append(Dependency("embedder", "Finding embedder", lambda: bad, ("batch-review",),
                              "Fix AI_AUDIT_FINDING_EMBEDDER* in .env or config/embedder.yaml"))
    if emb and emb.provider == "ollama" and emb.endpoint:
        tags = emb.endpoint.rsplit("/api/", 1)[0] + "/api/tags"
        out.append(Dependency("embedder", "Finding embedder (Ollama)", lambda: http_problem(tags), ("batch-review",),
                              "Start Ollama, or fix AI_AUDIT_FINDING_EMBEDDER_ENDPOINT in .env", needed=False))
    budgets = limits.pack_loop_night_usd()
    for pid in ("xai", "gemini"):
        if key_set(pid) and budgets.get(pid) is not None:
            out.append(Dependency(f"provider-{pid}", f"{BY_ID[pid].label} API", partial(probe_provider_key, pid), PACK_LOOPS[:1],
                                  f"Check the provider's status page, then the key in {key_var(pid)}"))
    hooks = [("mithrandir", mithrandir_webhook_url(), MITHRANDIR_TOKEN_ENV)] if active() is None else []
    targets, errors = extra_webhook_targets()
    for i, error in enumerate(errors):  # a target the sender skips with only a log line
        out.append(Dependency(f"webhook-settings-{i}", "Status webhook settings", partial(str, error),
                              ("alerts and night reports sent there",), "Fix AI_AUDIT_STATUS_WEBHOOKS in .env"))
    for t in targets:
        if t.token_env and not os.getenv(t.token_env, "").strip():
            out.append(Dependency(f"webhook-{t.name}", f"Status webhook {t.name}",
                                  partial(str, f"{t.token_env} is unset, so nothing is sent to it"),
                                  ("alerts and night reports sent there",), f"Set {t.token_env} in .env"))
        else:
            hooks.append((t.name, t.url, t.token_env))
    for name, url, token_env in hooks:
        if url and (kept := _token_kept_back(url, token_env)):  # the sender skips it with only a log line
            out.append(Dependency(f"webhook-{name}", f"Status webhook {name}", partial(str, kept),
                                  ("alerts and night reports sent there",),
                                  "Give it an https URL in .env, or list its host:port in ARGUS_PLAIN_HTTP_KEY_HOSTS "
                                  "(the suite file)"))
        elif url:
            out.append(Dependency(f"webhook-{name}", f"Status webhook {name}",
                                  partial(http_problem, url, any_answer=True), ("alerts and night reports sent there",),
                                  f"Start {name}, or fix its URL in .env: until then its alerts show only on this site"))
    return out


# ── the checks ──────────────────────────────────────────────────────────────

def _try(dep: Dependency, retry_after_s: float) -> str:
    why = ""
    for attempt in range(2):
        if attempt:
            time.sleep(retry_after_s)
        try:
            why = dep.probe()
        except Exception as exc:  # a probe that can't run is a service nobody can vouch for
            logger.warning("service probe %s crashed", dep.id, exc_info=True)
            why = f"the probe failed: {type(exc).__name__}: {str(exc)[:200]}"
        if not why:
            return ""
    return why


def check_services(*, deps: list[Dependency] | None = None, retry_after_s: float = RETRY_AFTER_S) -> list[dict[str, Any]]:
    """One check per service, as ``watchdog.Check`` fields. Probed side by side: several down at once is when the
    timeouts would add up."""
    deps = dependencies() if deps is None else deps
    if not deps:
        return [{"name": "services", "status": "ok", "detail": "no service configured"}]
    with ThreadPoolExecutor(max_workers=len(deps)) as pool:
        whys = list(pool.map(lambda d: _try(d, retry_after_s), deps))
    return [{"name": f"services:{d.id}", "status": "ok", "detail": f"{d.label} is up"} if not why else
            {"name": f"services:{d.id}", "status": "fail" if d.needed else "warn", "detail": f"{d.label} is down: {why}",
             "next_step": d.next_step, "alert_key": "down", "affects": list(d.affects)}
            for d, why in zip(deps, whys, strict=True)]


def _when(stamp: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(stamp or ""))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _night_used(unit: str, output_dir: str | Path, now: datetime) -> bool:
    """Whether *unit* is the nightly pack loop and tonight's one run is used: its ExecCondition skips a start now."""
    from auditor.night_start import started_tonight

    return unit == NIGHT_LOOP_UNIT and bool((started_tonight(output_dir, now=now.astimezone()) or {}).get("worked"))


def _job_problem(u: dict[str, Any], now: datetime, output_dir: str | Path) -> tuple[str, str, list[str], str] | None:
    """What is wrong with one unit of the snapshot, the next step, its commands and the alert key, or None."""
    from auditor.timers import last_finished

    name = str(u["unit"])
    if u.get("paused"):  # first: the snapshot still reads "fail" for a paused job whose last run failed
        return None
    running = u.get("state") in ("active", "activating", "deactivating", "reloading")
    last = last_finished(u.get("runs") or []) or {}
    # A job running again has not recovered until that run succeeds. One that starts on the hour, as the watchdog does,
    # is running at nearly every look: its failures would never be said.
    if u.get("health") == "fail" or (running and last.get("result") == "failed"):
        if last.get("result") != "failed":  # systemd says it failed, the journal doesn't
            last = {}
        at = str(last.get("started_at") or u.get("last_start") or "")
        why = str(last.get("detail") or u.get("result") or "failed")
        es = u.get('exit_status')
        shown = '?' if es is None else es
        code = "" if running else f", exit {shown}"  # while it runs, systemd's is this run's
        commands = [f"journalctl --user -u {name}.service -n 100 --no-pager"]
        if running:
            step = "Read its log. This clears if the run going now succeeds"
        elif _night_used(name, output_dir, now):
            step = ("Read its log and fix the cause. Don't start it again: it runs once a night and tonight's run is "
                    "used, so a start is skipped. This clears when the next night's run succeeds")
        else:
            step = "Read its log, fix the cause, then start it again"
            commands.append(f"systemctl --user start {name}.service")
        return (f"its last run failed ({why}{code})" + (f", started {at}" if at else "")
                + (", and it is running again now" if running else ""),
                step, commands,
                f"failed:{why}")  # not the start: a job that fails every few minutes would alert every hour
    if u.get("started_by") or running:
        return None
    restart = [f"systemctl --user restart {name}.timer"]
    if not u.get("enabled"):
        # ``warn`` is how the snapshot marks a unit that has a timer: one with none of its own is started by hand
        return ("its timer is off, so it will not run", "Turn its timer on",
                [f"systemctl --user enable --now {name}.timer"], "off") if u.get("health") == "warn" else None
    if not u.get("schedule"):
        return None
    due = _when(u.get("next_run"))
    if due is None:
        return "its timer is on but has no next run", "Restart its timer", restart, "no-next"
    if (now - due).total_seconds() > LATE_S:
        return f"it was due {due.isoformat()} and has not run", "Restart its timer", restart, "late"
    return None


def check_jobs(output_dir: str | Path, *, now: datetime | None = None) -> list[dict[str, Any]]:
    from auditor.timers import REPORT_NAME

    now = now or datetime.now(UTC)
    path = Path(output_dir) / REPORT_NAME
    step = {"next_step": "Take the snapshot on the host and read its error", "commands": ["ai-audit timers"]}
    if not path.is_file():
        return [{"name": "jobs:snapshot", "status": "warn", "detail": "no timers snapshot, so no job was checked",
                 **step, "alert_key": "missing", "unread": True}]
    snap = json.loads(path.read_text(encoding="utf-8"))
    at = _when(snap.get("generated_at"))
    if at is None or (now - at).total_seconds() > SNAPSHOT_STALE_S:
        return [{"name": "jobs:snapshot", "status": "fail", **step, "alert_key": "stale", "unread": True,
                 "detail": f"the timers snapshot is from {snap.get('generated_at')}, so no job was checked"}]
    units = [u for u in snap.get("units") or [] if u.get("unit") and u.get("unit") != WATCHDOG_UNIT]
    out: list[dict[str, Any]] = []
    for u in units:
        if problem := _job_problem(u, now, output_dir):
            why, next_step, commands, key = problem
            short = str(u["unit"]).removeprefix("ai-audit-")
            starts = [str(o["unit"]).removeprefix("ai-audit-") for o in units if o.get("started_by") == u["unit"]]
            out.append({"name": f"jobs:{u['unit']}", "status": "fail", "detail": f"{short}: {why}",
                        "next_step": next_step, "commands": commands, "alert_key": key,
                        "affects": [short, *starts]})
    return out or [{"name": "jobs", "status": "ok", "detail": f"{len(units)} job(s), none failed, off or overdue"}]
