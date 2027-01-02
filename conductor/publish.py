"""Atomic LATEST.json / LATEST.md publish for mithrandir."""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from auditor.fsutil import atomic_write_text
from conductor.schemas import MithrandirStatus, validate_status_dict

logger = logging.getLogger(__name__)

_WORD_RE = re.compile(r"\b[\w']+\b")
_URL_RE = re.compile(r"https?://\S+")
_SEG = r"[A-Za-z0-9._-]+"
# A path starts a token: absolute (/a/b, ~/a/b, ./a/b) or a relative path whose
# last segment carries a file extension (src/pkg/mod.py). Windows paths too.
_PATH_RE = re.compile(
    rf"(?<![\w/~.])(?:~|\.{{1,2}})?(?:/{_SEG}){{2,}}"
    rf"|(?<![\w/~.]){_SEG}(?:/{_SEG}){{1,}}/[A-Za-z0-9_-]*\.[A-Za-z0-9]{{1,6}}\b"
    r"|[A-Za-z]:\\[^\s]+"
)


PUBLIC_BASE_URL_ENV = "AI_AUDIT_PUBLIC_BASE_URL"
_warned_unset = False
_warned_plain = False


def agent_api_base() -> str:
    """The API base for text an agent runs: the configured public base, else ``$AI_AUDIT_PUBLIC_BASE_URL`` for the
    reader's own shell to fill in (so a curl double-quotes its URL). Never the request's Host: these routes take no
    auth, and that header is the caller's."""
    return public_base_url() or f"${PUBLIC_BASE_URL_ENV}"


def public_base_url() -> str:
    """The audit API's public base from ``AI_AUDIT_PUBLIC_BASE_URL``, or ``""`` when it is unset.

    There is no built-in host. Unset, links come out relative to the API (``/audit/packs/<id>``,
    ``/reports/mithrandir/LATEST.json``), which still resolve on the API's own pages; callers that must reach the
    API over the network (revalidation) refuse to run without it. Logged once per process.
    """
    global _warned_unset, _warned_plain
    base = os.getenv(PUBLIC_BASE_URL_ENV, "").strip().rstrip("/")
    if not base and not _warned_unset:
        _warned_unset = True
        logger.warning("%s is unset: links are relative to the audit API", PUBLIC_BASE_URL_ENV)
    if base and not _warned_plain and plaintext_remote(base):
        _warned_plain = True
        logger.warning("%s is plain http to a non-loopback host: agents following these links send their "
                       "X-API-Token unencrypted. Use the https name.", PUBLIC_BASE_URL_ENV)
    return base


def plaintext_remote(url: str) -> bool:
    """``url`` is ``http://`` to a host other than this machine: a token sent there crosses the network in clear."""
    parts = urlsplit(url)
    return parts.scheme == "http" and (parts.hostname or "") not in {"localhost", "127.0.0.1", "::1"}


def mithrandir_dir(output_dir: str | Path = "reports") -> Path:
    return Path(output_dir) / "mithrandir"


def latest_urls(base: str | None = None) -> tuple[str, str]:
    root = (base or public_base_url()).rstrip("/")
    return (
        f"{root}/reports/mithrandir/LATEST.json",
        f"{root}/reports/mithrandir/LATEST.md",
    )


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, text)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    _atomic_write_text(path, payload)


def _exclusive_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        handle.write(text)


def _exclusive_write_json(path: Path, data: dict[str, Any]) -> None:
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    _exclusive_write_text(path, payload)


def count_words(text: str) -> int:
    return len(_WORD_RE.findall(text or ""))


def spoken_paths(text: str) -> str:
    """*text* with each path :func:`md_passes_tts_rules` refuses cut to its last name, so it can be read out."""
    return _PATH_RE.sub(lambda m: re.split(r"[\\/]", m[0])[-1], text)


def md_passes_tts_rules(md: str) -> tuple[bool, list[str]]:
    """Return (ok, reasons) for Holly TTS constraints."""
    reasons: list[str] = []
    words = count_words(md)
    if words > 150:
        reasons.append(f"word_count={words}>150")
    if "|" in md and re.search(r"\|.+\|", md):
        reasons.append("contains_table")
    if re.search(r"!\[|\[!\[|badge", md, re.I):
        reasons.append("badge_or_image")
    # Absolute paths or long relative paths (more than basename). URLs are
    # reported on their own, and slash-separated prose ("read/write/execute",
    # "2024/01/15") is not a path.
    no_urls = _URL_RE.sub(" ", md)
    for m in _PATH_RE.finditer(no_urls):
        reasons.append(f"long_path:{m.group(0)[:40]}")
        break
    if _URL_RE.search(md):
        reasons.append("raw_https_url")
    return (len(reasons) == 0, reasons)


@dataclass(slots=True)
class PublishResult:
    json_path: Path
    md_path: Path
    archive_json: Path | None
    archive_md: Path | None
    status: dict[str, Any]
    markdown: str


def publish_status(
    status: MithrandirStatus,
    markdown: str,
    output_dir: str | Path = "reports",
    *,
    archive: bool = True,
) -> PublishResult:
    """Atomically publish LATEST.json (envelope) and LATEST.md; optionally archive."""
    # body_md is the envelope TTS/wall field; LATEST.md mirrors it for HTTP GET.
    status.body_md = markdown.rstrip() + "\n"
    speakable_ok, reasons = md_passes_tts_rules(markdown)
    if not speakable_ok:
        status.speakable = False
        logger.warning("LATEST.md / body_md failed TTS rules: %s", reasons)
    else:
        status.speakable = bool(status.speakable) and speakable_ok

    data = status.to_dict()
    errors = validate_status_dict(data)
    if errors:
        raise ValueError("invalid mithrandir status: " + "; ".join(errors))

    root = mithrandir_dir(output_dir)
    json_path = root / "LATEST.json"
    md_path = root / "LATEST.md"
    _atomic_write_json(json_path, data)
    _atomic_write_text(md_path, markdown.rstrip() + "\n")

    archive_json = archive_md = None
    if archive:
        # Microsecond stamp plus a counter: two publishes in one minute (a retry,
        # a rerun) must not replace each other's archived snapshot.
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S-%f")
        arch = root / "archive"
        n = 0
        while True:
            suffix = "" if n == 0 else f"-{n}"
            archive_json = arch / f"{stamp}{suffix}.json"
            archive_md = arch / f"{stamp}{suffix}.md"
            json_created = False
            try:
                _exclusive_write_json(archive_json, data)
                json_created = True
                _exclusive_write_text(archive_md, markdown.rstrip() + "\n")
                break
            except FileExistsError:
                # Do not leave a half-created archive behind when its sibling
                # was claimed by another publisher.
                if json_created:
                    archive_json.unlink()
                n += 1

    return PublishResult(
        json_path=json_path,
        md_path=md_path,
        archive_json=archive_json,
        archive_md=archive_md,
        status=data,
        markdown=markdown,
    )


