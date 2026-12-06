"""Negative fixture for UDI001: lenient decodes, or a try that catches the decode error."""

import json
import subprocess
from pathlib import Path

from auditor.textio import LENIENT_TEXT, decode_lenient, read_text_lenient


def load_history(path: Path) -> list:
    try:
        text = read_text_lenient(path)
    except OSError:
        return []
    return [json.loads(line) for line in text.splitlines()]


def load_index(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # JSONDecodeError and UnicodeDecodeError are both ValueErrors
        return {}


def load_profile(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"{path}: {exc}") from exc


def session_inputs(path: str) -> list | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return list(fh)
    except OSError:
        return None


def head(repo: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", repo, "log", "-1"], capture_output=True, timeout=10, **LENIENT_TEXT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout


def names(out: bytes) -> list[str]:
    try:
        return [decode_lenient(p) for p in out.split(b"\0")] + [out.decode("utf-8", "surrogateescape")]
    except OSError:
        return []


def binary(path: Path) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return b""


def writes(path: Path) -> None:
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write("x\n")
    except OSError:
        pass  # noqa: S110 — fixture: a write only encodes


def outer_covers(path: Path) -> str:
    try:
        try:
            return path.read_text()
        except KeyError:
            return ""
    except ValueError:
        return ""


def not_in_a_try(path: Path) -> str:
    return path.read_text(encoding="utf-8")  # a strict read with no handler is the caller's to handle


def in_a_nested_def(path: Path):
    try:
        def later() -> str:
            return path.read_text()
    except OSError:
        return None
    return later
