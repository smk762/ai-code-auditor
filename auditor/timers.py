"""The timers page (``/ui/timers``): every host timer and job, its state, its recent runs and one line of results.

The audit API runs in a container and can't ask the host's user systemd anything, so the host writes a snapshot
(``ai-audit timers``, also run by the hourly watchdog) to ``<output_dir>/timers.json`` and the API serves it
(``GET /audit/timers.json``), as with the watchdog's report.

Per unit:

- **state** from ``systemctl --user show``: the service's last result and exit status, the timer's schedule, last
  trigger, next run and whether it is enabled. A service with no timer of its own (the pack loop) names the unit that
  starts it and when (``OnSuccess=``, ``OnFailure=``, or once that unit's packs are ready: ``auditor/night_start.py``).
- **runs** from the journal, the last ``RUN_DAYS`` days: each run's start, end, result (success, failed, skipped by
  an ``ExecCondition``, or still running) and the CPU it used.
- **stats**: one line from the job's own report (the pack loop's spend, the watchdog's failures, the replay's size...)
  and a link to the page that shows more. A report that is missing or unreadable leaves the line empty.
- **paused**: why a job is paused on purpose in config (``PAUSES``: the wiki refresh's ``wiki.refresh_paused``), or
  an opt-in job (``OPT_IN``: the daytime pack loop) whose timer this host hasn't enabled, or empty. A paused job reads as ``paused``, not as a timer that is off by mistake, and the spend forecast expects
  no spend from it.

Units are the ``contrib/systemd/user`` services this checkout ships, plus every instantiated audit-profile timer.
Nothing here calls a paid model or changes a unit.
"""
from __future__ import annotations

import glob
import json
import logging
import re
import subprocess
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from argus_cortex.fs import PathRefused, safe_join

from auditor.fsutil import atomic_write_text
from auditor.textio import LENIENT_TEXT, read_text_lenient

logger = logging.getLogger(__name__)

REPORT_NAME = "timers.json"
RUN_DAYS = 14
MAX_RUNS = 30
UNIT_DIR = Path(__file__).resolve().parents[1] / "contrib" / "systemd" / "user"
SERVICE_PROPS = ("Description", "ActiveState", "SubState", "Result", "ExecMainStatus", "ExecMainStartTimestamp",
                 "ExecMainExitTimestamp", "UnitFileState")
TIMER_PROPS = ("TimersCalendar", "TimersMonotonic", "UnitFileState", "ActiveState")
# journal MESSAGE_IDs (systemd's catalog)
MSG_STARTING = "7d4958e842da4a758f6c1cdc7b36dcc5"
MSG_JOB_DONE = "39f53479d3a045ac8e11786248231fbf"
MSG_UNIT_FAILED = "d9b373ed55a64feb8242e02dbe79a49c"
MSG_SKIPPED = "0e4284a0caca4bfc81c0bb6786972673"
MSG_RESOURCES = "ae8f7b866b0347b9af31fe1c80b127c0"
# what runs() reads; journalctl keeps only these, so a job that logs megabytes a day costs no more than a quiet one
RUN_MESSAGES = (MSG_STARTING, MSG_JOB_DONE, MSG_UNIT_FAILED, MSG_SKIPPED, MSG_RESOURCES)
_CPU = re.compile(r"Consumed (.+?) CPU time")

Runner = Callable[[list[str]], str]


def _run(cmd: list[str]) -> str:
    """*cmd*'s output. A call that failed raises: read as empty, it would say every timer is off and no job ever ran."""
    done = subprocess.run(cmd, capture_output=True, timeout=60, check=False, **LENIENT_TEXT)
    if done.returncode:
        raise subprocess.SubprocessError(  # the type the watchdog reports and goes on from
            f"{' '.join(cmd[:4])} exited {done.returncode}: {done.stderr.strip()[-300:] or 'no output'}")
    return done.stdout


def unit_names(unit_dir: Path = UNIT_DIR, runner: Runner = _run) -> list[str]:
    """The services to show: those this checkout ships (templates aside), then each instantiated profile timer's."""
    names = sorted(p.stem for p in unit_dir.glob("ai-audit-*.service") if "@" not in p.stem)
    out = runner(["systemctl", "--user", "list-units", "--all", "--plain", "--no-legend", "ai-audit-profile@*.timer"])
    for line in out.splitlines():
        if line.split() and line.split()[0].endswith(".timer"):
            names.append(line.split()[0].removesuffix(".timer"))
    return names


def _show(unit: str, props: tuple[str, ...], runner: Runner) -> dict[str, str]:
    out = runner(["systemctl", "--user", "show", unit, "--timestamp=unix", *(f"-p{p}" for p in props)])
    res = {}
    for line in out.splitlines():
        k, _, v = line.partition("=")
        if k in props:
            res[k] = v
    return res


def _ts(v: str) -> str:
    """``@1796495166`` (``--timestamp=unix``) as an ISO time; empty, ``n/a`` or 0 as ``""``."""
    m = re.match(r"@(\d+)", v or "")
    return datetime.fromtimestamp(int(m.group(1)), UTC).isoformat(timespec="seconds") if m and int(m.group(1)) else ""


def _schedule(calendar: str, monotonic: str) -> str:
    """``{ OnCalendar=*-*-* 01:30:00 ; next_elapse=... }`` → ``*-*-* 01:30:00``; several are joined."""
    found = re.findall(r"OnCalendar=([^;]+?)\s*;", calendar or "") or re.findall(r"(On\w+Sec=[^;]+?)\s*;", monotonic or "")
    return ", ".join(s.strip() for s in found)


def timer_times(runner: Runner = _run) -> dict[str, tuple[str, str]]:
    """Each ai-audit timer's (last trigger, next run) as ISO times, from one ``list-timers`` call."""
    try:
        rows = json.loads(runner(["systemctl", "--user", "list-timers", "--all", "--output=json", "ai-audit-*"]) or "[]")
    except ValueError:
        return {}

    def iso(us: Any) -> str:
        return datetime.fromtimestamp(us / 1e6, UTC).isoformat(timespec="seconds") if isinstance(us, int) and us else ""

    return {str(r.get("unit", "")).removesuffix(".timer"): (iso(r.get("last")), iso(r.get("next")))
            for r in rows if isinstance(r, dict)}


def runs(unit: str, runner: Runner = _run, *, days: int = RUN_DAYS) -> list[dict[str, Any]]:
    """The unit's runs in the last *days* days from the journal, newest first."""
    out = runner(["journalctl", "--user", "-u", f"{unit}.service", "--since", f"-{days}d", "-o", "json",
                  "--output-fields=MESSAGE,MESSAGE_ID,JOB_RESULT,UNIT_RESULT",
                  *(f"MESSAGE_ID={m}" for m in RUN_MESSAGES)])
    done: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for line in out.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        mid = d.get("MESSAGE_ID") or ""
        at = datetime.fromtimestamp(int(d.get("__REALTIME_TIMESTAMP") or 0) / 1e6, UTC).isoformat(timespec="seconds")
        if mid == MSG_STARTING:
            if cur:  # a start with no end before it: the journal lost the end, or systemd restarted
                if cur["result"] == "running":
                    cur["result"] = "unknown"  # it ended, but how isn't known
                done.append(cur)
            cur = {"started_at": at, "ended_at": "", "result": "running", "cpu": ""}
        elif cur is None:
            if mid == MSG_RESOURCES and done and not done[-1]["cpu"]:  # systemd logs it just after "Finished"
                m = _CPU.search(str(d.get("MESSAGE") or ""))
                done[-1]["cpu"] = m.group(1) if m else ""
            continue
        elif mid == MSG_SKIPPED:
            cur["result"] = "skipped"
        elif mid == MSG_UNIT_FAILED:
            cur["result"] = "failed"
            cur["detail"] = str(d.get("UNIT_RESULT") or "")
        elif mid == MSG_RESOURCES:
            m = _CPU.search(str(d.get("MESSAGE") or ""))
            cur["cpu"] = m.group(1) if m else ""
        elif mid == MSG_JOB_DONE:
            cur["ended_at"] = at
            if cur["result"] == "running":
                cur["result"] = "success" if d.get("JOB_RESULT") == "done" else "failed"
            done.append(cur)
            cur = None
    if cur:
        done.append(cur)
    for r in done:
        if r["ended_at"]:
            r["duration_s"] = round((datetime.fromisoformat(r["ended_at"]) -
                                     datetime.fromisoformat(r["started_at"])).total_seconds())
    return done[::-1][:MAX_RUNS]


# how one unit starts another, in the order shown; Environment=AI_AUDIT_PACKS_READY_UNIT=<unit> is night_start's
_STARTS = {"Environment": "when its packs are ready", "OnSuccess": "when it succeeds", "OnFailure": "when it fails"}


def _started_by(unit: str, unit_dir: Path) -> tuple[str, str]:
    """The unit that starts *unit* (``OnSuccess=``, ``OnFailure=``, or its pipeline once its packs are ready:
    ``auditor/night_start.py``), and when, in words: ``("", "")`` for none."""
    from auditor.night_start import UNIT_VAR

    for p in sorted(unit_dir.glob("ai-audit-*.service")):
        when: list[str] = []
        for line in read_text_lenient(p, default="").splitlines():
            key, _, value = line.partition("=")
            if key == "Environment":  # systemd allows quotes and several assignments on one line
                value = " ".join(w.strip("\"'").removeprefix(f"{UNIT_VAR}=") for w in value.split()
                                 if w.strip("\"'").startswith(f"{UNIT_VAR}="))
            if key in _STARTS and f"{unit}.service" in value.split() and _STARTS[key] not in when:
                when.append(_STARTS[key])
        if when:
            return p.stem, ", ".join(w for w in _STARTS.values() if w in when)
    return "", ""


# ── one line of results per job, from its own report ─────────────────────────

def _json(path: Path) -> Any:
    return json.loads(read_text_lenient(path))


def _stat_pack_loop(out: Path) -> dict[str, str]:
    from auditor.pack_loop import status

    s = status(out, days=7)
    d = s["days"]
    if not d:
        return {}
    w = d[0]
    week = sum(x["spent"] for x in d)
    return {"summary": f"{w['date']}: {w['sessions']} sessions, {w['resolved']} resolved, {w['prs']} PRs, "
                       f"${w['spent']:.2f} · 7 days ${week:.2f}", "link": "/ui/work"}


def _stat_watchdog(out: Path) -> dict[str, str]:
    from auditor.watchdog_report import read_report

    w = read_report(out)  # the public form: the snapshot is served without login
    c = Counter(ch.get("status") for ch in w.get("checks") or [])
    bad = [ch["name"] for ch in w.get("checks") or [] if ch.get("status") == "fail"]
    return {"summary": f"{c['ok']} ok, {c['warn']} warn, {c['fail']} fail" + (f": {', '.join(bad[:3])}" if bad else ""),
            "link": "/audit/watchdog.json", "at": w.get("ran_at") or ""}


def _stat_stranded(out: Path) -> dict[str, str]:
    s = _json(out / "stranded.json")
    c = Counter(i.get("kind") for i in s.get("items") or [])
    return {"summary": (", ".join(f"{n} {k.replace('_', ' ')}" for k, n in c.most_common()) or "nothing stranded")
            + (f" · {len(s['pruned'])} pruned" if s.get("pruned") else ""), "at": s.get("generated_at") or ""}


def _stat_replay(out: Path) -> dict[str, str]:
    h = _json(out / "history_replay.json")
    return {"summary": f"{h.get('runs', 0)} runs, {h.get('findings', 0)} findings replayed in {h.get('seconds', 0)}s",
            "at": h.get("generated_at") or "", "link": "/ui/trust"}


def _stat_merge_poll(out: Path) -> dict[str, str]:
    s = _json(out / "merge_poll_state.json")
    return {"summary": f"{len(s.get('repos') or {})} repos polled, {len(s.get('pending') or {})} merges pending",
            "at": s.get("updated_at") or ""}


def _stat_batch_review(out: Path) -> dict[str, str]:
    paths = sorted(glob.glob(str(out / "run_repo-audit-*.json")))
    if not paths:
        return {}
    r = _json(Path(paths[-1]))
    return {"summary": f"{r.get('status')}: {len(r.get('scanned_repos') or [])} repos, {r.get('scanned_files', 0)} files, "
                       f"{r.get('findings', 0)} findings", "at": r.get("finished_at") or "",
            "link": f"/ui/runs/{r.get('run_id')}" if r.get("run_id") else "/ui/runs"}


def _stat_rest(out: Path) -> dict[str, str]:
    dirs = sorted(d for d in (out / "conductor").glob("rest-*") if d.is_dir())
    if not dirs:
        return {}
    return {"summary": f"{dirs[-1].name}: {len(list(dirs[-1].glob('*.json')))} mission results", "link": "/ui/night"}


def _stat_wiki(out: Path) -> dict[str, str]:
    w = _json(out / "wiki_public_report.json")
    return {"summary": f"{len(w.get('exported') or {})} pages exported, {len(w.get('refused') or [])} refused",
            "link": "/ui/wiki"}


def _stat_hunt(out: Path) -> dict[str, str]:
    lines = read_text_lenient(out / "conductor" / "weekly_hunt.jsonl").splitlines()
    last = json.loads(lines[-1]) if lines else {}
    if not last:
        return {}
    bits = [f"{k.replace('_', ' ')} {last[k]}" for k in ("repos", "new", "known", "cost_usd") if k in last]
    return {"summary": ", ".join(bits) or "ran", "at": str(last.get("at") or last.get("started_at") or "")}


def _stat_tag_nightly(out: Path) -> dict[str, str]:
    t = _json(out / "tag_nightly.json")
    calls = t.get("calls") or []
    tagged = [f"{c.get('repo')} {c.get('tag')}" for c in calls if c.get("outcome") == "tagged"]
    refused = sum(c.get("outcome") == "refused" for c in calls)
    return {"summary": t.get("note") or (f"{t.get('date')}: {len(calls)} asked, "
                                         + (f"tagged {', '.join(tagged[:3])}" if tagged else "none tagged")
                                         + f", {refused} refused"), "at": t.get("at") or "", "link": "/ui/trust/policy/tag-grants"}


STATS: dict[str, Callable[[Path], dict[str, str]]] = {
    "ai-audit-pack-loop": _stat_pack_loop,
    "ai-audit-pack-loop-day": _stat_pack_loop,
    "ai-audit-watchdog": _stat_watchdog,
    "ai-audit-stranded": _stat_stranded,
    "ai-audit-replay": _stat_replay,
    "ai-audit-merge-poll": _stat_merge_poll,
    "ai-audit-batch-review": _stat_batch_review,
    "ai-audit-rest": _stat_rest,
    "ai-audit-wiki-refresh": _stat_wiki,
    "ai-audit-hunt-weekly": _stat_hunt,
    "ai-audit-tag-nightly": _stat_tag_nightly,
}


# A path on this site. Browsers read "/\" as "//" and drop tabs, line breaks and control chars, so none may be in it.
_OWN_PAGE = re.compile(r"/(?!/)[^\\\x00-\x20\x7f]*\Z")


def _stats(unit: str, out: Path) -> dict[str, str]:
    fn = STATS.get(unit)
    if not fn:
        return {}
    try:
        stats = fn(out)
        link = stats.get("link")
        if link is not None and (not isinstance(link, str) or not _OWN_PAGE.match(link)):
            stats.pop("link")
        return stats
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.info("timers: no stats for %s: %s", unit, exc)
        return {}


def _wiki_paused() -> str | None:
    from wiki.refresh import paused

    return paused()


# Jobs that can be paused on purpose in config: unit → why it is paused now, or None. A paused job's timer being
# off, or it not having run, is the point, not a fault: its health is "paused", not "warn".
PAUSES: dict[str, Callable[[], str | None]] = {
    "ai-audit-wiki-refresh": _wiki_paused,
}


# Jobs a host opts in to (install_overnight_timers.sh flag → why the default install leaves them out). Until the host
# enables its timer, the job reads as paused: off is the default, not a fault.
OPT_IN: dict[str, str] = {
    "ai-audit-pack-loop-day": "opt-in, not enabled here: it spends its own budget every day "
                              "(scripts/install_overnight_timers.sh --day-pack-loop)",
}


# The cleanup crew, opt-in too, but installed as a set: only a host that never installed a timer opted out of it. One
# that is installed and off is a fault to report.
CREW = ("ai-audit-conflict-resolution-bot", "ai-audit-red-ci-bot", "ai-audit-review-bot", "ai-audit-merge-bot",
        "ai-audit-landing-queue")
CREW_OPT_IN = ("opt-in, not installed here: the crew spends its own budget every day "
               "(scripts/install_overnight_timers.sh --cleanup-crew)")


def opted_out(unit: str, timer: dict[str, str] | None) -> str | None:
    """Why an opt-in job's timer is off on purpose, or None: its timer is enabled, or the job isn't opt-in."""
    if unit in OPT_IN and timer is not None and timer.get("UnitFileState") != "enabled":
        return OPT_IN[unit]
    if unit in CREW and timer is not None and not timer.get("UnitFileState"):  # systemd knows no such unit
        return CREW_OPT_IN
    return None


def paused(unit: str) -> str | None:
    fn = PAUSES.get(unit)
    if not fn:
        return None
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 — an unreadable setting reads as not paused, so the warning shows
        logger.info("timers: can't tell whether %s is paused: %s", unit, exc)
        return None


def last_finished(recent: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The newest run that did its work or failed at it: not one still running, nor a start an ``ExecCondition``
    skipped, which says nothing of the run before it."""
    return next((r for r in recent if r["result"] not in ("running", "skipped")), None)


def health(svc: dict[str, str], timer: dict[str, str] | None, recent: list[dict[str, Any]],
           paused_why: str | None = None) -> str:
    """ok, running, fail (the last run failed), paused (on purpose, in config) or warn (the timer is off, or never
    ran in the window)."""
    if svc.get("ActiveState") in ("activating", "active", "deactivating", "reloading"):
        return "running"
    last = last_finished(recent)
    # exec-condition: a start skipped on purpose (the pack loop's second one of a night), which isn't a failed run
    if (last and last["result"] == "failed") or svc.get("ActiveState") == "failed" \
            or svc.get("Result", "success") not in ("success", "exec-condition", ""):
        return "fail"
    if paused_why:
        return "paused"
    if timer is not None and (timer.get("UnitFileState") != "enabled" or all(r["result"] == "running" for r in recent)):
        return "warn"  # off, or on but it never fired in the window (a stale OnCalendar, a stopped timer)
    return "ok"


def median_s(runs: list[dict[str, Any]]) -> int | None:
    """Median of the successful runs' ``duration_s``: the same samples that populate ``runs[]``.

    None when none of those runs finished successfully. A median of a sample cannot fall outside that
    sample's ``[min, max]``; a value that does was mixed in from other data and is not reported."""
    samples = sorted(r["duration_s"] for r in runs
                     if r.get("duration_s") is not None and r.get("result") == "success")
    if not samples:
        return None
    median = samples[len(samples) // 2]
    if not samples[0] <= median <= samples[-1]:
        logger.warning("timers: median_s %s outside its samples [%s, %s]; omitting", median, samples[0], samples[-1])
        return None
    return median


def collect(output_dir: str | Path, *, runner: Runner = _run, unit_dir: Path = UNIT_DIR) -> dict[str, Any]:
    out = Path(output_dir)
    units = []
    times = timer_times(runner)
    for name in unit_names(unit_dir, runner):
        try:  # before any systemctl call, so an escaped name is never shown or read
            timer_file = safe_join(unit_dir, f"{name}.timer", label="timer unit")
        except PathRefused:
            logger.warning("timers: skipping unit with unsafe name %r", name)
            continue
        svc = _show(f"{name}.service", SERVICE_PROPS, runner)
        has_timer = timer_file.is_file() or name.startswith("ai-audit-profile@")
        timer = _show(f"{name}.timer", TIMER_PROPS, runner) if has_timer else None
        if timer and timer.get("UnitFileState") == "enabled" and not times.get(name, ("", ""))[1] \
                and svc.get("ActiveState") == "inactive":
            # a running job's timer has no next run, and this one ended since the list was read: read it again
            times = timer_times(runner)
        recent = runs(name, runner)
        started_by, started_when = ("", "") if timer else _started_by(name, unit_dir)
        why_paused = paused(name) or opted_out(name, timer)
        units.append({
            "unit": name,
            "description": (svc.get("Description") or "").removeprefix("AI Code Auditor — "),
            "health": health(svc, timer, recent, why_paused),
            "paused": why_paused or "",
            "state": svc.get("ActiveState") or "", "result": svc.get("Result") or "",
            "exit_status": svc.get("ExecMainStatus") or "",
            "last_start": _ts(svc.get("ExecMainStartTimestamp", "")), "last_exit": _ts(svc.get("ExecMainExitTimestamp", "")),
            "schedule": _schedule(timer.get("TimersCalendar", ""), timer.get("TimersMonotonic", "")) if timer else "",
            "started_by": started_by,
            "started_when": started_when,
            "enabled": timer.get("UnitFileState") == "enabled" if timer else bool(started_by),
            "last_trigger": times.get(name, ("", ""))[0] if timer else "",
            "next_run": times.get(name, ("", ""))[1] if timer else "",
            "runs": recent,
            "counts": dict(Counter(r["result"] for r in recent)),
            "median_s": median_s(recent),
            "stats": _stats(name, out),
        })
    order = {"fail": 0, "running": 1, "warn": 2, "paused": 3, "ok": 4}
    units.sort(key=lambda u: (order.get(u["health"], 5), u["next_run"] or "9999", u["unit"]))
    return {"generated_at": datetime.now(UTC).isoformat(timespec="seconds"), "run_days": RUN_DAYS, "units": units}


def write(output_dir: str | Path, **kw: Any) -> dict[str, Any]:
    snap = collect(output_dir, **kw)
    atomic_write_text(Path(output_dir) / REPORT_NAME, json.dumps(snap, indent=1))
    return snap


def render(snap: dict[str, Any]) -> str:
    lines = []
    for u in snap["units"]:
        when = u["schedule"] or (f"by {u['started_by'].removeprefix('ai-audit-')}" if u["started_by"] else "—")
        c = u["counts"]
        lines.append(f"{u['health']:8} {u['unit']:32} {when[:22]:22} next {u['next_run'][:16] or '—':16} "
                     f"{c.get('success', 0)} ok/{c.get('failed', 0)} failed/{c.get('skipped', 0)} skipped  "
                     f"{(u['stats'] or {}).get('summary', '')[:80]}")
    return "\n".join(lines)
