"""Keep every pack-loop Claude Code session's transcript.

A run's log line says what a session cost and how it ended; only its transcript says what it did. Claude Code deletes
its own after about 30 days, and an agent box's goes with the box the moment its PR is found. So each transcript, and
those of the subagents it started, is copied to ``<output>/pack_loop/transcripts/<session id>[.<agent>].jsonl.gz``
when the session ends (``pack_loop.work_one``, ``fix_pr``), and :func:`catch_up`, at a loop's start and before old
boxes are swept, copies what an interrupted run left behind. The fix loop (outside models) writes its own traces.

A transcript holds whatever the session read or printed, so every line is screened (:mod:`auditor.secret_screen`,
plus this server's own tokens) before it is written, and the file is 0600. With no screen, nothing is written.
A boxed session wrote its own state dir: a file there is read only when it is a regular file inside that dir, and at
most :data:`MAX_BYTES` of it.
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import re
import stat
import tempfile
import time
from pathlib import Path

from auditor import agent_box, secret_screen
from auditor.agent_tokens import TOKEN_PREFIX
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

TRANSCRIPTS_DIR = "pack_loop/transcripts"
MAX_BYTES = 64 * 1024 * 1024  # of one transcript; the largest of the first 224 is far below it
MAX_SUBAGENTS = 200
_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_SUBAGENT = re.compile(r"agent-[A-Za-z0-9_-]{1,64}")
# what the screen's vendor patterns don't know: this server's agent tokens, and GitHub App tokens of any length
_OWN_TOKENS = re.compile(rf"(?:{re.escape(TOKEN_PREFIX)}|gh[opsur]_)[A-Za-z0-9_.-]{{20,}}")


def archived(output_dir: str | Path, session_id: str) -> Path:
    if not _ID.fullmatch(session_id):
        raise ValueError(f"not a session id: {session_id[:80]!r}")
    return Path(output_dir) / TRANSCRIPTS_DIR / f"{session_id}.jsonl.gz"


def _read(path: Path, base: Path | None) -> str | None:
    """*path*'s text (its first :data:`MAX_BYTES`), or None when it isn't a regular file, inside *base* if given."""
    if base is not None and not path.resolve().is_relative_to(base.resolve()):
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)  # a FIFO must not hang the loop
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = fh.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        logger.warning("transcripts: %s is over %d bytes: its end is cut", path, MAX_BYTES)
        data = data[:MAX_BYTES]
    return data.decode("utf-8", errors="replace")


def _screened(text: str) -> str:
    out = [_OWN_TOKENS.sub("<secret:agent-token>", secret_screen.screen_text(line, cache=False).text)
           for line in text.split("\n")]
    return "\n".join(out)


def _write(dest: Path, text: str) -> None:
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".", suffix=".tmp")  # 0600, kept through the rename
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(gzip.compress(text.encode("utf-8", errors="replace"), mtime=0))
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def keep(path: Path | None, output_dir: str | Path | None, session_id: str, *, base: Path | None = None) -> bool:
    """Copy the transcript at *path* and its subagents'. True when the session's own was written. Never raises: a
    lost transcript must not cost a session's result. *base*: the dir a boxed session's files must be inside."""
    if path is None or output_dir is None or not session_id:
        return False
    try:
        dest = archived(output_dir, session_id)
        # subagents first: the session's own file is what says the copy is complete (:func:`catch_up`)
        for sub in sorted((path.parent / session_id / "subagents").glob("*.jsonl"))[:MAX_SUBAGENTS]:
            if _SUBAGENT.fullmatch(sub.stem):
                try:
                    if (text := _read(sub, base)) is not None:
                        _write(dest.with_name(f"{session_id}.{sub.stem}.jsonl.gz"), _screened(text))
                except OSError as exc:
                    logger.warning("transcripts: couldn't keep %s: %s", sub, exc)
        text = _read(path, base)
        if text is None:
            return False
        _write(dest, _screened(text))
        return True
    except (OSError, ValueError, secret_screen.ScreenUnavailable) as exc:
        logger.warning("transcripts: couldn't keep session %s: %s", session_id, exc)
        return False


def _logged_sessions(output_dir: Path) -> set[str]:
    ids = set()
    for f in sorted((output_dir / "pack_loop").glob("*.jsonl")):
        for line in read_text_lenient(f).splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            sid = row.get("session_id") if isinstance(row, dict) else None
            if isinstance(sid, str) and _ID.fullmatch(sid):
                ids.add(sid)
    return ids


def catch_up(output_dir: str | Path, *, home: Path | None = None, boxes: Path | None = None,
             now: float | None = None) -> int:
    """Copy each transcript not copied yet: the logged sessions' under ``~/.claude/projects``, and every one in an
    agent box no session is using (kept, or older than any session can run). How many were written. Never raises."""
    out, now, n = Path(output_dir), time.time() if now is None else now, 0
    try:
        found: list[tuple[Path, Path | None]] = []
        logged = _logged_sessions(out)
        for p in ((home or Path.home()) / ".claude" / "projects").glob("*/*.jsonl"):
            if p.stem in logged:
                found.append((p, None))
        root = boxes if boxes is not None else agent_box.load_config().root_path
        for d in sorted(root.iterdir()) if root.is_dir() else []:
            if d.is_symlink() or not d.is_dir():
                continue
            if (d / agent_box.KEPT).is_file() or now - d.stat().st_mtime > agent_box.SWEEP_AGE_S:
                found += [(p, d / "state") for p in (d / "state" / "projects").glob("*/*.jsonl")]
        for p, base in found:
            if _ID.fullmatch(p.stem) and not archived(out, p.stem).exists():
                n += keep(p, out, p.stem, base=base)
    except Exception:  # bookkeeping at a loop's start: it must never stop the night
        logger.exception("transcripts: the catch-up stopped")
    return n
