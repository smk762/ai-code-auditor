"""Negative fixture for UDI001 to UDI004: lenient decodes, a try that catches the decode error, or a stated reason."""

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
            return path.read_text(encoding="utf-8")
        except KeyError:
            return ""
    except ValueError:
        return ""


def not_in_a_try(path: Path) -> str:
    return path.read_text(encoding="utf-8")  # a strict read with no handler is the caller's to handle


def in_a_nested_def(path: Path):
    try:
        def later() -> str:
            return path.read_text("utf-8")
    except OSError:
        return None
    return later


def rows(path: Path) -> list:
    out = []
    for line in read_text_lenient(path, default="").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def rows_all_or_nothing(path: Path) -> list:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]  # no line is optional


def grants(path: Path) -> list:
    try:
        # strict-decode: a dropped line could be a revocation, so a damaged
        # record grants nothing
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    out = []
    for line in text.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def tip(repo: str) -> str:
    return subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True).stdout  # ASCII only


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, **LENIENT_TEXT).stdout


def branch_tip(repo: str) -> str:
    cmd = ["git", "-C", repo, "rev-parse", "HEAD"]
    return subprocess.run(cmd, capture_output=True, text=True).stdout  # ASCII only


def subjects_from_bytes_lenient(repo: str) -> list[str]:
    out = subprocess.run(["git", "-C", repo, "log", "--format=%s"], capture_output=True, check=True).stdout
    return out.decode("utf-8", errors="replace").splitlines()


def version() -> str:
    cmd = ["node", "--version"]
    return subprocess.run(cmd, capture_output=True, text=True).stdout


def positional(path: str) -> str:
    with open(path, "r", -1, "utf-8") as fh:
        return fh.read()
