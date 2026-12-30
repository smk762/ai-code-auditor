"""New error signatures per provider (#613): a new kind of session failure is named to a person the night it starts.

The fix loop (``auditor/fix_loop.py``) talks to xAI and Gemini through fakes in the tests, so a provider that changes
its tool-call format shows only as sessions that end without a decision; :data:`pack_loop.MAX_CONSECUTIVE_MISSES` of
those in a row end the provider's night, and the reason sits in per-session traces nobody reads together. The night
page lists the errors sessions ended in (``auditor/provider_errors.py``, the page half of #613); this is the other
half, with no model:

- :func:`signature` is an error text with what varies masked: ids, quoted values, file paths, query strings, amounts
  and numbers (an HTTP status stays). The night page reads it from here: one masker, so a notice and the page name
  a fault the same way. The fix loop's own refusals of a tool call name a path or a pattern where no mask can tell
  it from a word, so those are masked by where it stands (:data:`_TOOL_TEXTS`).
- :func:`session_signatures` gives a session's signatures: the error it ended in (``end``: the run log's ``error``,
  by :func:`ended_in`, so not an end at the session's own limit; with the reply's shape when the model went
  silent), each tool call the loop couldn't run as a call (``call``: no such tool, arguments that aren't a JSON
  object, don't fit the tool or leave out what it needs) and each call a tool refused (``tool``: a path that isn't
  there, a pattern git can't read). The last are the model's own slips: counted, never told.
- :func:`observe` is called for every session the pack loop writes to its run log (a pack's, a CI fix, a review).
  It appends the session's signatures to ``pack_loop/error_signatures.jsonl`` (append-only; one line per session and
  signature, with its count) and sends the status webhooks a ``notice`` for each ``end`` or ``call`` signature its
  provider hasn't shown in the last :data:`WINDOW_DAYS` days: the provider, the signature, the session and its trace.
  That is after the first session that shows it, so before the run gives up on the provider. At most
  :data:`MAX_NOTICES` a provider and night; the first call on a host with no log yet reads the run logs and traces
  already there and tells nothing. A notice no status webhook took leaves its signature new (the row says
  ``unsent``), so the provider's next session that shows it tries again.
- :func:`night_counts` is a night's table, read leniently: per provider, the sessions, those that ended in an error,
  and each signature's count (``ai-audit error-signatures``).

What it doesn't do: it reports a format change, it doesn't catch one before release, and a failure whose text and
reply shape match a known one stays known. A change to the masking makes every signature new once. Nothing here
calls a model or a provider.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from argus_cortex.fs import PathRefused, safe_name

from auditor.git_ops import redact_secrets
from auditor.providers import provider_of

logger = logging.getLogger(__name__)

REPORT_DIR = "pack_loop"
TRACE_DIR = "fix_loop"  # fix_loop.TRACE_DIR: a session's trace is <session>.json there
LOG_NAME = "error_signatures.jsonl"
WINDOW_DAYS = 30   # a signature its provider hasn't shown for this long is new again
MAX_NOTICES = 5    # new-signature notices per provider and night: past it they are logged and counted, not sent
TOLD = ("end", "call")  # the kinds a new signature of is told; ``tool`` is the model's slip with a tool that works
# The fix loop's refusals of a call it couldn't run as one (test_error_signatures holds them to the loop's own
# words): no such tool, arguments it can't read, an argument the tool needs left out or given in another form (a
# line number that isn't a number, the review's findings that aren't a list of objects). The signs of a provider
# whose tool calls changed shape; none was seen in the 314 refused calls of 17 real nights but one made-up tool name.
CALL_SHAPE = re.compile(r"no such tool|arguments are not JSON|arguments must be a JSON object|bad arguments"
                        r"|\w+ is required, as a string|start and end are line numbers"
                        r"|start must be a line number|findings must be a list of objects")
ENDED = re.compile(r"^session ended on (\w+)")  # fix_loop's End outcome, as the run log's ``error`` opens
MAX_TEXT = 200
# How a session says it reached a limit: the fix loop's ends (auditor/fix_loop.py: converse) and Claude Code's.
AT_LIMIT = frozenset({"error_turns", "error_budget", "error_tool_bytes", "error_timeout", "error_max_turns",
                      "error_max_budget_usd"})
_LOCK = threading.Lock()

_MASKS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(https?://[^\s?#'\"]+)[?#][^\s'\"]*"), r"\1"),
    (re.compile(r"(?<!\w)'[^']*'(?!\w)|\"[^\"]*\""), "'…'"),
    (re.compile(r"(?<![\w:/.])~?/(?:[\w.@+-]+/)+[\w.@+-]*"), "<path>"),
    (re.compile(r"\b(?=[\w-]*\d)[A-Za-z0-9_-]{20,}\b|\b(?=[0-9a-f]*\d)[0-9a-f]{8,}\b"), "<id>"),
    # never an HTTP status, whatever the number (_STATUS would keep 400 to 599): a place in a text (a JSON error's
    # ``line 1 column 412 (char 411)``), a count of something
    (re.compile(r"\b(line|column|char) \d+\b"), r"\1 <n>"),
    (re.compile(r"(?<![\w.<-])\d[\d,]*(?= (?:bytes|lines|more|seconds|minutes|times|turns)\b)"), "<n>"),
)
_NUMBER = re.compile(r"(?<![\w.<-])\d[\d,]*(?:\.\d+)?(?=(?:ms|s|k|M)?\b)(?!-)")
_STATUS = re.compile(r"[45]\d\d")
PR_UNKNOWN = "GitHub couldn't say whether the session opened a PR: claim kept"  # pack_loop.work_one's note
# pack_loop.work_one's notes, after any error: neither is a failure of the session
_LOOP_NOTE = re.compile(rf"(?:^|; )(?:agent box kept at |{re.escape(PR_UNKNOWN)}).*", re.DOTALL)

# The fix loop's refusals of a tool call (conductor/hunter_tools.py, auditor/fix_loop.py), each with what it names
# masked by where it stands: a bare ``venv`` or ``docs`` is a path only there, the model's grep pattern may hold any
# quote, and the trace cuts a long one inside its quoted path.
_TOOL_TEXTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(no such path on the worktree|no such file): .+"), r"\1: <path>"),
    (re.compile(r"^(no such tool): \S.*"), r"\1: <name>"),
    (re.compile(r"^\S+ (is a directory, not a file|is a symlink: refused)"), r"<path> \1"),
    (re.compile(r"^\S+: \d+ (bytes, more than the) \d+ "), r"<path>: <n> \1 <n> "),
    (re.compile(r"^\S+: (writes under) .+ (are refused)"), r"<path>: \1 <path> \2"),
    (re.compile(r"^\S+: (a change to this file needs )"), r"<path>: \1"),
    (re.compile(r"^\S+ has \d+ lines; start \d+ "), "<path> has <n> lines; start <n> "),
    (re.compile(r"^end \d+ is before start \d+"), "end <n> is before start <n>"),
    (re.compile(r"^old occurs \d+ times in \S+:"), "old occurs <n> times in <path>:"),
    (re.compile(r"^(grep failed: [^']*)'.*'(: .*)?$"), r"\1<pattern>\2"),
    (re.compile(r"^(absolute paths are refused: [^(]*)\(.*"), r"\1(<path>)"),
    (re.compile(r"^'[^']*' (is refused: the tools read inside the repo only) \(.*"), r"<path> \1 (<path>)"),
)


def signature(text: Any) -> str:
    """The first line of an error (a session's end, a tool call's refusal), with what differs between two runs of
    the same fault masked. The night page's text for it, and the notice's."""
    line = next((ln for ln in (ln.strip() for ln in redact_secrets(str(text or "")).splitlines()) if ln),
                "no error text")
    for pattern, put in _TOOL_TEXTS:
        line, n = pattern.subn(put, line, count=1)
        if n:
            break
    for pattern, put in _MASKS:
        line = pattern.sub(put, line)
    line = _NUMBER.sub(lambda m: m.group(0) if _STATUS.fullmatch(m.group(0)) else "<n>", line)
    return line if len(line) <= MAX_TEXT else line[:MAX_TEXT - 1] + "…"


def ended_in(row: dict[str, Any]) -> tuple[str, str]:
    """How a run-log line's session ended: ``("limit", "")`` at one of its own limits, ``("error", text)`` in an
    error (the text without the loop's note of where it kept the box, "" when the line gives none), else
    ``("ok", "")``. A CI-fix line has no ``subtype``: the fix loop's end at a limit is read from its ``error``."""
    error = str(row.get("error") or "")
    ended = ENDED.match(error)
    subtype = str(row.get("subtype") or "") or (f"error_{ended.group(1)}" if ended else "")
    if row.get("limited") or subtype in AT_LIMIT:
        return "limit", ""
    error = without_box_note(error)
    return ("error", error) if error or row.get("is_error") else ("ok", "")


def without_box_note(error: str) -> str:
    """*error* without the loop's notes of where it kept the session's box and that GitHub couldn't say whether it
    opened a PR (:data:`PR_UNKNOWN`): they say where the work is and why the claim stays, not that the session failed."""
    return _LOOP_NOTE.sub("", error)


def without_pr_note(error: str) -> str:
    """*error* without :data:`PR_UNKNOWN` alone, for the reports that count any other text here as an error."""
    return re.sub(rf"(?:^|; ){re.escape(PR_UNKNOWN)}", "", error)


def _shape(trace: Iterable[Any]) -> str:
    """The shape of the last reply that called no tool (``finish=stop keys=content,role``), from the trace's turn
    rows: a provider that moves its tool calls to another field still ends ``silent``, with another shape."""
    last = ""
    for row in trace:
        if isinstance(row, dict) and row.get("calls") == 0 and row.get("shape"):
            last = str(row["shape"])
    return re.sub(r"[^\w=, -]", "", last)[:100]


def session_signatures(row: dict[str, Any], trace: Iterable[Any] = ()) -> list[tuple[str, str, int]]:
    """``(kind, signature, count)`` for one session: its run-log *row* and its fix-loop *trace* rows, when it has
    one. ``end`` is the error the session ended in, when it did (:func:`ended_in`); ``call`` and
    ``tool`` are one kind of refused tool call, with how many of them."""
    trace = [r for r in trace if isinstance(r, dict)]
    out: list[tuple[str, str, int]] = []
    how, error = ended_in(row)
    if how == "error":
        end = signature(error) if error.strip() else f"no error text ({row.get('subtype') or 'no subtype'})"
        ended = ENDED.match(error)
        shape = _shape(trace) if ended and ended.group(1) == "silent" else ""
        out.append(("end", f"{end} [{shape}]" if shape else end, 1))
    tools = Counter(signature(r["error"]) for r in trace if r.get("error") and r.get("tool") is not None)
    out += [("call" if CALL_SHAPE.match(s) else "tool", s, n) for s, n in sorted(tools.items())]
    return out


def _trace(output_dir: Path, session: str) -> list[Any]:
    if not session:
        return []
    try:
        path = output_dir / REPORT_DIR / TRACE_DIR / f"{safe_name(session, label='session')}.json"
        got = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError, PathRefused):
        return []
    rows = got.get("trace") if isinstance(got, dict) else None
    return rows if isinstance(rows, list) else []


def _lines(path: Path) -> list[dict[str, Any]]:
    """A JSONL file's rows, leniently: a line that isn't a JSON object is skipped, a missing file is no rows."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    # Split on "\n" only: str.splitlines() also breaks on U+2028, U+2029, \x1c-\x1e and \x85, which valid JSON
    # strings may hold unescaped, and would cut such a row in two so that neither half parses.
    for line in text.split("\n"):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def read(output_dir: str | Path) -> list[dict[str, Any]]:
    """The signature log's rows that name a night, a provider and a signature."""
    return [r for r in _lines(Path(output_dir) / REPORT_DIR / LOG_NAME)
            if all(isinstance(r.get(k), str) and r.get(k) for k in ("night", "signature")) and "provider" in r]


def _ran(row: dict[str, Any]) -> bool:
    """A run-log row of a session that ran: not a pick the pre-flight skipped, not a PR the CI pass only looked at, not
    a session the agent box refused to start (no provider's error, and ``watchdog.check_refusals`` alerts on it)."""
    return (bool(row.get("started_at")) and not row.get("preflight") and not row.get("box_refused")
            and row.get("action", "fix") != "none")


def _rows(output_dir: Path, row: dict[str, Any]) -> list[dict[str, Any]]:
    model = str(row.get("model") or "")
    provider = provider_of(model) if model else ""
    session = str(row.get("session_id") or "")
    return [{"night": str(row.get("started_at") or "")[:10], "provider": provider, "model": model,
             "agent": str(row.get("agent") or ""), "kind": kind, "signature": sig, "n": n, "session": session}
            for kind, sig, n in session_signatures(row, _trace(output_dir, session))]


def _run_logs(output_dir: Path) -> list[dict[str, Any]]:
    """Every session the run logs hold (``<date>.jsonl``, ``ci-<date>.jsonl``), oldest file first."""
    d = output_dir / REPORT_DIR
    try:
        names = sorted(p for p in d.iterdir() if re.fullmatch(r"(ci-)?\d{4}-\d\d-\d\d\.jsonl", p.name))
    except OSError:
        return []
    return [r for p in sorted(names, key=lambda p: p.name[-16:]) for r in _lines(p) if _ran(r)]


def _append(output_dir: Path, rows: list[dict[str, Any]]) -> None:
    d = output_dir / REPORT_DIR
    d.mkdir(parents=True, exist_ok=True)
    with (d / LOG_NAME).open("a", encoding="utf-8") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in rows))


def backfill(output_dir: str | Path, *, skip_session: str = "") -> int:
    """Start the log from the run logs and traces already on disk, when there is no log yet: what the providers have
    shown so far is known, not new. The rows written (0 when the log exists)."""
    out = Path(output_dir)
    if (out / REPORT_DIR / LOG_NAME).exists():
        return 0
    rows = [r for row in _run_logs(out) if not skip_session or row.get("session_id") != skip_session
            for r in _rows(out, row)]
    _append(out, rows)  # written even when empty: the next session is then judged against a log that exists
    return len(rows)


def _since(night: str) -> str:
    try:
        return (date.fromisoformat(night) - timedelta(days=WINDOW_DAYS)).isoformat()
    except ValueError:
        return ""


def _send(status: dict[str, Any], notify: Callable[[dict[str, Any]], Any] | None) -> bool:
    try:
        from conductor.webhook import notify_extra_targets, reached

        return reached(notify_extra_targets(status=status) if notify is None else notify(status))
    except Exception:  # the log holds it either way
        logger.exception("error signatures: the notice failed")
        return False


def _notice(provider: str, model: str, session: str, tell: list[dict[str, Any]]) -> dict[str, Any]:
    """The status webhooks' ``notice`` of the signatures in *tell*, all one session's."""
    who = provider or "an unknown provider"
    one = (f"{who}: {len(tell)} new error signature(s) in the pack loop's sessions (not seen in "
           f"{WINDOW_DAYS} days): {tell[0]['signature']}")
    lines = [f"- [{r['kind']}] {r['signature']} (x{r['n']})" for r in tell]
    where = f"session {session or '?'} ({model or '?'}), trace {REPORT_DIR}/{TRACE_DIR}/{session}.json"
    return {"type": "pack_loop_error_signature", "source": "ai-code-auditor", "severity": "notice",
            "requires_ack": False, "quiet_exempt": False,
            "started_at": datetime.now(UTC).isoformat(timespec="seconds"), "summary_one_liner": one[:300],
            "summary": "\n".join([one, *lines, where]), "provider": provider, "model": model,
            "session": session, "signatures": [{k: r[k] for k in ("kind", "signature", "n")} for r in tell]}


def observe(output_dir: str | Path, row: dict[str, Any], *,
            notify: Callable[[dict[str, Any]], Any] | None = None) -> list[dict[str, Any]]:
    """Log one session's signatures and tell the status webhooks of each its provider hasn't shown in
    :data:`WINDOW_DAYS` days. *row* is the session's run-log line. The rows written; those it set out to tell carry
    ``new``, and ``unsent`` too when no status webhook took the notice: the signature then stays new, and the
    provider's next session that shows it tries again (each try counts toward :data:`MAX_NOTICES`)."""
    out = Path(output_dir)
    if not _ran(row):
        return []
    with _LOCK:
        session = str(row.get("session_id") or "")
        backfill(out, skip_session=session)
        mine = _rows(out, row)
        if not mine:
            return []
        night, provider = mine[0]["night"], mine[0]["provider"]
        since = _since(night)
        # no later bound: a session that started the night before and ends after one that started tonight still
        # finds what that one was told
        past = [r for r in read(out) if r.get("provider") == provider and since <= r["night"]]
        unsent: set[tuple[Any, str]] = set()
        for r in past:  # in the log's order: a notice that got out settles an earlier one that didn't
            if r.get("new"):
                (unsent.add if r.get("unsent") else unsent.discard)((r.get("kind"), r["signature"]))
        known = {(r.get("kind"), r["signature"]) for r in past} - unsent
        told = sum(1 for r in past if r.get("new") and r["night"] == night)
        fresh = [r for r in mine if r["kind"] in TOLD and (r["kind"], r["signature"]) not in known]
        tell = fresh[:max(0, MAX_NOTICES - told)]
        for r in tell:
            r["new"] = True
        # sent before the rows are written, so a row says whether its notice got out, and under the lock, so no
        # other session tells the same signature meanwhile (a notice waits at most the webhooks' timeout). The log
        # is opened first (backfill made it): one that can't be written raises here and tells nothing, where a
        # notice sent and then not logged would be sent again by every session after it.
        with (out / REPORT_DIR / LOG_NAME).open("a", encoding="utf-8") as fh:
            if tell and not _send(_notice(provider, mine[0]["model"], session, tell), notify):
                for r in tell:
                    r["unsent"] = True
                logger.warning("error signatures: the notice reached no status webhook, so the next session that "
                               "shows it tries again: %s: %s", provider or "an unknown provider", tell[0]["signature"])
            fh.write("".join(json.dumps(r) + "\n" for r in mine))
    if len(fresh) > len(tell):
        logger.warning("error signatures: %d more new signature(s) for %s on %s not told (%d a night)",
                       len(fresh) - len(tell), provider or "an unknown provider", night, MAX_NOTICES)
    return mine


def night_counts(output_dir: str | Path, night: str) -> dict[str, dict[str, Any]]:
    """*night*'s table per provider: ``sessions`` and how many ended in an ``error`` (from the run logs), and
    ``signatures``: ``{(kind, signature): {"n", "sessions", "models", "first_seen", "new"}}`` from the log,
    ``first_seen`` being the first night the log holds it for the provider."""
    out = Path(output_dir)
    table: dict[str, dict[str, Any]] = {}

    def of(provider: str) -> dict[str, Any]:
        return table.setdefault(provider, {"sessions": 0, "error": 0, "signatures": {}})

    for row in _run_logs(out):
        if str(row.get("started_at") or "")[:10] != night:
            continue
        model = str(row.get("model") or "")
        t = of(provider_of(model) if model else "")
        t["sessions"] += 1
        t["error"] += ended_in(row)[0] == "error"
    first: dict[tuple[Any, ...], str] = {}
    log = read(out)
    for r in log:
        key = (r.get("provider"), r.get("kind"), r["signature"])
        first[key] = min(first.get(key, r["night"]), r["night"])
    for r in log:
        if r["night"] != night:
            continue
        sigs = of(str(r.get("provider") or ""))["signatures"]
        s = sigs.setdefault((str(r.get("kind") or ""), r["signature"]),
                            {"n": 0, "sessions": 0, "models": [], "new": False,
                             "first_seen": first[(r.get("provider"), r.get("kind"), r["signature"])]})
        s["n"] += r["n"] if isinstance(r.get("n"), int) else 1
        s["sessions"] += 1
        s["new"] = s["new"] or bool(r.get("new"))
        if r.get("model") and r["model"] not in s["models"]:
            s["models"].append(r["model"])
    return table


def render(output_dir: str | Path, night: str) -> str:
    """The night's table as text."""
    table = night_counts(output_dir, night)
    if not table:
        return f"{night}: no session in the run logs"
    lines = []
    for provider in sorted(table):
        t = table[provider]
        lines.append(f"{provider or '(unknown provider)'}: {t['sessions']} session(s), {t['error']} ended in an error")
        for (kind, sig), s in sorted(t["signatures"].items(), key=lambda kv: (-kv[1]["n"], kv[0])):
            lines.append(f"  {s['n']:>4} x [{kind}] {sig}  ({s['sessions']} session(s), first seen {s['first_seen']}"
                         f"{', NEW' if s['new'] else ''})")
    return "\n".join(lines)
