"""What it takes to replay an agent session later: its whole conversation, the prompt version and the code it ran on.

The run logs (``pack_loop/<date>.jsonl``) and the fix loop's traces hold facts only: counts, sizes, costs. A failed
session can't be rerun or turned into an eval from those. This keeps the conversation itself, one gzip file per
session, in ``<output>/pack_loop/transcripts/``:

- ``<session>.jsonl.gz``: a Claude Code session's transcript, line by line, then its subagents' (their rows carry an
  ``agentId``). A boxed session's is copied out before its box is removed; a host session's before Claude Code's own
  cleanup deletes it (30 days by default).
- ``<session>.json.gz``: a fix-loop session's messages as sent, its tools and its request settings.

**Local only.** They quote the scanned repos' code, so they are mode 0600 under the gitignored ``reports/`` and no
route serves them. Every string is screened for credentials first (``auditor/secret_screen.py``), the model's thinking
included, and this host's own keys and session tokens are removed by value, and any audit agent token by its shape.
What can't be screened isn't kept.

**Never in the way.** A session is paid for and its PR may be open: a failure here is logged and returns "", and
nothing that resolves, gates or merges reads these files.
"""
from __future__ import annotations

import functools
import gzip
import hashlib
import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from argus_cortex.fs import PathRefused, safe_join, safe_name, write_atomic

from auditor import agent_tokens, secret_screen
from auditor.providers import PROVIDERS

logger = logging.getLogger(__name__)

ARCHIVE_DIR = "transcripts"  # under <output>/pack_loop
MAX_BYTES = 64_000_000       # a transcript past this isn't kept: the session wrote it, so its size is not ours
MAX_STRING = 200_000         # a longer string (an image) is replaced by a note: the longest in 280 sessions was 44,000
SCREEN_S = 120.0             # the screen's time for one conversation: some patterns are quadratic in a string's length
SHA_SHOWN = 12
OWN_SECRET = "<secret:own-key>"
_SECRET_VAR = re.compile(r"(?:TOKEN|SECRET|KEY|PASSWORD)$")  # a variable a session inherits and could have printed
# an audit agent token (agent_tokens.add), whoever's: the suite file holds other agents' too
_AGENT_TOKEN = re.compile(rf"{re.escape(agent_tokens.TOKEN_PREFIX)}[A-Za-z0-9_-]{{43}}")
_ROOT = Path(__file__).resolve().parent.parent


def prompt_sha(*parts: str) -> str:
    """The version of a prompt: a short hash of its template (and tools), the same for every pack it is used on."""
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:SHA_SHOWN]


@functools.lru_cache(maxsize=1)
def harness_commit() -> str:
    """The commit this process's code came from, with ``+dirty`` when tracked files differ from it; "" when there is
    no git here. Read once: the checkout can move to another commit under a process that is already running."""
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(_ROOT), *args], check=True, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=30).stdout.strip()
    try:
        return git("rev-parse", "HEAD")[:SHA_SHOWN] + ("+dirty" if git("status", "--porcelain", "-uno") else "")
    except (subprocess.SubprocessError, OSError):
        return ""


def _url_passwords(value: str) -> set[str]:
    """The password in a URL-valued variable (``DATABASE_URL``), as written and decoded: printed on its own it has no
    shape to screen. A stand-in (the user's own name, ``postgres``) isn't one: removing it would eat ordinary words."""
    try:
        url = urlsplit(value.strip())
        password = url.password or ""
    except ValueError:
        return set()
    if not url.scheme or password.lower() in {"", "password", "postgres", (url.username or "").lower()}:
        return set()
    return {password, unquote(password)}


def _own_secrets() -> list[str]:
    """The values a session on this host could have seen: the audit tokens, the providers' keys, every other
    variable named as a credential and the passwords in URL variables (a session inherits them:
    ``pack_loop.session_env``). Longest first, so one that contains another is replaced whole."""
    names = {*(n for n in os.environ if _SECRET_VAR.search(n)), *agent_tokens.SHARED_SECRET_VARS, agent_tokens.ENV_VAR,
             *(v for p in PROVIDERS for v in (p.key_env, p.own_env) if v)}
    values = {os.environ.get(n, "").strip() for n in names} | set(agent_tokens.session_secrets())
    values.update(*(_url_passwords(v) for v in os.environ.values()))
    # Keep every non-empty credential: a short password or PIN is still a secret the archive must scrub.
    return sorted((v for v in values if v), key=len, reverse=True)


def _replace_secret(text: str, secret: str) -> str:
    """Replace *secret* in *text*. Values shorter than 8 characters match only as a whole token, so a
    short password does not rewrite ordinary words that happen to contain it."""
    repl = OWN_SECRET + "\n" * secret.count("\n")
    if len(secret) >= 8:
        return text.replace(secret, repl)
    return re.sub(rf"(?<![A-Za-z0-9_]){re.escape(secret)}(?![A-Za-z0-9_])", repl, text)


def _scrub(value: Any, own: list[str], until: float) -> Any:
    """*value* with every string screened, dict keys and the model's thinking included (unlike
    ``secret_screen.screen_request``, whose result must stay valid to send). TimeoutError once ``time.monotonic()``
    passes *until*: a boxed session wrote the text, and it must not hold the loop."""
    if isinstance(value, str):
        if time.monotonic() > until:
            raise TimeoutError("the credential screen took too long")
        if len(value) > MAX_STRING:
            return f"<not kept: a string of {len(value)} characters>"
        for secret in own:
            value = _replace_secret(value, secret)
        value = _AGENT_TOKEN.sub(OWN_SECRET, value)
        return secret_screen.screen_text(value, cache=False).text
    if isinstance(value, list):
        if len(value) > 1 and all(isinstance(v, str) for v in value):
            return _scrub_lines(value, own, until)
        return [_scrub(v, own, until) for v in value]
    if isinstance(value, dict):
        return {_scrub(k, own, until): _scrub(v, own, until) for k, v in value.items()}
    return value


def _scrub_lines(value: list[str], own: list[str], until: float) -> list[str]:
    """A list of strings screened as one text, then cut back to its items. An edit's diff in a transcript is a list
    of lines: a private key split over them is only a key when they are read together. The screen keeps the line
    count; a text it dropped whole (too long) comes back as its one note."""
    if not value:
        return []
    lines = _scrub("\n".join(value), own, until).split("\n")
    out, pos = [], 0
    for v in value:
        n = v.count("\n") + 1
        out.append("\n".join(lines[pos:pos + n]))
        pos += n
    return out if pos == len(lines) else lines


def _write(output_dir: str | Path, session: str, suffix: str, lines: Iterable[str]) -> str:
    name = f"{safe_name(session, label='session')}{suffix}"
    path = Path(output_dir) / "pack_loop" / ARCHIVE_DIR / name
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_atomic(path, gzip.compress("".join(f"{ln}\n" for ln in lines).encode("utf-8")), mode=0o600)
    return name


def _subagents(path: Path) -> list[Path]:
    """The transcripts of the subagents the session at *path* started (``<session>/subagents/``). A boxed session
    wrote that dir: one that resolves outside it (a symlink) is someone else's file, never read."""
    parent = path.parent.resolve()
    try:
        session = safe_name(path.stem, label="session")
        session_dir = safe_join(parent, session, label="session dir")
        base = safe_join(session_dir, "subagents", label="subagents dir")
    except PathRefused:
        return []
    if session_dir != parent / session or base != session_dir / "subagents":  # a symlink, even to a sibling
        return []
    return [p for p in sorted(base.glob("agent-*.jsonl")) if p.resolve() == p and p.is_file()]


def save_transcript(output_dir: str | Path | None, path: Path | None) -> str:
    """Keep the Claude Code transcript at *path* and its subagents', named by its session; the archive's file name, or
    "" when there is none to keep. A line that isn't JSON (a transcript cut mid-write) is screened as text and kept."""
    if path is None or output_dir is None:
        return ""
    try:
        raw = b""
        total = 0
        for part in (path, *_subagents(path)):
            with part.open("rb") as fh:
                chunk = fh.read(MAX_BYTES + 1 - total)
            total += len(chunk)
            if total > MAX_BYTES:
                break
            raw += chunk + b"\n"
        if total > MAX_BYTES:
            logger.warning("session archive: %s is over %d bytes, not kept", path.name, MAX_BYTES)
            return ""
        own, until = _own_secrets(), time.monotonic() + SCREEN_S
        out = []
        for line in raw.decode("utf-8", "replace").split("\n"):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                row = line
            out.append(json.dumps(_scrub(row, own, until), ensure_ascii=False))
        return _write(output_dir, path.stem, ".jsonl.gz", out)
    except Exception:
        logger.exception("session archive: couldn't keep the transcript %s", path.name)
        return ""


def save_chat(output_dir: str | Path | None, session: str, record: dict[str, Any]) -> str:
    """Keep a fix-loop session's conversation (*record*: its messages, tools and settings); the file name, or ""."""
    if output_dir is None:
        return ""
    try:
        kept = _scrub(record, _own_secrets(), time.monotonic() + SCREEN_S)
        return _write(output_dir, session, ".json.gz", [json.dumps(kept, ensure_ascii=False)])
    except Exception:
        logger.exception("session archive: couldn't keep the conversation of %r", session)
        return ""
