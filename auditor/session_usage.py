"""What interactive Claude Code sessions used, kept before their transcripts are deleted (#1611).

The spend ledger holds what the auditor's own lanes spent. A session a person runs is in no ledger: its only record is
the transcript under ``~/.claude/projects``, which Claude Code deletes after 30 days by default. ``ai-audit
session-usage collect`` (a daily host timer) reads every transcript still there and keeps counts and identifiers, never
a prompt, a reply, tool output or file content.

**Its own file** (``index/interactive_usage.db``, ``AI_AUDIT_SESSION_USAGE_DB``), never the ledger's: ``est_usd`` is an
estimate at API list prices, not a bill, so no cap and no ``usd`` total may ever read it.

- ``usage``: one row per session, model, UTC day and side (``main`` or ``subagent``): messages, tokens, the estimate and
  the rates it used ($ per 1M). A row keeps the rates it was first given, so a later price change restates nothing. A
  model with no price has no estimate (never the dearest rate), and gets one on the first run after it is priced.
- ``session``: the repo it was started in ('' when unknown; its PRs may be in others), its first and last message, and
  Claude Code's own total (``cost-state``) beside ours for the same messages.
- ``session_pr``: ``created`` = 1 when the PR's URL came out of the session's own ``gh pr create`` (the first session's, if a
  fork copied it); 0 when Claude Code only linked it (``pr-link``): the session saw that PR, and may not have made it.
- ``shared_message``: a message found in two places (a forked session copies its parent's, a subagent its caller's)
  and the one place and day it is counted in, so it stays counted once after either transcript is deleted.
- ``collection``: the last try, the last good one, and what it couldn't read. The watchdog reads it (``interactive``).

How a message is counted: it is on about two transcript lines, each repeating its usage, so lines are keyed by message
id and the largest of each count is taken; its day is that of its first line. ``<synthetic>`` messages are no model
call. A row never shrinks: when part of a session's transcript is gone, what was counted from it stays.

**Left out**: every session the auditor charged or ran itself. The spend ledger's keys and the pack loop's run logs name
them; a session neither names (one that crashed, is still running, or ran before the logs held ids) is known by its first
prompt, which opens as every prompt of the loop does (:data:`UNATTENDED`). So one a person starts by hand in a loop's
worktree is counted. Where that prompt can't be read (the main transcript is gone), the loop's worktree name
(``<repo>-pl-<pack>``) tells, and only for a session not stored yet: what was kept is never removed on a name alone. One
recorded first and named by the loop later is removed. Claude Code's own ``entrypoint`` tells nothing: a loop started from
an editor's terminal carries the editor's.

**A PR it created**: ``gh pr create`` prints its URL on a line of its own, so where one stands so, a URL inside another
line is another command's. A command that only holds the words, and prints a PR's URL, is still credited with it: whoever
has the forge's own creation time can compare it with the session's (``first_at`` to ``last_at``).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import subprocess
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor.spend_ledger import DEFAULT_PATH as LEDGER_PATH
from auditor.spend_ledger import cost_usd, is_priced

logger = logging.getLogger(__name__)

DEFAULT_PATH = "index/interactive_usage.db"
SYNTHETIC = "<synthetic>"
MAIN, SUBAGENT = "main", "subagent"
STALE_DAYS = 3.0       # no good collection for this long is a failure: weeks before a 30-day-old transcript goes
GAP_SHARE = 0.10       # our estimate this far from Claude Code's own total is a gap
GAP_USD = 1.0          # and at least this much
GAP_RECENT_DAYS = 7    # a gap is reported while its session is this recent
COUNTS = ("messages", "input", "output", "cache_write", "cache_write_1h", "cache_read")
TOKENS = {"input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"}  # on every answer
RATES = ("rate_input", "rate_output", "rate_cache_write", "rate_cache_write_1h", "rate_cache_read")

UNATTENDED = "You are running unattended in the "  # how each of pack_loop's prompts opens
_LOOP_DIR = re.compile(r".-pl-.")  # pack_loop's worktrees: <repo>-pl-<pack>
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_CREATE = re.compile(r"\bgh\s+pr\s+create\b")
_NAME = re.compile(r"[\w.:/@\[\]-]{1,200}")  # a model or message id: never text
_REPO = re.compile(r"[\w.-]{1,100}/[\w.-]{1,100}")
_PR_URL = re.compile(r"https://github\.com/([\w.-]{1,100}/[\w.-]{1,100})/pull/(\d{1,9})(?![\w#/'])")  # not a comment's, or one in quoted code
# gh's answer when the branch has a pull request, with its URL; the API's own error names none
_EXISTS = re.compile(r"pull request\b[^\n]*\balready exists(?::\s*(https://\S+))?", re.IGNORECASE)
_SLUG = re.compile(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$")

_DDL = (
    """CREATE TABLE IF NOT EXISTS usage (
           session TEXT NOT NULL, model TEXT NOT NULL, day TEXT NOT NULL, side TEXT NOT NULL,
           messages INTEGER NOT NULL, input INTEGER NOT NULL, output INTEGER NOT NULL, cache_write INTEGER NOT NULL,
           cache_write_1h INTEGER NOT NULL, cache_read INTEGER NOT NULL,
           rate_input REAL, rate_output REAL, rate_cache_write REAL, rate_cache_write_1h REAL, rate_cache_read REAL,
           est_usd REAL, PRIMARY KEY (session, model, day, side))""",
    """CREATE TABLE IF NOT EXISTS session (
           session TEXT PRIMARY KEY, repo TEXT NOT NULL, first_at TEXT NOT NULL, last_at TEXT NOT NULL,
           claude_usd REAL, claude_est_usd REAL)""",
    """CREATE TABLE IF NOT EXISTS session_pr (
           session TEXT NOT NULL, repo TEXT NOT NULL, number INTEGER NOT NULL, created INTEGER NOT NULL,
           PRIMARY KEY (session, repo, number))""",
    """CREATE TABLE IF NOT EXISTS shared_message (
           message TEXT PRIMARY KEY, session TEXT NOT NULL, side TEXT NOT NULL, day TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS collection (
           id INTEGER PRIMARY KEY CHECK (id = 1), tried_at TEXT NOT NULL, ok_at TEXT, problems TEXT NOT NULL)""",
)

Place = tuple[str, str]  # (session, side)
Key = tuple[str, str, str, str]  # (session, model, day, side)


class CollectError(RuntimeError):
    """Nothing was collected: what is there can't be told apart or read at all."""


def store_path(path: str | Path | None = None) -> Path:
    return Path(path or os.getenv("AI_AUDIT_SESSION_USAGE_DB") or DEFAULT_PATH)


def transcripts_root() -> Path:
    return Path.home() / ".claude" / "projects"


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)


# ── the auditor's own sessions ──────────────────────────────────────────────

def _sessions_cut_short(line: bytes) -> set[str]:
    """Session ids a crash left in a line that is not JSON: the id itself, or the one file the worktree names."""
    text = line.decode("utf-8", "replace")
    named = re.search(r'"session_id"\s*:\s*"(' + _UUID.pattern + r')"', text)
    if named:
        return {named.group(1)}
    wt = re.search(r'"worktree"\s*:\s*"([^"\\]+)"', text)
    if wt:
        path = wt.group(1)
        if _UUID.fullmatch(Path(path).name):
            return {Path(path).name}
        # Claude's project folder spells "/" as "-"; the transcript file's name is the session. "." and ".." name the
        # transcripts root and its parent, not a project folder: a transcript there is no session of this one.
        folder_name = path.replace("/", "-")
        if folder_name not in (".", ".."):
            try:
                stems = [p.stem for p in (transcripts_root() / folder_name).iterdir()
                         if not p.is_symlink() and p.is_file() and p.suffix == ".jsonl" and _UUID.fullmatch(p.stem)]
            except OSError:
                stems = []
            if len(stems) == 1:
                return set(stems)
    files = set(re.findall(r"(" + _UUID.pattern + r")\.jsonl", text))
    return files if len(files) == 1 else set()


def own_sessions(output_dir: str | Path, ledger: str | Path | None = None) -> set[str]:
    """The ids of the sessions the auditor ran: those in the spend ledger's keys (``<lane>:<session>:<model>``) and in
    the pack loop's run logs, which also hold its plan-billed ones. A line a crash cut short still counts, by the id it
    already wrote or by the worktree's transcript file. Raises when either is there and can't be read."""
    ids: set[str] = set()
    db = Path(ledger or os.getenv("AI_AUDIT_SPEND_DB") or LEDGER_PATH)
    try:
        if db.is_file():
            with closing(_ro(db)) as conn:
                for (key,) in conn.execute("SELECT request_key FROM spend WHERE request_key IS NOT NULL"):
                    ids.update(p for p in str(key).split(":") if _UUID.fullmatch(p))
        try:  # not glob, which reads a folder it may not open as an empty one
            with os.scandir(Path(output_dir) / "pack_loop") as entries:
                logs = sorted(e.path for e in entries if e.name.endswith(".jsonl"))
        except FileNotFoundError:  # the loop never ran here
            logs = []
        for log in logs:
            with open(log, "rb") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:  # cut short: the worktree's name still tells its session
                        if not line.strip():
                            continue
                        found = _sessions_cut_short(line)
                        if not found:
                            raise CollectError(f"can't read which sessions the pack loop ran: {Path(log).name} cut short")
                        ids.update(found)
                        continue
                    if isinstance(row, dict) and row.get("session_id"):
                        ids.add(str(row["session_id"]))
    except (OSError, sqlite3.Error) as exc:
        raise CollectError(f"can't read which sessions the pack loop ran: {type(exc).__name__}: {exc}") from exc
    return ids


# ── reading the transcripts ─────────────────────────────────────────────────

@dataclass(slots=True)
class _Message:
    model: str
    at: datetime
    place: Place
    counts: list[int]  # input, output, cache_write, cache_write_1h, cache_read
    origin: str  # the session this line was copied from, when a fork's; '' for its own


@dataclass(slots=True)
class _Session:
    loop_dir: bool = False
    unattended: bool | None = None  # whether its first prompt is the pack loop's; None: not read
    cwd: str = ""
    # (repo, number) → when it was created and whether a fork copied that; None: linked
    prs: dict[tuple[str, int], tuple[datetime, bool] | None] = field(default_factory=dict)
    claude: tuple[float, datetime] | None = None  # Claude Code's own total, and up to when


@dataclass(slots=True)
class Scan:
    messages: dict[str, _Message] = field(default_factory=dict)
    shared: set[str] = field(default_factory=set)
    sessions: dict[str, _Session] = field(default_factory=dict)
    files: int = 0
    unreadable: list[str] = field(default_factory=list)
    malformed: Counter[str] = field(default_factory=Counter)  # transcript → lines
    last_line: datetime | None = None  # the newest line of any kind, and the newest answer among them
    last_answer: datetime | None = None
    days: set[date] = field(default_factory=set)  # those with a line of any kind


def _when(value: Any) -> datetime:
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError("a time with no zone")
    return at.astimezone(UTC)


def _name(value: Any, shape: re.Pattern[str] = _NAME) -> str:
    """*value*, which the store keeps as it is, so anything but an identifier is refused."""
    if not isinstance(value, str) or not shape.fullmatch(value):
        raise ValueError("not an identifier")
    return value


def _counts(usage: dict[str, Any]) -> list[int]:
    if missing := TOKENS - usage.keys():  # renamed: zeros would be stored, and pass for a full collection
        raise ValueError(f"no {', '.join(sorted(missing))}")
    split = usage.get("cache_creation")
    if not isinstance(split, dict):
        split = {}
    written = int(usage.get("cache_creation_input_tokens") or 0)
    out = [int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0), written,
           min(int(split.get("ephemeral_1h_input_tokens") or 0), written), int(usage.get("cache_read_input_tokens") or 0)]
    if not all(0 <= n < 10**12 for n in out):  # SQLite would refuse a huge one, and the whole collection with it
        raise ValueError("not a token count")
    return out


def _text(content: Any) -> list[str]:
    """The text of a message's or a tool result's ``content``, which is one string or a list of blocks."""
    return [content] if isinstance(content, str) else [str(b["text"]) for b in content or []
                                                       if isinstance(b, dict) and b.get("text")]


def _created(content: Any) -> set[tuple[str, int]]:
    """The PRs a ``gh pr create`` printed. One that already existed was made by an earlier call, or by someone else."""
    made: set[tuple[str, int]] = set()
    for t in _text(content):
        old = _EXISTS.findall(t)
        if "" not in old:  # one with no URL: any in the text may be that pull request's
            alone = "\n".join(u for u in map(str.strip, t.splitlines()) if _PR_URL.fullmatch(u))
            made |= {(repo, int(n)) for repo, n in _PR_URL.findall(alone or t)} - {
                (repo, int(n)) for repo, n in _PR_URL.findall("\n".join(old))}
    return made


class _Reader:
    """One transcript, line by line, into a :class:`Scan`."""

    def __init__(self, scan: Scan, place: Place, info: _Session, now: datetime):
        self.scan, self.place, self.info, self.now = scan, place, info, now
        self.creates: set[str] = set()  # this transcript's gh pr create calls
        self.last: datetime | None = None

    def row(self, d: dict[str, Any]) -> None:
        # a fork's copies keep the original's times
        kind, origin = d.get("type"), str((d.get("forkedFrom") or {}).get("sessionId") or "")
        if d.get("timestamp"):
            at = _when(d["timestamp"])
            self.last = max(self.last or at, at)
            if at <= self.now:
                self.scan.last_line = max(self.scan.last_line or at, at)
                self.scan.days.add(at.date())
        if self.place[1] == MAIN and not self.info.cwd:
            self.info.cwd = str(d.get("cwd") or "")
        if kind == "pr-link":
            number = int(d["prNumber"])
            if not 0 < number < 10**9:
                raise ValueError("not a PR number")
            self.info.prs.setdefault((_name(d["prRepository"], _REPO), number), None)
        elif kind == "cost-state":
            # its own end: subagents may still have been answered after the main transcript's last line
            end = datetime.fromtimestamp((float(d["startTime"]) + float(d["totalDuration"])) / 1000, UTC)
            self.info.claude = (float(d["totalCostUSD"]), max(end, self.last or end))
        message = d.get("message")
        if not isinstance(message, dict):
            return
        said = "".join(_text(message.get("content"))) if kind == "user" and self.place[1] == MAIN else ""
        if said and self.info.unattended is None and not origin and not d.get("isMeta"):
            self.info.unattended = said.startswith(UNATTENDED)
        for block in message["content"] if isinstance(message.get("content"), list) else ():
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                if _CREATE.search(str((block.get("input") or {}).get("command") or "")):
                    self.creates.add(str(block["id"]))
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in self.creates:
                made = (self.last or datetime.max.replace(tzinfo=UTC), bool(origin))
                for pr in _created(block.get("content")):
                    self.info.prs[pr] = min(self.info.prs.get(pr) or made, made)
        if kind == "assistant":
            at = _when(d["timestamp"])
            if at <= self.now:
                if message.get("model") != SYNTHETIC:
                    self._message(message, at, origin)
                self.scan.last_answer = max(self.scan.last_answer or at, at)

    def _message(self, message: dict[str, Any], at: datetime, origin: str) -> None:
        mid, model, counts = _name(message["id"]), _name(message["model"]), _counts(message["usage"])
        seen = self.scan.messages.get(mid)
        if seen is None:
            self.scan.messages[mid] = _Message(model, at, self.place, counts, origin)
            return
        seen.counts = [max(a, b) for a, b in zip(seen.counts, counts, strict=True)]
        if seen.place != self.place:
            self.scan.shared.add(mid)
            # a copy is written after the original, or marked as a fork's; then the main transcript goes first
            _, _, _, seen.place, seen.origin = min(
                (seen.at, bool(seen.origin), seen.place[1] != MAIN, seen.place, seen.origin),
                (at, bool(origin), self.place[1] != MAIN, self.place, origin))
        seen.at = min(seen.at, at)


def _transcripts(root: Path, unreadable: list[str]) -> Iterator[tuple[Path, Place]]:
    """Each transcript with its session and side: ``<project>/<session>.jsonl``, and its subagents' anywhere under
    ``<project>/<session>/``. A folder that can't be listed goes in *unreadable*: a glob would skip it in silence."""
    def skipped(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError | NotADirectoryError):  # gone, or a file beside the projects
            unreadable.append(f"{os.path.relpath(exc.filename or root, root)}: {type(exc).__name__}")

    paths: list[Path] = []
    try:
        projects = os.listdir(root)
    except OSError as exc:
        projects = []
        skipped(exc)
    for project in projects:  # one by one: a project's folder may be a link
        for folder, _, names in os.walk(root / project, onerror=skipped):
            paths += [Path(folder, n) for n in names if n.endswith(".jsonl")]
    for path in sorted(paths):
        parts = path.relative_to(root).parts
        yield path, (parts[1].removesuffix(".jsonl"), MAIN if len(parts) == 2 else SUBAGENT)


def scan(root: Path, now: datetime) -> Scan:
    """Every transcript under *root*. A line that can't be used is counted, one still being written (the last, with no
    line end) isn't; a file or folder that can't be read is named and the rest are read."""
    out = Scan()
    for path, place in _transcripts(root, out.unreadable):
        info = out.sessions.setdefault(place[0], _Session())
        info.loop_dir |= bool(_LOOP_DIR.search(path.relative_to(root).parts[0]))
        name = str(path.relative_to(root))
        reader = _Reader(out, place, info, now)
        out.files += 1
        try:
            with path.open("rb") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        reader.row(json.loads(line))
                    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                        if line.endswith(b"\n"):
                            out.malformed[name] += 1
        except OSError as exc:
            out.unreadable.append(f"{name}: {type(exc).__name__}")
    return out


# ── pricing ─────────────────────────────────────────────────────────────────

def rates(model: str, day: str) -> tuple[float, ...] | None:
    """:data:`RATES` for *model* on *day*, as ``spend_ledger.cost_usd`` charges them; None for a model with no price."""
    if not is_priced(model):
        return None
    on, m = date.fromisoformat(day), 1_000_000
    return (cost_usd(model, m, 0, on=on), cost_usd(model, 0, m, on=on), cost_usd(model, 0, 0, cache_write=m, on=on),
            cost_usd(model, 0, 0, cache_write=m, cache_write_1h=m, on=on), cost_usd(model, 0, 0, cache_read=m, on=on))


def estimate(counts: Iterable[int], rate: Iterable[float]) -> float:
    """USD for ``input, output, cache_write, cache_write_1h, cache_read`` at *rate*."""
    i, o, written, hour, read = counts
    ri, ro, rw, rh, rr = rate
    return (i * ri + o * ro + (written - hour) * rw + hour * rh + read * rr) / 1e6


def _repo(cwd: str, cache: dict[str, str]) -> str:
    """``owner/name`` of the checkout *cwd* is in, or was in (a removed worktree inside its repo); '' when unknown."""
    if not cwd:
        return ""
    if cwd not in cache:
        path = Path(cwd)
        while not os.path.isdir(path) and path != path.parent:  # Path.is_dir raises on a closed parent before 3.13
            path = path.parent
        try:
            url = subprocess.run(["git", "-C", str(path), "remote", "get-url", "origin"], capture_output=True,
                                 timeout=30, check=False, encoding="utf-8", errors="replace").stdout.strip()
        except (OSError, subprocess.SubprocessError):
            url = ""
        hit = _SLUG.search(url)
        cache[cwd] = hit.group(1) if hit else ""
    return cache[cwd]


# ── the store ───────────────────────────────────────────────────────────────

def _open(path: Path) -> sqlite3.Connection:
    """The store, created 0600: it names private repos. A store an older version left looser is tightened too: the
    mode in os.open applies only when the file is created."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.fstat(fd).st_mode & 0o077:
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    conn = sqlite3.connect(str(path), timeout=30)
    for ddl in _DDL:
        conn.execute(ddl)
    return conn


def _memory(path: Path) -> sqlite3.Connection:
    """A copy of the store in memory, for a dry run: the same steps, and the file is never written."""
    conn = sqlite3.connect(":memory:")
    if path.is_file():
        with closing(_ro(path)) as src:
            src.backup(conn)
    for ddl in _DDL:
        conn.execute(ddl)
    return conn


def _kept(path: Path) -> bool:
    """Whether the store holds any usage."""
    with closing(_memory(path)) as conn:
        return bool(conn.execute("SELECT EXISTS (SELECT 1 FROM usage)").fetchone()[0])


def _put(conn: sqlite3.Connection, table: str, keys: dict[str, Any], values: dict[str, Any]) -> str:
    """Write one row; ``added``, ``updated`` or ``unchanged``.

    ``IS``, not ``=``: SQL never treats NULL as equal to NULL, so a None key would miss its row and be inserted again.
    Compared as tuples: ``fetchone`` is a ``sqlite3.Row`` when the connection's row factory is set, and a Row is not
    equal to a tuple of the same values.
    """
    where = " AND ".join(f"{k} IS ?" for k in keys)
    old = conn.execute(f"SELECT {', '.join(values)} FROM {table} WHERE {where}", (*keys.values(),)).fetchone()
    if old is None:
        cols = [*keys, *values]
        conn.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                     (*keys.values(), *values.values()))
        return "added"
    if tuple(old) == tuple(values.values()):
        return "unchanged"
    conn.execute(f"UPDATE {table} SET {', '.join(f'{k} = ?' for k in values)} WHERE {where}",
                 (*values.values(), *keys.values()))
    return "updated"


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _the_loops(info: _Session, stored: bool) -> bool:
    """Whether a session no record names is the pack loop's."""
    if info.unattended is not None:
        return info.unattended
    # a project's folder spells "/" as "-": where the session's own directory is known, one of its names must match.
    # Unknown for one already stored: its main transcript is gone or can't be read, and what was kept stays
    return info.loop_dir and (any(_LOOP_DIR.search(p) for p in Path(info.cwd).parts) if info.cwd else not stored)


def _write(conn: sqlite3.Connection, found: Scan, own: set[str]) -> dict[str, Any]:
    """Merge *found* into the store. Returns what changed."""
    settled = {m: at for m, *at in conn.execute("SELECT message, session, side, day FROM shared_message")}
    known = {r[0] for r in conn.execute("SELECT session FROM session")}
    by_name = {s for s, i in found.sessions.items() if _the_loops(i, s in known)} - own
    left_out = own | by_name
    for sid in known & left_out:  # recorded while the loop's session was still running
        for table in ("usage", "session", "session_pr"):
            conn.execute(f"DELETE FROM {table} WHERE session = ?", (sid,))

    totals: dict[Key, list[int]] = {}
    spans: dict[str, tuple[datetime, datetime]] = {}
    checked: dict[str, float] = {}  # our estimate of the messages Claude Code's own total covers
    for mid, m in found.messages.items():
        gone = m.origin in known or m.origin in left_out  # only the copy was read: the original's row or the loop has it
        place = (m.origin, MAIN) if gone else m.place
        sid, side, day = settled.get(mid) or (*place, m.at.date().isoformat())
        if m.origin or mid in found.shared:
            _put(conn, "shared_message", {"message": mid}, {"session": sid, "side": side, "day": day})
        # settled in a session that is neither here nor in the store: one left out by name, whose transcript is gone
        if sid in left_out or (sid not in found.sessions and sid not in known):
            continue
        key = (sid, m.model, day, side)
        totals[key] = [a + b for a, b in zip(totals.get(key, [0] * len(COUNTS)), [1, *m.counts], strict=True)]
        first, last = spans.get(sid, (m.at, m.at))
        spans[sid] = (min(first, m.at), max(last, m.at))
        claude = found.sessions[sid].claude if sid in found.sessions else None
        if claude and m.at <= claude[1]:
            rate = rates(m.model, day)
            checked[sid] = checked.get(sid, 0.0) + (estimate(m.counts, rate) if rate else 0.0)

    rows: Counter[str] = Counter()
    for (sid, model, day, side), counts in totals.items():
        old = conn.execute(f"SELECT {', '.join((*COUNTS, *RATES))} FROM usage WHERE session = ? AND model = ? "
                           "AND day = ? AND side = ?", (sid, model, day, side)).fetchone()
        rate = rates(model, day)
        if old:
            old = tuple(old)  # a Row does not slice, and is not equal to a tuple
            counts = [max(a, b) for a, b in zip(counts, old, strict=False)]
            rate = old[len(COUNTS):] if old[-1] is not None else rate
        rows[_put(conn, "usage", {"session": sid, "model": model, "day": day, "side": side},
                  {**dict(zip(COUNTS, counts, strict=True)), **dict(zip(RATES, rate or [None] * len(RATES), strict=True)),
                   "est_usd": estimate(counts[1:], rate) if rate else None})] += 1
    # a row whose transcript is gone gets its estimate too, once its model has a price
    for sid, model, day, side, *counts in conn.execute(
            f"SELECT session, model, day, side, {', '.join(COUNTS[1:])} FROM usage WHERE est_usd IS NULL").fetchall():
        if rate := rates(model, day):
            _put(conn, "usage", {"session": sid, "model": model, "day": day, "side": side},
                 {**dict(zip(RATES, rate, strict=True)), "est_usd": estimate(counts, rate)})

    makers = {(slug, n): s for slug, n, s in conn.execute("SELECT repo, number, session FROM session_pr WHERE created = 1")}
    for _, sid, pr in sorted((at, s, pr) for s, i in found.sessions.items() for pr, at in i.prs.items() if at):
        makers.setdefault(pr, sid)
    repos: dict[str, str] = {}
    for sid, (first, last) in spans.items():
        info = found.sessions.get(sid) or _Session()
        old = conn.execute("SELECT repo, first_at, last_at, claude_usd, claude_est_usd FROM session WHERE session = ?",
                           (sid,)).fetchone()
        if old is not None:
            old = tuple(old)  # a Row does not slice
        repo = (old[0] if old else "") or _repo(info.cwd, repos)
        theirs, ours = old[3:] if old else (None, None)
        if info.claude:
            theirs, ours = info.claude[0], max(checked.get(sid, 0.0), ours or 0.0)
        _put(conn, "session", {"session": sid},
             {"repo": repo, "first_at": min(_iso(first), old[1]) if old else _iso(first),
              "last_at": max(_iso(last), old[2]) if old else _iso(last),
              "claude_usd": theirs, "claude_est_usd": ours})
        for slug, number in info.prs:
            _put(conn, "session_pr", {"session": sid, "repo": slug, "number": number},
                 {"created": int(makers.get((slug, number)) == sid)})
    return {"rows": dict(rows), "loop_sessions": len(set(found.sessions) & own), "loop_by_name": len(by_name),
            "dropped": len(known & left_out)}


def _gaps(conn: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    """The recent sessions whose estimate is far from Claude Code's own total, widest first."""
    since = _iso(now - timedelta(days=GAP_RECENT_DAYS))
    rows = conn.execute("SELECT session, claude_usd, claude_est_usd FROM session WHERE claude_usd IS NOT NULL "
                        "AND last_at >= ?", (since,)).fetchall()
    out = [{"session": s, "claude_usd": c, "est_usd": e} for s, c, e in rows
           if abs(e - c) >= GAP_USD and abs(e - c) > GAP_SHARE * c]
    return sorted(out, key=lambda g: -abs(g["est_usd"] - g["claude_usd"]))


def _totals(conn: sqlite3.Connection) -> dict[str, Any]:
    usd = " + ".join(f"{c} * {r}" for c, r in (("input", "rate_input"), ("output", "rate_output"),
                                               ("(cache_write - cache_write_1h)", "rate_cache_write"),
                                               ("cache_write_1h", "rate_cache_write_1h"), ("cache_read", "rate_cache_read")))
    side = {s: {**dict(zip((*COUNTS, "est_usd"), r, strict=True))} for s, *r in conn.execute(
        f"SELECT side, {', '.join(f'SUM({c})' for c in COUNTS)}, COALESCE(SUM({usd}), 0) / 1e6 FROM usage GROUP BY side")}
    model = {m: {"messages": n, "est_usd": e} for m, n, e in conn.execute(
        "SELECT model, SUM(messages), SUM(est_usd) FROM usage GROUP BY model ORDER BY SUM(est_usd) DESC")}
    one = conn.execute("SELECT COUNT(*), SUM(repo = ''), SUM(claude_usd), SUM(claude_est_usd), "
                       "COUNT(claude_usd) FROM session").fetchone()
    prs = conn.execute("SELECT COALESCE(SUM(created), 0), COUNT(*) - COALESCE(SUM(created), 0) FROM session_pr").fetchone()
    days = conn.execute("SELECT MIN(day), MAX(day), COUNT(*) FROM usage").fetchone()
    return {"sessions": one[0], "sessions_no_repo": one[1] or 0, "first_day": days[0], "last_day": days[1],
            "rows": days[2], "sides": side, "models": model,
            "est_usd": sum(s["est_usd"] for s in side.values()),
            "claude_check": {"sessions": one[4], "claude_usd": one[2] or 0.0, "est_usd": one[3] or 0.0},
            "prs_created": prs[0], "prs_linked_only": prs[1]}


def _mark(conn: sqlite3.Connection, now: datetime, ok: bool, problems: dict[str, Any]) -> None:
    conn.execute("INSERT INTO collection (id, tried_at, ok_at, problems) VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE "
                 "SET tried_at = excluded.tried_at, ok_at = COALESCE(excluded.ok_at, ok_at), problems = excluded.problems",
                 (_iso(now), _iso(now) if ok else None, json.dumps(problems)))


def _silent(found: Scan) -> bool:
    """Whether transcripts still grow but nothing new in them is an answer: their format changed. A first prompt after
    some idle days has no answer yet, so lines on one later day alone are no sign of it."""
    if found.last_line is None:
        return False
    # no answer yet: the first line's date is the reference, so a fresh prompt is not a format change by itself
    reference = found.last_answer
    if reference is None:
        if not found.days:
            return False
        reference = datetime.combine(min(found.days), datetime.min.time(), tzinfo=UTC)
    answered = reference.date()
    return (found.last_line - reference > timedelta(days=STALE_DAYS)
            and sum(day > answered for day in found.days) > 1)


def collect(output_dir: str | Path, *, root: Path | None = None, path: str | Path | None = None,
            ledger: str | Path | None = None, dry_run: bool = False, now: datetime | None = None) -> dict[str, Any]:
    """Read every transcript and merge it into the store, in one transaction. With *dry_run* the same steps run on a
    copy in memory. ``ok`` is False when a transcript couldn't be read, or new ones hold no answers: the rest is kept, and
    the last good collection stays the one before. Raises CollectError, writing only that it failed, when nothing can be collected."""
    now, db = now or datetime.now(UTC), store_path(path)
    try:
        found = scan(root or transcripts_root(), now)
        if not found.messages and (found.files or _kept(db)):  # neither: Claude Code isn't used on this host
            # a first prompt has no answer yet; only stale lines across later days say the format changed
            if _kept(db) or found.last_line is None or _silent(found):
                raise CollectError(f"no usage in {found.files} transcript(s) under {root or transcripts_root()}: none are "
                                   "there, or their format changed")
        own = own_sessions(output_dir, ledger)
    except CollectError as exc:
        if not dry_run:
            with closing(_open(db)) as conn, conn:
                _mark(conn, now, False, {"error": str(exc)[:300]})
        raise
    with closing(_memory(db) if dry_run else _open(db)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        changed = _write(conn, found, own)
        gaps = _gaps(conn, now)
        unpriced = [m for (m,) in conn.execute("SELECT DISTINCT model FROM usage WHERE est_usd IS NULL ORDER BY model")]
        silent = _silent(found)
        ok = not found.unreadable and not silent
        _mark(conn, now, ok, {"unreadable": len(found.unreadable), "malformed": found.malformed.total(), "silent": int(silent),
                              "unpriced": unpriced, "gaps": len(gaps)})
        return {"ok": ok, "dry_run": dry_run, "store": str(db.resolve()), "files": found.files, **changed,
                "unreadable": found.unreadable, "silent": silent, "malformed": dict(found.malformed), "unpriced": unpriced, "gaps": gaps,
                "totals": _totals(conn)}


def lines(rep: dict[str, Any]) -> list[str]:
    """Plain text for ``ai-audit session-usage collect``."""
    t, r, c = rep["totals"], rep["rows"], rep["totals"]["claude_check"]
    out = [f"{'Dry run, nothing written to' if rep['dry_run'] else 'Wrote'} {rep['store']}",
           f"{rep['files']} transcripts read; rows: {r.get('added', 0)} added, {r.get('updated', 0)} updated, "
           f"{r.get('unchanged', 0)} unchanged",
           f"Left out: {rep['loop_sessions']} sessions the ledger or the pack loop's logs name, {rep['loop_by_name']} "
           f"more by their first prompt or worktree name; {rep['dropped']} recorded earlier removed",
           f"In the store: {t['sessions']} sessions ({t['sessions_no_repo']} with no known repo), {t['first_day'] or '-'} to "
           f"{t['last_day'] or '-'}, ${t['est_usd']:,.2f} at API list prices (an estimate, not a bill)"]
    out += [f"  {side:9s} {s['messages']:>9,} messages  {s['input']:>13,} in  {s['output']:>13,} out  "
            f"{s['cache_write']:>15,} cache write ({s['cache_write_1h']:,} 1h)  {s['cache_read']:>17,} cache read  "
            f"${s['est_usd']:,.2f}" for side, s in t["sides"].items()]
    out += [f"  {m:28s} {v['messages']:>9,} messages  "
            f"{'no price' if v['est_usd'] is None else '$' + format(v['est_usd'], ',.2f')}" for m, v in t["models"].items()]
    out += [f"PRs: {t['prs_created']} created by their session, {t['prs_linked_only']} only linked to it",
            f"Against Claude Code's own total, {c['sessions']} sessions: ${c['est_usd']:,.2f} here, "
            f"${c['claude_usd']:,.2f} there"]
    out += [f"GAP {g['session']}: ${g['est_usd']:,.2f} here, ${g['claude_usd']:,.2f} by Claude Code" for g in rep["gaps"]]
    out += [f"NO PRICE {m}: add it to config/models.yaml" for m in rep["unpriced"]]
    out += [f"MALFORMED {name}: {n} line(s) not counted" for name, n in rep["malformed"].items()]
    if rep["silent"]:
        out.append(f"SILENT: over {STALE_DAYS:g} days of new transcript lines hold no answer; their format may have changed")
    out += [f"UNREADABLE {name}" for name in rep["unreadable"]]
    return out


# ── the watchdog ────────────────────────────────────────────────────────────

def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:  # deleted since it was listed
        return float("inf")


def health(*, path: str | Path | None = None, root: Path | None = None, now: datetime | None = None) -> dict[str, Any]:
    """The watchdog's ``interactive`` check, as ``watchdog.Check``'s fields."""
    db, now = store_path(path), now or datetime.now(UTC)
    name, run = "interactive", "ai-audit session-usage collect"
    if not db.is_file():
        there = root or transcripts_root()
        if not there.is_dir():
            return {"name": name, "status": "ok", "detail": "no Claude Code transcripts on this host"}
        # a new install has STALE_DAYS to enable the timer, as a collection that stopped has
        late = any(now.timestamp() - _mtime(p) > STALE_DAYS * 86400 for p in there.glob("*/*.jsonl"))
        return {"name": name, "status": "fail" if late else "warn", "alert_key": "never",
                "detail": "interactive Claude Code usage was never collected, and its transcripts are being deleted",
                "next_step": f"{run}, then enable ai-audit-session-usage.timer"}
    try:
        with closing(_ro(db)) as conn:
            row = conn.execute("SELECT tried_at, ok_at, problems FROM collection").fetchone()
            tried, good, problems = row or ("", None, "{}")
            problems = json.loads(problems)
            last = _when(good) if good else None
    except (sqlite3.Error, ValueError) as exc:
        return {"name": name, "status": "fail", "detail": f"{db} unreadable: {type(exc).__name__}: {exc}",
                "next_step": f"Move it aside only if it can't be repaired, then {run}", "alert_key": "store"}
    what = problems.get("error") or ", ".join(
        [f"{problems[k]} {label}" for k, label in (("unreadable", "transcript(s) unreadable"), ("malformed", "line(s) "
         "not counted"), ("silent", "sign that the transcripts' format changed (new lines, no answers)"), ("gaps", "session(s) far from Claude Code's own total")) if problems.get(k)]
        + [f"no price for {m}" for m in problems.get("unpriced") or []])
    # which problems there are, not how many: a changed count is no new notice
    kinds = "error" if problems.get("error") else ",".join(
        [k for k in ("unreadable", "malformed", "silent", "gaps") if problems.get(k)] + (problems.get("unpriced") or []))[:200]
    if last is None or now - last > timedelta(days=STALE_DAYS):
        return {"name": name, "status": "fail", "alert_key": "stale",
                "detail": f"interactive Claude Code usage last collected in full {good or 'never'} (last try {tried or 'never'}"
                          f"{': ' + what if what else ''}); a transcript is deleted after about 30 days",
                "next_step": f"journalctl --user -u ai-audit-session-usage.service --since -3d, then {run}"}
    if what:
        return {"name": name, "status": "warn", "detail": f"the last collection ({tried}): {what}", "alert_key": kinds,
                "next_step": f"{run} --dry-run names each one"}
    return {"name": name, "status": "ok", "detail": f"interactive Claude Code usage collected {good}"}
