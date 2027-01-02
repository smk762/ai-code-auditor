"""Per-agent API tokens (#270): who an agent is, decided by the server, with a scope and a way to cut it off.

Every agent used to share ``AI_AUDIT_API_TOKEN``, and the ``agent`` on a request is self-reported (#231), so
one agent couldn't be revoked without all of them and the server couldn't say who made a change. Now each
agent can hold its own token. The file (``AI_AUDIT_AGENT_TOKENS``, default
``~/.config/ai-code-auditor/agents/tokens.yaml``, outside git) keeps only each token's sha256::

    tokens:
      - sha256: <hex>
        agent: claude-code:claude-opus-5.5   # <tool>[:<model>], as trailers.agent_id makes it
        scope: work                          # read | work | admin
        created: 2026-12-03T00:00:00+00:00
        expires: 2027-03-03T00:00:00+00:00   # optional
        revoked: 2026-12-04T00:00:00+00:00   # set by a revoke; refused at once
        revoke_at: 2026-12-05T00:00:00+00:00 # set by a rotation: refused from then on (the grace period)
        label: build-host-2                  # the machine it is for (#512); optional
        note: why it exists

Scopes: ``read`` writes nothing; ``work`` is the pack loop (claim and status, feedback, validate_patch, a
cycle proposal, asking the server to merge its own PR), never ``force`` or an ``override_reason``; ``admin`` is
every route but a person's, decisions and overrides included (``audit_api.PERSON_ROUTES`` refuse every agent token:
grants, harm labels, issuing, revoking or rotating a token, a credit reading, a circuit clear, an extraction decision). The shared token keeps working as ``admin`` until the agents have moved, then is retired by
unsetting it. The file is re-read when it changes, so a revocation takes effect on the next request.

Agents use their own tokens, read from ``AI_AUDIT_AGENT_TOKEN``; the shared token is for people and the CLI.
The agent sessions this host launches (the pack loop) get theirs from :func:`session_token`: one ``work`` token
per agent id, minted with :func:`add` and kept in clear only in the session store (``AI_AUDIT_AGENT_SESSION_TOKENS``,
default ``~/.config/ai-code-auditor/agent-sessions/tokens.yaml``: 0600 in a 0700 directory, outside the
directory the API container mounts). A stored token that is revoked, expired, expiring within a day or no
longer ``work`` is replaced, and the old one revoked.

The host's own jobs (#310) hold one token of their own, not the shared one: ``AI_AUDIT_JOB_TOKEN``
(:func:`job_token`), issued once by a person for :data:`JOB_AGENT` at ``work`` scope and kept in this checkout's
``.env`` (0600), which the timers, the CLI and the API container read, and no agent does (the suite file is the
one agents read a line of; a patch's test run gets only ``proc.child_env``'s allowlist). It is no agent: the server logs
its requests as caller ``job:host:jobs`` with no agent, so nothing it validates or merges is credited to anyone
(as with the shared token), and it may call only :data:`JOB_ROUTES` (re-validation, releasing a stale claim, a
merge refresh), and on the status route only release a claim (``open``, compare-and-set). Agent sessions never get it (:data:`SHARED_SECRET_VARS`). Until it is issued
the jobs fall back to the shared token, with a warning.

Managing tokens (#512). Two writers share the file: the host CLI (``ai-audit agent-token``) and the API's admin
routes (``/audit/agents/tokens``; the container mounts the agents directory read-write for this). Every
read-modify-write holds an exclusive ``fcntl`` lock on ``tokens.yaml.lock`` beside the file, then replaces the file
atomically at 0600, so two writers never lose a row.

- **label**: the machine a token is for (``--label <host>``). A token from before the field whose note holds
  ``host=<x>`` is read as labelled ``<x>`` (:func:`label_of`); nothing rewrites the file for it.
- **rotate**: a replacement with the same agent, scope, label, note and expiry length; the old token gets
  ``revoke_at``, ``tokens.rotate_grace_hours`` (config/limits.yaml) ahead, and :func:`resolve` accepts it until then.
  A revoke during the grace period cuts it off at once.
- **scope policy**: ``tokens.max_scope_by_model`` in config/limits.yaml caps the scope a model may hold, checked by
  :func:`add`, so the CLI and the API both refuse a token above it.
- Every issue, revoke and rotate goes to the action log (``action_log.record_change``) with the token's sha256
  prefix and who did it: the API request's line names its caller, the CLI writes its own line. Never the token.
"""
from __future__ import annotations

import fcntl
import functools
import hashlib
import logging
import math
import os
import re
import secrets
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from auditor.fsutil import atomic_write_text, host_path
from auditor.model_registry import REGISTRY

logger = logging.getLogger(__name__)

SCOPES = ("read", "work", "admin")  # in rising order
# What each scope may do, in a line; shown on the trust policy page (test_trust_policy checks every scope has one).
SCOPE_PERMITS = {
    "read": "Reads only: no write route.",
    "work": "The pack loop's writes (WORK_ROUTES): claim and status, feedback, validate_patch, a cycle proposal, "
            "registering the PR it opened (recorded only; it never changes merge trust), and asking the server to "
            "merge its own PR (merged only where decide or a person's grant allows). Never force, an override "
            "reason, a reland review or a merge grant.",
    "admin": "Every route but a person's: decisions, overrides and the token list; never a grant, a harm label, "
             "issuing, revoking or rotating a token, a credit reading, a timeout circuit clear or an extraction "
             "decision.",
}
SHA_SHOWN = 12  # hex characters of a token's sha256 that lists, logs and the action log show
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_LEGACY_HOST_RE = re.compile(r"(?:^|[\s,;(])host=([A-Za-z0-9][A-Za-z0-9._-]{0,63})")
DEFAULT_PATH = "~/.config/ai-code-auditor/agents/tokens.yaml"
TOKEN_PREFIX = "aat_"
ENV_VAR = "AI_AUDIT_AGENT_TOKEN"  # where an agent reads its own token; never the shared AI_AUDIT_API_TOKEN


def refuse_agent_session(what: str) -> None:
    """Refuse a person-only action (cli.PERSON_ONLY) in an agent session (``AI_AUDIT_AGENT_TOKEN`` set). A weak check:
    it reads an env var the session controls (a session that clears it, or never had it, passes)."""
    if os.getenv(ENV_VAR, "").strip():
        raise SystemExit(f"ai-audit {what}: an agent session can't do this ({ENV_VAR} is set); only a person does, "
                         "from a shell without it")
SESSION_STORE_PATH = "~/.config/ai-code-auditor/agent-sessions/tokens.yaml"
SESSION_EXPIRES_DAYS = 30
MAX_EXPIRES_DAYS = 3650  # the API's cap on expires_days (audit_api.py); beyond it timedelta can overflow
SESSION_NOTE = "minted for the agent sessions this host launches (pack loop)"
# The audit API's people-and-CLI secrets, which an agent never holds: not in a pack-loop session's env
# (pack_loop.session_env), nor in a checkout's settings the awareness install rewrites
# (pack_awareness.without_shared_secrets). The CLI's admin JWT and the merge route's own GitHub token are a person's
# and the server's: with either, a session could grant itself a merge or merge on GitHub without the route.
SHARED_SECRET_VARS = ("AI_AUDIT_API_TOKEN", "AI_AUDIT_AUTH_CODE", "AI_AUDIT_AUTH_TOKEN", "AI_AUDIT_MERGE_TOKEN",
                      "AI_AUDIT_JOB_TOKEN")  # the last: the host's jobs' own (JOB_ENV_VAR, #310)

# Where an agent finds its own work token: the Argus suite file holds one per model (AUDIT_WORK_OPUS, _SONNET, _HAIKU,
# _FABLE). An agent says which model it is and reads that model's line, and only that line: sourcing the whole file
# would put the shared AI_AUDIT_API_TOKEN and the provider keys in the agent's shell. A token already in
# AI_AUDIT_AGENT_TOKEN may be another model's (one settings file serves every model a person runs), and work done
# with it is credited to that model. Every surface that hands agents the loop says this.
SUITE_FILE = "/etc/argus/suite.env"  # the host-wide copy; a person's own comes first
USER_SUITE_FILE = '"${XDG_CONFIG_HOME:-$HOME/.config}/argus/suite.env"'  # as the shell command names it
# The models that may work packs: what each is, its agent id, and the suite file line that holds its token, from
# config/models.yaml (listed_models), where a person lists one. An agent running as any other model stops and asks the
# user to switch; it never asks for a token of its own (a Cursor session on cursor:composer did, since nothing named
# which models were meant). Taking a model out revokes nothing: unlisted_holders names the tokens a person gave it that
# still work, and session_token goes on minting for it while a pack-loop tier or comparison arm names it.
LISTED_MODELS: tuple[tuple[str, str, str], ...] = REGISTRY.listed_models
SUITE_TOKEN_VARS: tuple[str, ...] = tuple(var for _, _, var in LISTED_MODELS)


def is_suite_token_var(name: str) -> bool:
    """Whether env var *name* is a suite file line that holds an agent token (:func:`suite_var`): a listed model's,
    or any other ``AUDIT_<SCOPE>_…`` line. The suite file is loaded into every entry point's env
    (``env_loader.load_env_file``), so a session this host launches must not inherit them."""
    return name in SUITE_TOKEN_VARS or name.startswith(tuple(f"AUDIT_{s.upper()}_" for s in SCOPES))


SUITE_OTHER_EXAMPLE = "AUDIT_WORK_CURSOR_GROK_4_7"  # a non-Claude line, so a Grok session finds its own name
SUITE_OTHER_NOTE = ("the listed models, each with its agent id and line: "
                    + "; ".join(f"{name} ({aid}): {var}" for name, aid, var in LISTED_MODELS))
LISTED_ONLY = (
    "Only the listed models may work packs. If you are running as any other model, in any tool, stop before claiming "
    "anything and tell the user to switch this session to one of the listed models: don't ask for a token for your "
    "model, and never use a listed model's token.")
# What a listed model whose token is missing or refused asks for: its own listed id, never one of its choosing.
ISSUE_OWN = ("The user issues yours with `ai-audit agent-token add --agent <your listed agent id> --scope work "
             "--suite-line`; don't open .env or settings files to find it.")
TOKEN_ASK = ("If you are a listed model and that fails (no line for you) or you still get a 401, stop and say so: "
             "never work under another model's token or the shared one. " + ISSUE_OWN)


def suite_token_command(var: str = "AUDIT_WORK_OPUS", files: tuple[str, ...] = (USER_SUITE_FILE, SUITE_FILE)) -> str:
    """The shell line that puts *var*'s value, from the first of *files* that has a non-empty one, in
    AI_AUDIT_AGENT_TOKEN, and fails (exit 1, a line on stderr) when none has it. An empty assignment does not
    count, including one whose value is only quotes or whitespace. *files* are shell words: quote them as the
    shell needs. It prints nothing of the token, reads no other line, and drops quotes around the value."""
    # Drop quotes before blank matches: `VAR=` or `VAR=""` in an earlier file must not hide a later token.
    return (f"export AI_AUDIT_AGENT_TOKEN=\"$(sed -n 's/^{var}=//p' {' '.join(files)} 2>/dev/null "
            f"| tr -d \"\\\"'\" | sed '/^[[:space:]]*$/d' | head -n 1)\"; "
            f"[ -n \"$AI_AUDIT_AGENT_TOKEN\" ] || {{ echo 'no {var} in the Argus suite file' >&2; false; }}")


SUITE_TOKEN_COMMAND = suite_token_command()
# The agent a write says it is (its listed agent id). Optional; when sent, the API refuses the write if the token is
# another agent's (audit_api._refuse_other_agent), instead of crediting that agent.
AGENT_HEADER = "X-Audit-Agent"
# Without it an agent exported its token once and its next command, a fresh shell, was back on the one its settings set.
# "Where you load": a pack-loop session already holds its own, and in the agent box has no suite file to load from.
SAME_COMMAND = (
    "A shell variable may not last: Claude Code runs each command in a fresh shell, back on the token its settings "
    "set. So where you load your line, load it in the same command as every write, and inside every script and "
    "background loop.")
SUITE_TOKEN_STEP = (
    "Use the work token of the model you are running as. Say which model that is. " + LISTED_ONLY + " Then check "
    "the token you hold: every claim and validate_patch answer names the agent it credits (`attribution.agent`), which "
    "must be your own tool and model. If AI_AUDIT_AGENT_TOKEN is empty, refused (settings may hold a placeholder) or "
    "credits another model, load your model's "
    "line from the Argus suite file (your own ~/.config/argus/suite.env first, then " + SUITE_FILE + "), reading only "
    "that one line and never printing it: `" + SUITE_TOKEN_COMMAND + "`, with AUDIT_WORK_OPUS replaced by your line ("
    + SUITE_OTHER_NOTE + "). " + SAME_COMMAND + " Don't source the whole file: it also holds the shared token and provider keys. "
    + TOKEN_ASK
)

# What a ``work`` token may call. Every other write route needs ``admin``.
WORK_ROUTES = frozenset({
    ("POST", "/audit/packs/{pack_id}/status"),
    ("POST", "/audit/packs/{pack_id}/feedback"),
    ("POST", "/audit/packs/{pack_id}/move"),  # to the repo that owns the fix: a wontfix here, a pack there
    ("POST", "/audit/validate_patch"),
    ("POST", "/audit/cycles/{cycle_id}/proposal"),
    ("POST", "/audit/autonomy/merge"),  # the server merges only what decide (or a person's grant) allows (#546)
    ("POST", "/audit/landing/submit"),  # Stage 2 PR-free submit: server checks decide_direct & queues (#2660)
    ("POST", "/audit/autonomy/tag"),  # the server tags only what a person's tag grant and the forge allow (#608)
    ("POST", "/audit/prs/opened"),  # who opened a PR, from this token; the record never feeds merge trust (#1022)
    ("POST", "/audit/prs/audit/answers"),  # answers to a pre-merge audit's findings; information only (#617)
    ("POST", "/audit/prs/reviewed"),  # who reviewed a PR, from this token; information only (#713)
    ("POST", "/audit/work/unblock/{repo}/{pr}/claim"),  # a lease on one's own blocked PR (auditor/unblock.py)
    ("POST", "/audit/work/unblock/{repo}/{pr}/release"),
    ("POST", "/audit/cleanup/{bot}/run"),  # the bot's next pass skips its retry wait; every cap holds (pr_scanner)
})


# The host's own jobs (#310): revalidate, the awaiting-evidence re-check, the pack loop's own calls and the merge
# poll. Not a model, never credited, and held to these routes whatever its scope (allows); add() issues it only at
# work scope.
JOB_AGENT = "host:jobs"
JOB_ENV_VAR = "AI_AUDIT_JOB_TOKEN"
JOB_ROUTES = frozenset({
    ("POST", "/audit/validate_patch"),  # revalidate, awaiting-evidence
    ("POST", "/audit/packs/{pack_id}/status"),  # the pack loop releasing a stale or abandoned claim
    ("POST", "/audit/merge"),  # merge-poll / merge-refresh: re-score after a merge into dev
    ("POST", "/audit/landing/run"),  # landing-queue: the server lands only what a person labelled (#2660)
})


def is_job(agent: str) -> bool:
    """Whether *agent* is the host's jobs (:data:`JOB_AGENT`), which no route credits as an agent."""
    from auditor.trailers import parse_agent

    return parse_agent(agent) == JOB_AGENT


@functools.cache
def warn_job_fallback() -> None:
    """Say once per process that a job sent the shared token (``warn_job_fallback.cache_clear()`` re-arms it)."""
    logger.warning("%s is unset: this job sends the shared AI_AUDIT_API_TOKEN (#310). Issue its own with "
                   "`ai-audit agent-token add --agent %s --scope work` and put it in the checkout's .env",
                   JOB_ENV_VAR, JOB_AGENT)


def job_token() -> str:
    """The token the host's jobs send: ``AI_AUDIT_JOB_TOKEN``, else the shared ``AI_AUDIT_API_TOKEN`` with a
    warning (once per process) until a person issues the job's own (#310). "" when neither is set."""
    if tok := os.getenv(JOB_ENV_VAR, "").strip():
        return tok
    shared = os.getenv("AI_AUDIT_API_TOKEN", "").strip()
    if shared:
        warn_job_fallback()
    return shared


class TokenRefused(Exception):
    """A known agent token that may not act: revoked, expired, or outside its scope."""


class StoreUnreadable(TokenRefused):
    """The token store is there and can't be read, so no agent token is known or accepted."""


@dataclass(frozen=True)
class Grant:
    agent: str
    scope: str
    sha: str = field(default="", compare=False)  # the first SHA_SHOWN hex of the token's sha256, for the action log


def path() -> Path:
    return Path(host_path(os.getenv("AI_AUDIT_AGENT_TOKENS", "").strip() or DEFAULT_PATH))


def digest(token: str) -> str:
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"key": None, "rows": []}


def _parse(p: Path) -> list[dict[str, Any]]:
    """The store's rows. ValueError when the file isn't ``tokens:`` with a list of mappings: read as fewer rows (or
    none), a malformed file would turn auth off (:func:`configured`), and the next edit would write it back without
    the entries it couldn't read. The message names the file and never quotes it."""
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except (yaml.YAMLError, ValueError) as exc:  # not YAML, not UTF-8, or an impossible date
        # `from None`: these errors quote the file, and a traceback would show them
        raise ValueError(f"agent token file {p} can't be read ({type(exc).__name__}); fix it by hand") from None
    if data is None:  # an empty file
        return []
    rows = None
    if isinstance(data, dict) and ("tokens" in data or not data):  # another key alone is a misspelt `tokens:`
        rows = [] if data.get("tokens") is None else data["tokens"]
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ValueError(f"agent token file {p} is malformed: want `tokens:` with a list of mappings; fix it by hand")
    return rows


def _load() -> list[dict[str, Any]]:
    p = path()
    try:
        st = p.stat()
    except FileNotFoundError:
        return []
    except OSError as exc:  # there but unreadable (a directory it can't search): auth stays on, no token passes
        raise StoreUnreadable(f"agent token file unreadable: {exc.__class__.__name__}") from exc
    key = (str(p), st.st_mtime_ns, st.st_size)
    with _cache_lock:
        if _cache["key"] == key:
            return _cache["rows"]
    try:
        rows = _parse(p)
    except (OSError, ValueError) as exc:
        # An unreadable file must not open the API: no agent token is accepted until it is fixed.
        raise StoreUnreadable(f"agent token file unreadable: {exc.__class__.__name__}") from exc
    with _cache_lock:
        _cache.update(key=key, rows=rows)
    return rows


def configured() -> bool:
    """Whether any agent token exists, which turns auth on even with no shared token set."""
    try:
        return bool(_load())
    except TokenRefused:
        return True


def _when(v: Any) -> datetime | None:
    if not v:
        return None
    try:
        t = v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)  # unparseable: treat as already past
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _is_persons(h: str) -> bool:
    """Whether *h* is the digest of a person's own secret: the shared token or, with auth mode on, the auth code, which
    the web app sends as ``X-API-Token`` too. It says only "no agent's token": the caller still checks the credential."""
    from auditor.config import CONFIG_ERRORS, load_ecosystem_config

    held = [os.getenv("AI_AUDIT_API_TOKEN", "")]
    try:
        cfg = load_ecosystem_config()
        if cfg.auth_mode:
            held.append(os.getenv(cfg.auth_code_env or "AI_AUDIT_AUTH_CODE", ""))
    except CONFIG_ERRORS as exc:  # the shared token still counts
        logger.warning("agent tokens: no auth code read, the config is unreadable: %s", type(exc).__name__)
    return any(s.strip() and secrets.compare_digest(h, digest(s)) for s in held)


def resolve(token: str, *, now: datetime | None = None) -> Grant | None:
    """The grant for *token*, None when it is no agent token. Raises TokenRefused when it is one that may not
    act at all (revoked or expired), and StoreUnreadable for any token but a person's (:func:`_is_persons`) when the
    store can't be read: a broken store refuses agents, not the person who has to fix it."""
    if not token or not token.strip():
        return None
    h = digest(token)
    now = now or datetime.now(UTC)
    if now.tzinfo is None:  # a caller clock without a zone is UTC; aware-vs-naive raises in the checks below
        now = now.replace(tzinfo=UTC)
    try:
        rows = _load()
    except StoreUnreadable:
        if _is_persons(h):
            return None
        raise
    for row in rows:
        if not secrets.compare_digest(str(row.get("sha256") or ""), h):
            continue
        if _when(row.get("revoked")):
            raise TokenRefused(f"agent token for {row.get('agent')} was revoked")
        due = _when(row.get("revoke_at"))
        if due and due <= now:  # rotated: its grace period is over
            raise TokenRefused(f"agent token for {row.get('agent')} was rotated out")
        exp = _when(row.get("expires"))
        if exp and exp <= now:
            raise TokenRefused(f"agent token for {row.get('agent')} expired")
        scope = str(row.get("scope") or "")
        if scope not in SCOPES:
            raise TokenRefused(f"agent token for {row.get('agent')} has no valid scope")
        return Grant(agent=str(row.get("agent") or ""), scope=scope, sha=h[:SHA_SHOWN])
    return None


def launched(sha: str) -> bool:
    """Whether the token with this sha256 prefix (:attr:`Grant.sha`) was minted for the unattended sessions this host
    launches (:func:`session_token`). One a person rotated isn't: they hold the replacement."""
    return bool(sha) and any(str(r.get("sha256") or "").startswith(sha) and r.get("note") == SESSION_NOTE
                             and not r.get("rotated_from") for r in _load())


def allows(grant: Grant, method: str, route: str) -> bool:
    if is_job(grant.agent):
        return grant.scope == "work" and (method, route) in JOB_ROUTES
    if grant.scope == "admin":
        return True
    if grant.scope == "work":
        return (method, route) in WORK_ROUTES
    return False


# ── writing the file: the host CLI and the API's admin routes (#512) ─────────

@contextmanager
def _locked() -> Iterator[None]:
    """Hold the store's exclusive lock (``tokens.yaml.lock`` beside it) for one read-modify-write. ``flock`` is
    per open file, so it orders threads of one process as well as the CLI against the API."""
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(p.with_name(p.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing releases the lock


def _save(rows: list[dict[str, Any]]) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write_text(p, yaml.safe_dump({"tokens": rows}, sort_keys=False), mode=0o600)


def _rows_for_edit() -> list[dict[str, Any]]:
    p = path()
    if not p.exists():
        return []
    return [dict(r) for r in _parse(p)]


def _record(action: str, row: dict[str, Any], by: str, **extra: Any) -> None:
    """One token change for the action log: its sha256 prefix and metadata, never the token."""
    from auditor import action_log

    change = {"action": action, "sha": str(row.get("sha256", ""))[:SHA_SHOWN], "agent": row.get("agent"),
              "scope": row.get("scope"), "label": label_of(row) or None, **extra}
    action_log.record_change({k: v for k, v in change.items() if v not in (None, "")}, by=by)


def label_of(row: dict[str, Any]) -> str:
    """The machine a token is for: its ``label``, else ``host=<x>`` in a note written before the field."""
    if lab := str(row.get("label") or "").strip():
        return lab
    m = _LEGACY_HOST_RE.search(str(row.get("note") or ""))
    return m.group(1) if m else ""


def model_of(agent: str) -> str:
    return agent.partition(":")[2]


def _model_key(model: str) -> str:
    """``claude-haiku-5.5`` and ``claude-haiku-5-5`` (the API's form) name one model in the scope policy."""
    return model.strip().lower().replace(".", "-")


# A new or misspelt model id gets no more than this: ``admin`` takes its own line in tokens.max_scope_by_model
UNLISTED_MODEL_SCOPE = "work"


# The agents' tools the issue form offers: a listed model's, and those with none listed
FORM_TOOLS = frozenset({"claude-code", "cursor", "codex", *(aid.partition(":")[0] for _, aid, _ in LISTED_MODELS)})


def agent_tools() -> frozenset[str]:
    """The tools agents run in (:data:`FORM_TOOLS` and the fix loop). An id that is only one of these is an agent's,
    whichever model it runs, never a person's."""
    from auditor.providers import OUTSIDE_TOOL

    return FORM_TOOLS | {OUTSIDE_TOOL}


def _capped_model(agent: str) -> str:
    """The key *agent*'s cap is looked up by, "" for an id with no cap: its model, or the tool of an id that names
    none, when that is a model id given where the tool goes (``claude-opus-5.5``) or an agent's tool
    (:func:`agent_tools`)."""
    from auditor.providers import model_vendor_of
    from auditor.trailers import canonical_model

    if is_job(agent):
        return ""
    if model := _model_key(model_of(agent)):
        return model
    tool = canonical_model(agent.partition(":")[0].strip().lower())
    # a priced model may be one whose maker providers.py has no name for (glm-5.3)
    capped = tool in agent_tools() or model_vendor_of(tool) or tool in {canonical_model(m) for m in REGISTRY.prices}
    return _model_key(tool) if capped else ""


def max_scope(agent: str) -> str:
    """The highest scope ``tokens.max_scope_by_model`` (config/limits.yaml) lets *agent*'s model hold: for a model it
    doesn't list, :data:`UNLISTED_MODEL_SCOPE`. An agent's tool with no model (``claude-code``) gets no more than that
    even with a line of its own there: the line would cover every model run in it. Any other id that names no model
    (a person, the host's jobs, which :func:`add` keeps to ``work``) has no cap here."""
    from auditor import limits

    policy = {_model_key(m): s for m, s in limits.max_scope_by_model().items()}
    model = _capped_model(agent)
    if not model:
        return SCOPES[-1]
    cap = policy.get(model, UNLISTED_MODEL_SCOPE)
    return min(cap, UNLISTED_MODEL_SCOPE, key=SCOPES.index) if model in agent_tools() else cap


def check_scope(agent: str, scope: str) -> None:
    """ValueError when *scope* is above what the policy lets *agent*'s model hold."""
    cap = max_scope(agent)
    if SCOPES.index(scope) > SCOPES.index(cap):
        why = ("an agent's tool with no model: name the model too" if _capped_model(agent) in agent_tools()
               else "tokens.max_scope_by_model in config/limits.yaml")
        raise ValueError(f"{agent} may hold at most {cap!r} ({why}), not {scope!r}")


def unlisted(agent: str) -> bool:
    """Whether *agent* is no model in ``LISTED_MODELS``: it may not work packs."""
    from auditor.trailers import parse_agent

    return (parse_agent(agent) or agent) not in {aid for _, aid, _ in LISTED_MODELS}


def check_listed(agent: str, scope: str) -> None:
    """ValueError when a person asks for a ``work`` token for an unlisted model (#933): both places one is issued (the
    CLI, the API route) call it. The sessions this host launches get theirs from :func:`session_token`, whose ids
    (``fix-loop:<model>``) the host's own config names, so they are not on the list and not refused. An id that can't
    be one is left to :func:`add`, which says so."""
    from auditor.trailers import parse_agent

    if scope == "work" and parse_agent(agent) and unlisted(agent) and not is_job(agent):
        raise ValueError(f"{agent} is not a listed model (LISTED_MODELS), and only those may work packs: "
                         f"{', '.join(aid for _, aid, _ in LISTED_MODELS)}. To list a model, add it to listed_models "
                         "in config/models.yaml by a PR")


def _new_row(aid: str, scope: str, *, expires_days: float | None, label: str, note: str,
             now: datetime) -> tuple[str, dict[str, Any]]:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    row: dict[str, Any] = {"sha256": digest(token), "agent": aid, "scope": scope,
                           "created": now.isoformat(timespec="seconds")}
    if expires_days:
        row["expires"] = (now + timedelta(days=expires_days)).isoformat(timespec="seconds")
    if label:
        row["label"] = label
    if note:
        row["note"] = note
    return token, row


def _check_label(label: str) -> str:
    label = (label or "").strip()
    if label and not LABEL_RE.match(label):
        raise ValueError(f"label {label!r}: want a host name (letters, digits, . _ -, up to 64)")
    return label


def add(agent: str, scope: str, *, expires_days: float | None = None, note: str = "", label: str = "",
        now: datetime | None = None, by: str = "cli") -> str:
    """Make a token for *agent* and return it: the only time it is ever shown. The file keeps its hash.
    Refuses (ValueError) a bad agent id, scope or label, or a scope above the model's policy."""
    from auditor.trailers import parse_agent

    aid = parse_agent(agent)
    if not aid:
        raise ValueError(f"not an agent id: {agent!r}; want <tool>[:<model>], e.g. claude-code:claude-opus-5.5")
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {', '.join(SCOPES)}")
    if expires_days is not None and (not math.isfinite(expires_days) or not 0 < expires_days <= MAX_EXPIRES_DAYS):
        raise ValueError(f"expires_days must be more than 0 and at most {MAX_EXPIRES_DAYS:g}")
    check_scope(aid, scope)
    if is_job(aid) and scope != "work":
        raise ValueError(f"{JOB_AGENT} (the host's jobs) is issued at work scope only; it may call only "
                         f"{', '.join(f'{m} {r}' for m, r in sorted(JOB_ROUTES))}")
    token, row = _new_row(aid, scope, expires_days=expires_days, label=_check_label(label), note=note,
                          now=now or datetime.now(UTC))
    with _locked():
        _save([*_rows_for_edit(), row])
    _record("issue", row, by)
    return token


def _live(row: dict[str, Any], now: datetime) -> bool:
    """Not revoked, and not rotated out (a rotated token in its grace period is live)."""
    due = _when(row.get("revoke_at"))
    return not _when(row.get("revoked")) and not (due and due <= now)


def revoke_matching(*, agent: str = "", sha_prefix: str = "", label: str = "", now: datetime | None = None,
                    by: str = "cli") -> list[str]:
    """Revoke every live token matching all the filters given (an agent, a label, a sha256 prefix of at least 8),
    a rotated one still in its grace period included. Returns the revoked tokens' sha256 prefixes."""
    sha_prefix = sha_prefix.strip().lower()
    agent = (agent or "").strip()  # a blank agent is no filter: refused below, never "every agent"
    if label and not label.strip():
        # a blank label given is refused, not read as "no label": with an agent it would revoke every token of that agent
        raise ValueError("a blank label is no filter: name an agent, a label, or at least 8 characters of a token's "
                         "sha256 (from `list`)")
    label = (label or "").strip()  # a padded label matches its trimmed value
    if not (agent or label or sha_prefix):
        raise ValueError("name an agent, a label, or at least 8 characters of a token's sha256 (from `list`)")
    if sha_prefix and len(sha_prefix) < 8:
        raise ValueError("a sha256 prefix needs at least 8 characters (from `list`)")
    from auditor.trailers import parse_agent

    now = now or datetime.now(UTC)
    stamp = now.isoformat(timespec="seconds")
    # agent ids compare canonically (trailers.parse_agent): claude-opus-5-5 and claude-opus-5.5 are one agent
    want = (parse_agent(agent) or agent) if agent else ""
    done: list[dict[str, Any]] = []
    with _locked():
        rows = _rows_for_edit()
        for r in rows:
            if not _live(r, now):
                continue
            stored = str(r.get("agent") or "")
            if want and (parse_agent(stored) or stored) != want:
                continue
            if label and label_of(r) != label:
                continue
            if sha_prefix and not str(r.get("sha256", "")).startswith(sha_prefix):
                continue
            r["revoked"] = stamp
            done.append(r)
        if done:
            _save(rows)
    for r in done:
        _record("revoke", r, by)
    return [str(r.get("sha256", ""))[:SHA_SHOWN] for r in done]


def revoke(*, agent: str = "", sha_prefix: str = "", label: str = "", now: datetime | None = None,
           by: str = "cli") -> int:
    """Revoke every live token matching the filters given (:func:`revoke_matching`). Returns how many."""
    return len(revoke_matching(agent=agent, sha_prefix=sha_prefix, label=label, now=now, by=by))


def rotate(sha_prefix: str, *, grace_hours: float | None = None, now: datetime | None = None,
           by: str = "cli") -> tuple[str, dict[str, Any]]:
    """Issue a replacement for the one live token whose sha256 starts with *sha_prefix*: the same agent, scope,
    label and note, expiring after as many days as the old one ran for. The old token is revoked *grace_hours*
    from now (default ``tokens.rotate_grace_hours``), so the machine has time to take the new one. Returns the new
    token (shown once) and a summary without it."""
    from auditor import limits

    sha_prefix = sha_prefix.strip().lower()
    if len(sha_prefix) < 8:
        raise ValueError("a sha256 prefix needs at least 8 characters (from `list`)")
    grace = limits.number("tokens.rotate_grace_hours") if grace_hours is None else float(grace_hours)
    if not math.isfinite(grace):
        raise ValueError("grace_hours must be a finite number")
    if grace < 0:
        raise ValueError("grace_hours can't be negative")
    now = now or datetime.now(UTC)
    with _locked():
        rows = _rows_for_edit()
        hits = [r for r in rows if _live(r, now) and str(r.get("sha256", "")).startswith(sha_prefix)]
        if len(hits) != 1:
            raise ValueError(f"{len(hits)} live tokens start with {sha_prefix}: name exactly one")
        old = hits[0]
        # one already rotated is in its grace period: rotating it again would push its cut-off out and leave a
        # third token live.
        if old.get("revoke_at"):
            raise ValueError(f"{sha_prefix} was rotated already (to {old.get('rotated_to') or 'another token'}): "
                             "rotate that one, or revoke this one now")
        check_scope(str(old.get("agent") or ""), str(old.get("scope") or ""))
        days = None
        created, expires = _when(old.get("created")), _when(old.get("expires"))
        if expires:
            ran_for = (expires - created).total_seconds() / 86400 if created else 0.0
            days = ran_for if ran_for > 0 else 30.0
        token, row = _new_row(str(old.get("agent") or ""), str(old.get("scope") or ""), expires_days=days,
                              label=label_of(old), note=str(old.get("note") or ""), now=now)
        row["rotated_from"] = str(old.get("sha256", ""))[:SHA_SHOWN]
        old["revoke_at"] = (now + timedelta(hours=grace)).isoformat(timespec="seconds")
        old["rotated_to"] = row["sha256"][:SHA_SHOWN]
        _save([*rows, row])
    summary = {"sha256": row["sha256"][:SHA_SHOWN], "agent": row["agent"], "scope": row["scope"],
               "label": label_of(row), "expires": row.get("expires"),
               "old_sha256": row["rotated_from"], "old_revoked_at": old["revoke_at"]}
    _record("rotate", row, by, **{"from": row["rotated_from"], "old_revoked_at": old["revoke_at"]})
    return token, summary


def listing(*, now: datetime | None = None) -> list[dict[str, Any]]:
    """Every token without anything that could be used: agent, scope, label, dates and a hash prefix. Creates the
    file's directory, so compose's bind mount of it isn't made by docker as root."""
    path().parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    now = now or datetime.now(UTC)
    out = []
    for r in _rows_for_edit():
        row = {"sha256": str(r.get("sha256", ""))[:SHA_SHOWN], **{k: r.get(k) for k in
               ("agent", "scope", "created", "expires", "revoked", "revoke_at", "note", "rotated_from", "rotated_to")
               if r.get(k)}}
        if lab := label_of(r):
            row["label"] = lab
        due = _when(r.get("revoke_at"))
        if due and due > now and not r.get("revoked"):
            row["revoke_pending"] = True  # rotated: still accepted until revoke_at
        out.append(row)
    return out


def unlisted_holders(now: datetime | None = None) -> list[tuple[str, str]]:
    """(agent, sha256 prefix) of each work token a person gave an unlisted agent that still works: issued before
    :func:`check_listed`, or its model has left the list since. Revoking one is a person's call. A host session's token
    (SESSION_NOTE) isn't one, unless a person rotated it: the replacement keeps the note, and the person holds it."""
    now = now or datetime.now(UTC)
    return sorted((str(r.get("agent")), str(r.get("sha256", ""))[:SHA_SHOWN]) for r in _rows_for_edit()
                  if r.get("scope") == "work" and _live(r, now) and not ((exp := _when(r.get("expires"))) and exp <= now)
                  and (r.get("note") != SESSION_NOTE or r.get("rotated_from")) and unlisted(str(r.get("agent")))
                  and not is_job(str(r.get("agent"))))


JOB_ENV_FILE = "this checkout's .env (chmod 600), never the Argus suite file"  # where the job token goes (#310)


def suite_file(agent: str) -> str:
    """Where a person keeps *agent*'s token: the Argus suite file, or for the host's jobs the checkout's .env."""
    return JOB_ENV_FILE if is_job(agent) else SUITE_FILE


def suite_var(agent: str, scope: str) -> str:
    """The variable a machine keeps this token in: ``AI_AUDIT_JOB_TOKEN`` for the host's jobs (:func:`job_token`
    reads it), else the Argus suite file variable a machine keeps this token in: ``AUDIT_WORK_<MODEL>`` (OPUS, SONNET, HAIKU, FABLE)
    for a Claude Code work token, ``AUDIT_<SCOPE>_<TOOL>_<MODEL>`` otherwise: LISTED_MODELS names the lines agents
    read (SUITE_TOKEN_STEP)."""
    if is_job(agent):
        return JOB_ENV_VAR
    tool, _, model = agent.partition(":")
    if tool == "claude-code" and scope == "work":
        from auditor.trailers import parse_agent

        own = parse_agent(agent) or agent  # claude-sonnet-5-6 and claude-sonnet-5.6 are one agent
        for _, aid, var in LISTED_MODELS:  # a listed model's own line first: two Opus versions hold two lines
            if aid == own:
                return var
        for _, aid, var in LISTED_MODELS:
            # an unlisted model falls to its family's line (OPUS), never a version's (OPUS_5_6, whose last word "6"
            # is in every model id with a 6 in it)
            family = var.removeprefix("AUDIT_WORK_").lower()
            if aid.startswith("claude-code:") and family.isalpha() and family in model:
                return var
    words = [scope, tool, model] if model else [scope, tool]
    return "AUDIT_" + re.sub(r"[^A-Z0-9]+", "_", "_".join(words).upper()).strip("_")


def model_choices() -> list[str]:
    """Models to offer when issuing: the listed models (LISTED_MODELS, the only ones a work token is issued for), the
    priced models (the pack-loop tiers among them), as agent ids name them (``claude-opus-5-5`` →
    ``claude-opus-5.5``), and every model the store already holds."""
    from auditor.spend_ledger import PRICES
    from auditor.trailers import canonical_model

    held = {canonical_model(model_of(str(r.get("agent") or ""))) for r in _rows_for_edit()
            if not is_job(str(r.get("agent") or ""))}  # the host's jobs are no model
    return sorted({model_of(aid) for _, aid, _ in LISTED_MODELS} | {canonical_model(m) for m in PRICES}
                  | {m for m in held if m})


# ── tokens for the agent sessions this host launches (the pack loop) ────────

def session_store_path() -> Path:
    return Path(host_path(os.getenv("AI_AUDIT_AGENT_SESSION_TOKENS", "").strip() or SESSION_STORE_PATH))


def _session_store() -> dict[str, str]:
    p = session_store_path()
    if not p.exists():
        return {}
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return {str(k): str(v) for k, v in (data.get("sessions") or {}).items() if v}


def session_secrets() -> list[str]:
    """Every session token this host holds, so a kept transcript can have them removed by value."""
    return [str(v) for v in _session_store().values() if v]


def session_token(agent: str, *, now: datetime | None = None) -> str:
    """A ``work`` token for the sessions this host launches as *agent*: the stored one while it stays live for a
    day more, else a fresh one (the old one revoked), kept 0600 in the session store. Raises ValueError for a
    bad agent id, OSError or yaml.YAMLError when a store can't be read or written."""
    from auditor.trailers import parse_agent

    aid = parse_agent(agent)
    if not aid:
        raise ValueError(f"not an agent id: {agent!r}")
    now = now or datetime.now(UTC)
    store = _session_store()
    old = store.get(aid, "")
    if old:
        try:
            grant = resolve(old, now=now + timedelta(days=1))
        except TokenRefused:
            grant = None
        if grant is not None and grant.agent == aid and grant.scope == "work":
            return old
        revoke(sha_prefix=digest(old), now=now, by="pack-loop")  # a no-op when it is already revoked or gone
    token = add(aid, "work", expires_days=SESSION_EXPIRES_DAYS, now=now, by="pack-loop",
                note=SESSION_NOTE)
    store[aid] = token
    p = session_store_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write_text(p, yaml.safe_dump({"sessions": store}, sort_keys=True), mode=0o600)
    except OSError:  # not stored, so nobody would use it or know to revoke it
        revoke(sha_prefix=digest(token), now=now, by="pack-loop")
        raise
    return token


# ── the token page's report (#512) ──────────────────────────────────────────

def last_used(rows: list[dict[str, Any]], actions: list[dict[str, Any]]) -> dict[str, str]:
    """``{sha256 prefix: when it last made a write request}`` from the action log's ``token_sha`` (#512). A line
    logged before that field names only the agent; it counts for each token the agent held then (issued before
    it), so a token in use before the field isn't reported as never used. Such lines stop with the upgrade."""
    by_sha: dict[str, str] = {}
    legacy: dict[str, list[str]] = {}
    for a in actions:
        if a.get("method") == "CLI":
            continue
        at = str(a.get("at") or "")
        if sha := str(a.get("token_sha") or ""):
            by_sha[sha] = max(by_sha.get(sha, ""), at)
        elif str(a.get("caller") or "").startswith("agent:"):
            legacy.setdefault(str(a["caller"]).removeprefix("agent:"), []).append(at)
    out = {}
    for r in rows:
        sha, agent = str(r.get("sha256") or "")[:SHA_SHOWN], str(r.get("agent") or "")
        when = by_sha.get(sha, "")
        created = _when(r.get("created"))
        for at in legacy.get(agent, ()):
            t = _when(at)
            if t and (created is None or t >= created):
                when = max(when, at)
        if when:
            out[sha] = when
    return out


def report(output_dir: str | Path | None = None, *, model: str = "", scope: str = "", label: str = "",
           agent: str = "", now: datetime | None = None) -> dict[str, Any]:
    """Every token (:func:`listing`) with its tool, model, last use and state, filtered by model, scope, label
    and agent; and what the issue form offers. Never a token."""
    from auditor import action_log, limits

    now = now or datetime.now(UTC)
    rows = listing(now=now)
    used = last_used(rows, action_log.read(output_dir, tail_bytes=128 << 20))
    out = []
    for r in rows:
        tool, _, mdl = str(r.get("agent") or "").partition(":")
        exp, due = _when(r.get("expires")), _when(r.get("revoke_at"))
        state = ("revoked" if r.get("revoked") or (due and due <= now) else "expired" if exp and exp <= now
                 else "rotating" if r.get("revoke_pending") else "live")
        out.append({**r, "tool": tool, "model": mdl, "last_used": used.get(r["sha256"]), "state": state})
    want = [(k, v) for k, v in (("model", model), ("scope", scope), ("label", label), ("agent", agent)) if v]
    shown = [r for r in out if all(str(r.get(k) or "") == v for k, v in want)]
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "tokens": shown,
        "total": len(out),
        "facets": {k: sorted({str(r.get(k)) for r in out if r.get(k)}) for k in ("model", "scope", "label", "agent")},
        "issue": {"tools": sorted({*FORM_TOOLS, *(r["tool"] for r in out if r["tool"] and not is_job(str(r.get("agent"))))}),
                  "models": model_choices(), "scopes": list(SCOPES),
                  "max_scope_by_model": limits.max_scope_by_model(),
                  "rotate_grace_hours": limits.number("tokens.rotate_grace_hours")},
        "store": str(path()),
    }
