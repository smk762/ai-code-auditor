"""Early warning (#364): alert when an expected signal goes missing.

Two stages failed silently for days in late 2026: Haiku merge audits 404'd on a stale Ollama endpoint from 11-22 to
12-05, and semgrep refused ``--config=auto`` with metrics off from 11-28 to 12-05. Both ran and produced nothing, and
each only logged a warning. So these checks look for a signal that should be there, not for an error in a log:

- ``model``: a free ``count_tokens`` for each Anthropic model a lane is configured with (scan, conductor, workers,
  PR review). A wrong endpoint or a dead key fails here before it fails every call.
- ``lanes``: a spend lane that spent on several of the last 7 days and nothing in the last day. A broken model stops
  spend first; this caught the Haiku failure the day after it began, in a replay of the ledger.
- ``retries``: merges the poll stopped retrying (at ``merge_retry_max``) or that stayed unaudited for 2 days.
- ``poll``: a repo whose dev tip the hourly poll couldn't read for a day (a 404 is a token that can't see the repo).
- ``canary``: a seeded file every installed scanner must flag. A scanner that is installed but flags nothing is
  failing; one that isn't installed is a warning, since its findings never appear.

The host timer runs every check, then ``model`` and ``canary`` again inside the API container (where merge audits run,
with its own env and its own semgrep), so a container whose env drifted from ``.env`` is caught too. A failure is sent
to the status webhooks once per reason and again after a day; a recovery is sent once. Nothing here calls a paid model.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from auditor import limits
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

REPORT_NAME = "watchdog.json"
ALERT_STATE_NAME = "watchdog_alerts.json"
ALERT_EVERY_S = 24 * 3600
CHECKS = ("model", "lanes", "retries", "poll", "canary")
CONTAINER_CHECKS = ("model", "canary")
DAY = 86400.0

# A shell=True call and an eval: semgrep's p/default flags both (subprocess-shell-true, eval-detected), and bandit
# flags both (B602, B307). Anything that runs a scanner on this and gets nothing back is not scanning.
CANARY_PY = '''import subprocess


def run(cmd):
    subprocess.call(cmd, shell=True)
    return eval(cmd)
'''


@dataclass(slots=True)
class Check:
    name: str
    status: str  # ok | warn | fail
    detail: str
    next_step: str = ""


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


# ── model ───────────────────────────────────────────────────────────────────

def _anthropic_probe(model: str) -> str:
    """'' when ``count_tokens`` for *model* succeeds on the SDK's default URL and key, else why not. Free."""
    try:
        import anthropic

        anthropic.Anthropic(max_retries=1, timeout=15.0).messages.count_tokens(
            model=model, messages=[{"role": "user", "content": "ping"}])
    except Exception as exc:  # noqa: BLE001 — any failure here means every call on this model fails too
        return f"{type(exc).__name__}: {str(exc)[:300]}"
    return ""


def _scan_probe() -> tuple[bool, str, str]:
    from auditor.llm_client import LLMClient

    client = LLMClient()
    ok, reason = client.health_check()
    return ok, str(reason), f"{client.provider}/{client.model}"


def check_models(*, scan_probe: Callable[[], tuple[bool, str, str]] | None = None,
                 probe: Callable[[str], str] | None = None) -> list[Check]:
    """One check for the scan model (through the client the scan uses, so its endpoint is the one probed) and one
    per distinct Anthropic model the conductor's lanes use. A non-Anthropic model is listed, not probed."""
    from conductor.llm import _is_anthropic, load_conductor_models

    out: list[Check] = []
    try:
        ok, reason, label = (scan_probe or _scan_probe)()
    except Exception as exc:  # noqa: BLE001 — a probe that can't run is a failed probe
        ok, reason, label = False, f"{type(exc).__name__}: {exc}", "scan"
    out.append(Check(f"model:scan ({label})", "ok" if ok else "fail", reason[:400],
                     "" if ok else "Check AI_AUDIT_LLM_PROVIDER/MODEL/ENDPOINT and the key in .env, then recreate "
                                   "audit-api (docker compose up -d audit-api) so it reads them"))
    models = load_conductor_models()
    lanes: dict[str, list[str]] = {}
    for lane, model in (("conductor", models.conductor), ("workers", models.workers),
                        ("pr_review", models.pr_review)):
        lanes.setdefault(model, []).append(lane)
    run = probe or _anthropic_probe
    for model, names in lanes.items():
        name = f"model:{'+'.join(names)} ({model})"
        if not _is_anthropic(model):
            out.append(Check(name, "ok", "not probed (not an Anthropic model)"))
            continue
        why = run(model.split("/", 1)[-1])
        out.append(Check(name, "fail" if why else "ok", why or "ok (count_tokens)",
                         "Check the model name and ANTHROPIC_API_KEY in .env" if why else ""))
    return out


# ── lanes ───────────────────────────────────────────────────────────────────

# Lanes that run in campaigns (an eval, a one-off labelling pass), so a quiet day after one is expected.
DEFAULT_QUIET_IGNORE = "eval,fixer_eval,recurrence,prose_rules,ask"


def check_lanes(*, ledger_path: str | Path | None = None, now: float | None = None) -> list[Check]:
    """A lane that spent on at least ``AI_AUDIT_WATCHDOG_ACTIVE_DAYS`` (3) days of the week up to its last spend,
    and nothing in the last ``AI_AUDIT_WATCHDOG_QUIET_H`` (24) hours, has stopped: a model or endpoint failure stops
    spend before anything else shows it. It stays flagged until it spends again, for up to
    ``watchdog.quiet_max_days`` (config/limits.yaml); then it is reported once as no longer watched. Activity is measured
    before the last spend, not before now, so a stopped lane doesn't read as recovered when its busy days age out.
    Campaign lanes (``AI_AUDIT_WATCHDOG_QUIET_IGNORE``) are skipped."""
    from auditor.spend_ledger import DEFAULT_PATH, SpendLedger

    now = time.time() if now is None else now
    quiet_s = _int_env("AI_AUDIT_WATCHDOG_QUIET_H", 24) * 3600
    active_days = _int_env("AI_AUDIT_WATCHDOG_ACTIVE_DAYS", 3)
    max_s = limits.number("watchdog.quiet_max_days") * DAY
    ignore = {s.strip() for s in os.getenv("AI_AUDIT_WATCHDOG_QUIET_IGNORE", DEFAULT_QUIET_IGNORE).split(",")
              if s.strip()}
    db = Path(ledger_path or os.getenv("AI_AUDIT_SPEND_DB", DEFAULT_PATH))
    if not db.is_file():
        return [Check("lanes", "warn", f"no spend ledger at {db}", "Nothing to compare against yet")]
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(spend)")}
            # One day past the watch window, so a lane that just left it is reported once as no longer watched.
            where, args = "ts >= ? AND ts < ?", [now - max_s - 8 * DAY, now]
            if "profile" in cols:
                where += " AND profile = ?"
                args.append(SpendLedger.scope())
            rows = [(lane, float(ts)) for lane, ts in conn.execute(f"SELECT lane, ts FROM spend WHERE {where}", args)]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return [Check("lanes", "fail", f"spend ledger {db} unreadable: {exc}", "Check the file and its mount")]
    last: dict[str, float] = {}
    for lane, ts in rows:
        last[lane] = max(last.get(lane, 0.0), ts)
    days: dict[str, set[int]] = {}
    week: dict[str, list[float]] = {}
    for lane, ts in rows:
        if ts > last[lane] - 7 * DAY:
            days.setdefault(lane, set()).add(int(ts // DAY))
            week.setdefault(lane, []).append(ts)
    out: list[Check] = []
    recent = 0
    for lane in sorted(last):
        if last[lane] >= now - 7 * DAY:
            recent += 1
        # Quiet means longer than the lane's own longest silence in its active week: a nightly lane that skips a
        # night isn't stopped, a lane that spends every few hours is after a day.
        stamps = sorted(week[lane])
        usual = max((b - a for a, b in zip(stamps, stamps[1:], strict=False)), default=0.0)
        if lane in ignore or last[lane] >= now - max(quiet_s, usual) or len(days[lane]) < active_days:
            continue
        since = datetime.fromtimestamp(last[lane], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if last[lane] < now - max_s:
            if last[lane] >= now - max_s - DAY:
                out.append(Check(f"lanes:{lane}", "ok", f"quiet since {since}, over the watch window: no longer "
                                 "watched until it spends again"))
            continue
        out.append(Check(f"lanes:{lane}", "fail",
                         f"spent on {len(days[lane])} days of the week up to {since}, nothing since (its longest "
                         f"silence that week was {usual / 3600:.0f}h)",
                         f"Find what stopped the {lane} lane: its timer or service log, then the model check. "
                         "If the lane is finished, add it to AI_AUDIT_WATCHDOG_QUIET_IGNORE"))
    if not any(c.status == "fail" for c in out):
        out.append(Check("lanes", "ok", f"{recent} lane(s) spent in the last 7 days; none went quiet"))
    return out


# ── merge retries and the poll ─────────────────────────────────────────────

def _age_s(stamp: str, now: float) -> float | None:
    try:
        return now - datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _state(state_path: Path | None) -> dict[str, Any]:
    from auditor.merge_state import load_state, merge_poll_state_path

    return load_state(state_path or merge_poll_state_path())


def check_retries(*, state_path: Path | None = None, now: float | None = None) -> list[Check]:
    from auditor.merge_state import attempts_of, merge_retry_max

    now = time.time() if now is None else now
    pending = dict(_state(state_path).get("pending") or {})
    limit = merge_retry_max()
    stuck = sorted(r for r, e in pending.items() if attempts_of(e) >= limit)
    old = sorted(r for r, e in pending.items() if r not in stuck
                 and (_age_s(e.get("first_failed_at", ""), now) or 0) >= 2 * DAY)
    out: list[Check] = []
    if stuck:
        errors = sorted({str(pending[r].get("error") or "")[:160] for r in stuck})
        out.append(Check("retries:exhausted", "fail",
                         f"{len(stuck)} merge(s) not audited after {limit} attempts, no longer retried: "
                         f"{', '.join(stuck)}. Error(s): {' | '.join(errors)}",
                         "Fix the error, then set those entries' attempts to 0 in reports/merge_poll_state.json "
                         "(or run ai-audit merge-refresh --repo <name> --schedule); the next poll retries them"))
    if old:
        out.append(Check("retries:old", "warn", f"{len(old)} merge(s) unaudited for over 2 days: {', '.join(old)}",
                         "Read each entry's error in reports/merge_poll_state.json"))
    if not out:
        out.append(Check("retries", "ok", f"{len(pending)} merge(s) pending, none stuck"))
    return out


def check_poll(*, state_path: Path | None = None, now: float | None = None) -> list[Check]:
    now = time.time() if now is None else now
    hours = _int_env("AI_AUDIT_WATCHDOG_POLL_ERROR_H", 24)
    repos = dict(_state(state_path).get("repos") or {})
    failing = {r: e for r, e in repos.items() if e.get("error")}
    long = sorted(r for r, e in failing.items() if (_age_s(e.get("failing_since", ""), now) or 0) >= hours * 3600)
    if long:
        detail = "; ".join(f"{r}: {str(failing[r]['error'])[:200]}" for r in long)
        return [Check("poll", "fail", f"{len(long)} repo(s) unreadable by the merge poll for over {hours}h: {detail}",
                      "A 404 on every branch is a GITHUB_TOKEN that can't see the repo: grant it the repo, or "
                      "drop the repo from config/repo_mirrors.yaml")]
    if failing:
        return [Check("poll", "warn", f"{len(failing)} repo(s) failed the last poll: {', '.join(sorted(failing))}")]
    return [Check("poll", "ok", f"{len(repos)} repo(s) polled cleanly")]


# ── canary ──────────────────────────────────────────────────────────────────

class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def check_canary(*, which: Callable[[str], str | None] | None = None) -> list[Check]:
    """Run the scanners the scans use on a seeded file. Installed and silent is a failure (with the scanner's own
    warning, which is otherwise only logged); not installed is a warning."""
    from auditor import static_tools

    which = which or static_tools.tool_path  # the lookup the scans use, so the canary can't see a tool they don't
    out: list[Check] = []
    with tempfile.TemporaryDirectory(prefix="watchdog-canary-") as tmp:
        target = Path(tmp) / "canary.py"
        target.write_text(CANARY_PY, encoding="utf-8")
        for tool, run in (("semgrep", static_tools._run_semgrep), ("bandit", static_tools._run_bandit)):
            if which(tool) is None:
                out.append(Check(f"canary:{tool}", "warn", f"{tool} is not installed here, so scans never report "
                                 f"its findings", f"Install {tool}, or stop calling it from auditor/static_tools.py"))
                continue
            cap = _Capture()
            logging.getLogger(static_tools.__name__).addHandler(cap)
            try:
                found = run("watchdog-canary", [str(target)])
            except Exception as exc:  # noqa: BLE001 — a scanner that crashes is a failed canary, reported as one
                found, cap.lines = [], [*cap.lines, f"{type(exc).__name__}: {exc}"]
            finally:
                logging.getLogger(static_tools.__name__).removeHandler(cap)
            if found:
                out.append(Check(f"canary:{tool}", "ok", f"flagged the canary ({len(found)} finding(s))"))
            else:
                why = " | ".join(cap.lines)[:400] or "no warning logged"
                out.append(Check(f"canary:{tool}", "fail", f"{tool} ran and flagged nothing on the canary: {why}",
                                 f"Run {tool} by hand on a file with subprocess shell=True; every scan is missing "
                                 f"its findings until it flags one"))
    return out


# ── the container ──────────────────────────────────────────────────────────

def container_name() -> str:
    return os.getenv("AI_AUDIT_WATCHDOG_CONTAINER", "audit-api").strip()


def check_container(name: str, *, runner: Callable[[list[str]], subprocess.CompletedProcess] | None = None) -> list[Check]:
    """``model`` and ``canary`` inside the container, named ``<container>: ...``."""
    cmd = ["docker", "exec", name, "ai-audit", "watchdog", "--only", ",".join(CONTAINER_CHECKS), "--json",
           "--no-alert", "--no-container"]
    run = runner or (lambda c: subprocess.run(c, capture_output=True, text=True, timeout=600, check=False))
    try:
        proc = run(cmd)
    except (OSError, subprocess.SubprocessError) as exc:
        return [Check(f"{name}: reachable", "fail", f"docker exec failed: {exc}",
                      f"Is docker running and the {name} container up? (docker compose up -d {name})")]
    try:
        report = json.loads(proc.stdout or "")
    except ValueError:
        err = (proc.stderr or proc.stdout or "").strip()[-400:]
        step = (f"Rebuild {name} so its ai-audit has the watchdog (docker compose up -d --build {name})"
                if "invalid choice" in err else f"Start {name}: docker compose up -d {name}")
        return [Check(f"{name}: reachable", "fail", f"exit {proc.returncode}: {err or 'no output'}", step)]
    # The container always runs its checks (CONTAINER_CHECKS), and each reports at least one result: a payload
    # with none (an error object, `"checks": []`, a malformed entry) is a failed run, never "nothing to report".
    checks = report.get("checks") if isinstance(report, dict) else None
    out = [Check(f"{name}: {c['name']}", str(c["status"]), str(c.get("detail") or ""), str(c.get("next_step") or ""))
           for c in checks or [] if isinstance(c, dict) and c.get("name") and c.get("status")]
    if not isinstance(checks, list) or not out or len(out) != len(checks):
        why = (report.get("error") if isinstance(report, dict) else None) or (proc.stderr or "").strip()[-300:]
        out.append(Check(f"{name}: reachable", "fail",
                         f"exit {proc.returncode}: its watchdog returned no usable checks"
                         + (f": {str(why)[:300]}" if why else f" ({str(proc.stdout or '')[:200]})"),
                         f"Run it by hand: docker exec {name} ai-audit watchdog --only "
                         f"{','.join(CONTAINER_CHECKS)} --json --no-alert --no-container"))
    return out


# ── running and alerting ───────────────────────────────────────────────────

RUNNERS: dict[str, Callable[[], list[Check]]] = {
    "model": check_models,
    "lanes": check_lanes,
    "retries": check_retries,
    "poll": check_poll,
    "canary": check_canary,
}


def run_checks(only: list[str] | tuple[str, ...] = CHECKS, *, container: str = "") -> list[Check]:
    out: list[Check] = []
    for key in only:
        try:
            out.extend(RUNNERS[key]())
        except Exception as exc:  # noqa: BLE001 — one broken check is a failure to report, not a stopped watchdog
            logger.exception("watchdog check %s crashed", key)
            out.append(Check(key, "fail", f"the check crashed: {type(exc).__name__}: {str(exc)[:300]}",
                             "Run ai-audit watchdog by hand to see the traceback"))
    if container:
        out.extend(check_container(container))
    return out


def write_report(checks: list[Check], output_dir: str | Path) -> Path:
    path = Path(output_dir) / REPORT_NAME
    atomic_write_text(path, json.dumps({"ran_at": datetime.now(timezone.utc).isoformat(),
                                        "checks": [asdict(c) for c in checks]}, indent=1))
    return path


def _family(name: str) -> str:
    """``lanes:audit`` → ``lanes``; ``audit-api: canary:semgrep`` → ``audit-api: canary``, so an unreachable
    container (``audit-api: reachable``) never reads as its earlier failures recovering."""
    if ": " in name:
        where, rest = name.split(": ", 1)
        return f"{where}: {rest.split(':', 1)[0]}"
    return name.split(":", 1)[0]


def alert(checks: list[Check], output_dir: str | Path, *, notify: Callable[[dict[str, Any]], Any] | None = None,
          now: float | None = None) -> dict[str, list[str]]:
    """Send each failure once per reason and again after a day, and each recovery once. Returns what was sent."""
    now = time.time() if now is None else now
    path = Path(output_dir) / ALERT_STATE_NAME
    try:
        seen = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        seen = {}
    failing = {c.name: c for c in checks if c.status == "fail"}
    new = [c for n, c in failing.items()
           if (seen.get(n) or {}).get("reason") != c.detail or now - float((seen.get(n) or {}).get("at") or 0)
           >= ALERT_EVERY_S]
    # A remembered failure whose family ran this time without it has recovered; a family that didn't run (an
    # --only run) is left as it was.
    ran = {_family(c.name) for c in checks}
    recovered = sorted(n for n in seen if n not in failing and _family(n) in ran)
    if new or recovered:
        lines = [f"FAIL {c.name}: {c.detail}" + (f" → {c.next_step}" if c.next_step else "") for c in new]
        detail = {c.name: c.detail for c in checks}
        lines += [f"cleared {n}" + (f": {detail[n]}" if n in detail else "") for n in recovered]
        summary = f"Watchdog: {len(new)} failing, {len(recovered)} cleared"
        try:
            if notify is None:
                from conductor.webhook import notify_extra_targets

                def notify(status: dict[str, Any]) -> Any:
                    return notify_extra_targets(status=status)
            notify({"type": "watchdog", "source": "ai-code-auditor", "summary": "\n".join([summary, *lines]),
                    "summary_one_liner": summary})
        except Exception:  # noqa: BLE001 — the report is still written; the next run sends it again
            logger.exception("watchdog alert failed")
            return {"sent": [], "recovered": []}
    for c in new:
        seen[c.name] = {"reason": c.detail, "at": now}
    for n in recovered:
        seen.pop(n, None)
    atomic_write_text(path, json.dumps(seen, indent=1))
    return {"sent": [c.name for c in new], "recovered": recovered}


def render(checks: list[Check]) -> str:
    mark = {"ok": "ok  ", "warn": "WARN", "fail": "FAIL"}
    lines = []
    for c in checks:
        lines.append(f"{mark.get(c.status, c.status)} {c.name}: {c.detail}")
        if c.next_step and c.status != "ok":
            lines.append(f"       → {c.next_step}")
    return "\n".join(lines)
