"""Standing agents: recurring jobs an agent session works on a schedule, each stated in the same six parts.

A scheduled prompt written by hand leaves things out, and the gaps are the same each time: what the agent must ask
about first, what shows a run went well, when the job ends. And a job told to stay quiet when all is well looks the
same as one that stopped running (a Claude Code cron job fires only while a session is open). So
``config/standing_agents.yaml`` holds each job and this module:

- **loads** it (:func:`load`), refusing a job with a part missing or empty: responsibility, operations, cadence, key
  result, engagement and term;
- **renders** its prompt (:func:`handoff`): ``GET /audit/standing-agents/{id}/handoff``, ``ai-audit standing-agent
  prompt <id>``, and the copy button on ``/ui/timers``. The schedule holds only the line that fetches it;
- **records** its runs (:func:`record`) in ``<output_dir>/standing_agents/<id>.jsonl``, quiet ones too;
- says where it **stands** (:func:`state`): a run missed, its term over with no verdict, or stopped (failed runs in
  a row, or spend over its cap). The watchdog sends those once each; a stopped or ended job's prompt says not to run.

Nothing here starts an agent, calls a model or enforces ``ask_first``: that line is an instruction, and what a
session can do is set by its permissions. The spend is what the agent recorded, not the ledger's.
"""
from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import yaml

from auditor import profile
from auditor.fsutil import append_line
from auditor.textio import read_text_lenient

CONFIG_PATH: Path | None = None  # tests point it elsewhere
RUNS_DIR = "standing_agents"
GRACE_HOURS = 6.0  # past its cadence before a run counts as missed, unless the job sets grace_hours
OUTCOMES = ("quiet", "messaged", "failed", "done")
NOTE_MAX = 500
# A date is its midnight (UTC), so one that covers the runs that stopped a job leaves it stopped; and the API serves
# the config baked into its image.
RESTART = ("move `started` in config/standing_agents.yaml to a time after its last run, then rebuild the API "
           "(it serves its image's copy)")
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,59}")
_PARTS: dict[str, tuple[str, ...]] = {  # part → its required keys (none: the part is text)
    "responsibility": (), "operations": ("look_at", "ask_first"), "cadence": ("every_hours", "when"),
    "key_result": ("done_when", "checked_by"), "engagement": (),
    "term": ("until", "stop_after_failures", "spend_cap_usd"),
}
_OPTIONAL = {"cadence": ("grace_hours",)}


@dataclass(frozen=True, slots=True)
class Agent:
    id: str
    started: datetime
    responsibility: str
    look_at: str
    ask_first: str
    every_hours: float
    when: str
    grace_hours: float
    done_when: str
    checked_by: str
    engagement: str
    until: date
    stop_after_failures: int
    spend_cap_usd: float

    @property
    def ends(self) -> datetime:
        """The end of its last day, UTC."""
        return datetime.combine(self.until + timedelta(days=1), time(), UTC)

    @property
    def overdue_after(self) -> timedelta:
        """How long without a run before one counts as missed."""
        return timedelta(hours=self.every_hours + self.grace_hours)


@dataclass(frozen=True, slots=True)
class State:
    status: str  # waiting | ok | overdue | expired | stopped | ended
    why: str
    last_run: str = ""
    spent_usd: float = 0.0

    @property
    def runnable(self) -> bool:
        return self.status not in ("stopped", "ended")


def _moment(v: Any) -> datetime:
    """A YAML date or time (or its text) as an aware UTC time; a date is its midnight."""
    if isinstance(v, str):
        v = datetime.fromisoformat(v)
    if isinstance(v, datetime):
        return v.astimezone(UTC) if v.tzinfo else v.replace(tzinfo=UTC)
    if isinstance(v, date):
        return datetime.combine(v, time(), UTC)
    raise ValueError(f"not a date: {v!r}")


def _number(v: Any, what: str, *, above: float | None = None) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v < float("inf") \
            or (above is not None and v <= above):
        raise ValueError(f"{what} must be a number {'of 0 or more' if above is None else f'above {above:g}'}, not {v!r}")
    return float(v)


def _agent(aid: Any, raw: Any) -> Agent:
    if not isinstance(aid, str) or not _ID.fullmatch(aid):
        raise ValueError("a job's id is lowercase letters, digits and dashes")
    if not isinstance(raw, dict):
        raise ValueError("not a mapping")
    if unknown := sorted(str(k) for k in set(raw) - set(_PARTS) - {"started"}):
        raise ValueError(f"unknown key(s): {', '.join(unknown)}")
    flat: dict[str, Any] = {}
    for part, keys in _PARTS.items():
        val = raw.get(part)
        if not keys:
            flat[part] = val
            continue
        if not isinstance(val, dict):
            raise ValueError(f"{part} needs {', '.join(keys)}")
        if unknown := sorted(str(k) for k in set(val) - set(keys) - set(_OPTIONAL.get(part, ()))):
            raise ValueError(f"unknown key(s) in {part}: {', '.join(unknown)}")
        flat |= {k: val.get(k) for k in keys}
    for key in ("responsibility", "look_at", "ask_first", "when", "done_when", "checked_by", "engagement"):
        if not isinstance(flat[key], str) or not flat[key].strip():
            raise ValueError(f"{key} is missing or empty")
        flat[key] = flat[key].strip()
    for key, val in (("started", raw.get("started")), ("until", flat["until"])):
        try:
            flat[key] = _moment(val)
        except ValueError as exc:
            raise ValueError(f"{key} must be a date: {exc}") from exc
    flat["until"] = flat["until"].date()
    flat["every_hours"] = _number(flat["every_hours"], "every_hours", above=0)
    flat["grace_hours"] = _number(raw["cadence"].get("grace_hours", GRACE_HOURS), "grace_hours")
    flat["spend_cap_usd"] = _number(flat["spend_cap_usd"], "spend_cap_usd")
    stop = flat["stop_after_failures"]
    if isinstance(stop, bool) or not isinstance(stop, int) or stop < 1:
        raise ValueError(f"stop_after_failures must be a whole number from 1, not {stop!r}")
    agent = Agent(id=aid, **flat)
    try:
        ends, _ = agent.ends, agent.overdue_after
    except OverflowError as exc:
        raise ValueError(f"term.until or the cadence is too far off: {exc}") from exc
    if ends <= agent.started:
        raise ValueError("term.until is before it started")
    return agent


def config_file() -> Path:
    """This checkout's ``config/standing_agents.yaml`` whatever the working directory, or the profile's own."""
    return CONFIG_PATH or profile.config_path("standing_agents.yaml", profile.REPO_ROOT / "config/standing_agents.yaml")


def load(path: str | Path | None = None) -> dict[str, Agent]:
    """Every job by id. ``ValueError`` names the job and what is wrong. A profile has only its own file's jobs."""
    cfg = Path(path) if path is not None else config_file()
    try:
        raw = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ValueError(f"{cfg.name} can't be read: {exc}") from exc
    if not raw or raw == {"agents": None}:  # the last job taken out, its key left behind
        return {}
    jobs = raw.get("agents") if isinstance(raw, dict) else None
    if not isinstance(jobs, dict):
        raise ValueError(f"{cfg.name} needs a mapping under `agents`")
    out = {}
    for aid, job in jobs.items():
        try:
            out[aid] = _agent(aid, job)
        except ValueError as exc:
            raise ValueError(f"{cfg.name}: {aid}: {exc}") from exc
    return out


def get(aid: str, path: str | Path | None = None) -> Agent:
    agents = load(path)
    if aid not in agents:
        raise KeyError(f"no standing agent {aid!r} (have: {', '.join(agents) or 'none'})")
    return agents[aid]


# ── runs ─────────────────────────────────────────────────────────────────────

def runs(agent: Agent, output_dir: str | Path) -> list[dict[str, Any]]:
    """Its recorded runs since ``started``, oldest first. A damaged line is skipped; a log that is there but can't be
    read is a ``ValueError``, since no runs would put a stopped or ended job back to work."""
    log = Path(output_dir) / RUNS_DIR / f"{agent.id}.jsonl"
    try:
        text = read_text_lenient(log)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ValueError(f"{agent.id}: its run log can't be read: {exc}") from exc
    out = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
            at = _moment(row["at"])
            cost = _number(row.get("cost_usd", 0), "cost_usd")
        except (ValueError, KeyError, TypeError):
            continue
        if row.get("outcome") in OUTCOMES and at >= agent.started:
            out.append({"at": at, "outcome": row["outcome"], "note": str(row.get("note") or ""), "cost_usd": cost})
    return sorted(out, key=lambda r: r["at"])


def state(agent: Agent, output_dir: str | Path, *, now: datetime | None = None) -> State:
    now = now or datetime.now(UTC)
    rows = runs(agent, output_dir)
    last = rows[-1]["at"] if rows else None
    spent = round(sum(r["cost_usd"] for r in rows), 4)

    def at(status: str, why: str) -> State:
        return State(status, why, last.isoformat(timespec="seconds") if last else "", spent)

    if verdict := next((r for r in rows if r["outcome"] == "done"), None):
        return at("ended", f"ended with a verdict: {verdict['note']}")
    tail = rows[-agent.stop_after_failures:]
    if len(tail) == agent.stop_after_failures and all(r["outcome"] == "failed" for r in tail):
        return at("stopped", f"{len(tail)} failed run(s) in a row, the last: {tail[-1]['note']}")
    if spent > agent.spend_cap_usd:
        return at("stopped", f"spent ${spent:.2f}, over its ${agent.spend_cap_usd:.2f} cap")
    if now >= agent.ends:
        return at("expired", f"its term ended on {agent.until} with no verdict recorded")
    if now < agent.started:
        return at("waiting", f"starts {agent.started.date()}")
    if now - (last or agent.started) > agent.overdue_after:
        return at("overdue", f"no run recorded since {last.isoformat(timespec='minutes')}" if last
                  else f"no run recorded since it started on {agent.started.date()}")
    return at("ok", "")


def record(aid: str, output_dir: str | Path, *, outcome: str, note: str = "", cost_usd: float = 0.0,
           now: datetime | None = None, path: str | Path | None = None) -> State:
    """Record one run and return where the job now stands. Every outcome but ``quiet`` says why in its note."""
    agent = get(aid, path)
    note = " ".join(note.split())[:NOTE_MAX]
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {', '.join(OUTCOMES)}")
    if outcome != "quiet" and not note:
        raise ValueError(f"a {outcome} run needs a note saying why")
    cost = _number(cost_usd, "cost_usd")
    now = now or datetime.now(UTC)
    if now < agent.started:
        raise ValueError(f"{aid} hasn't started (from {agent.started.date()})")
    if not (st := state(agent, output_dir, now=now)).runnable:
        raise ValueError(f"{aid} is {st.status}: {st.why}")
    log = Path(output_dir) / RUNS_DIR / f"{aid}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    append_line(log, json.dumps({"at": now.isoformat(), "outcome": outcome, "note": note, "cost_usd": cost}))
    return state(agent, output_dir, now=now)


# ── the hand-off ─────────────────────────────────────────────────────────────

def prompt(agent: Agent, st: State, *, now: datetime | None = None) -> str:
    """The run's instructions, or, for a job that is over, the instruction not to run."""
    now = now or datetime.now(UTC)
    if st.status == "waiting":
        return (f"Standing agent {agent.id}: don't run yet. It {st.why} (UTC). Leave the scheduled job in place, do "
                "nothing else and record nothing.\n")
    if not st.runnable:
        return (f"Standing agent {agent.id}: don't run. It {'has ' if st.status == 'ended' else 'is '}{st.status}: "
                f"{st.why}.\nTell the user in one line and offer to remove this scheduled job. Only a person restarts "
                f"it: {RESTART}.\n")
    final = agent.ends - now <= timedelta(hours=agent.every_hours)
    cap = (f"at most ${agent.spend_cap_usd:.2f} of model spend over the term, ${st.spent_usd:.2f} recorded so far"
           if agent.spend_cap_usd else "no calls to a paid model")
    prof = profile.active()  # its jobs and run logs are its own: without the flag the suite's are looked up
    flag = f" --profile {shlex.quote(str(prof.dir))}" if prof else ""
    rec = f"cd ~/ai-code-auditor && .venv/bin/ai-audit{flag} standing-agent record {agent.id}"
    if st.status == "overdue":
        history = f"Runs were missed ({st.why}): cover the time since, and say so.\n"
    else:
        history = f"Last recorded run: {st.last_run or 'none yet'}.\n"
    return "\n".join([
        f"Standing agent: {agent.id}. One run.", history,
        f"## Responsibility\n{agent.responsibility}\n",
        f"## Operations\n{agent.look_at}\nAsk the user first: {agent.ask_first}\n",
        f"## Cadence\n{agent.when}. This is one run: don't wait or loop for the next.\n",
        f"## Key result\n{agent.done_when}\nChecked by: {agent.checked_by}\n",
        f"## Engagement\n{agent.engagement}\n",
        f"## Term\nUntil {agent.until} (UTC); {agent.stop_after_failures} failed run(s) in a row stop it; {cap}.",
        ("**This is the final run: reach the verdict, tell the user and record it as `done`.**\n" if final else ""),
        "## Record the run\nLast, always, even when nothing happened: an unrecorded run is reported as missed. On the "
        f"audit host:\n\n    {rec} --outcome quiet|messaged|failed|done --note '<one line>'\n\n"
        "Keep the single quotes, with no apostrophe inside: in double ones the shell expands a `$`. "
        "`failed`: the checks couldn't be done (not that they found a problem). `done`: the verdict is in and the job "
        "is over. Add `--cost-usd` if it spent anything. Say so if recording fails.\n",
    ])


def handoff(aid: str, output_dir: str | Path, base_url: str, *, now: datetime | None = None,
            path: str | Path | None = None) -> dict[str, Any]:
    agent = get(aid, path)
    st = state(agent, output_dir, now=now)
    url = f"{base_url.rstrip('/')}/audit/standing-agents/{aid}/handoff?format=text"
    return {"id": aid, "status": st.status, "why": st.why, "url": url, "prompt": prompt(agent, st, now=now),
            "instruction": f"Run `curl -fsS '{url}'` and follow the instructions it prints. If it fails, tell the user."}


def overview(output_dir: str | Path, *, now: datetime | None = None, path: str | Path | None = None) -> list[dict[str, Any]]:
    """Each job and where it stands, for the page and ``ai-audit standing-agent list``."""
    out = []
    for a in load(path).values():
        st = state(a, output_dir, now=now)
        out.append({"id": a.id, "responsibility": a.responsibility, "when": a.when, "until": a.until.isoformat(),
                    "status": st.status, "why": st.why, "last_run": st.last_run, "spent_usd": st.spent_usd,
                    "spend_cap_usd": a.spend_cap_usd,
                    "runs": [{**r, "at": r["at"].isoformat(timespec="seconds")} for r in runs(a, output_dir)[-30:]]})
    return out
