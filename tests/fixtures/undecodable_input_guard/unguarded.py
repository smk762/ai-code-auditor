"""Positive fixture for UDI001: strict decodes inside a try that misses UnicodeDecodeError."""

import json
import subprocess
from pathlib import Path


def load_history(path: Path) -> list:
    try:
        text = path.read_text(encoding="utf-8")  # expect: UDI001
    except OSError:
        return []
    return [json.loads(line) for line in text.splitlines()]


def load_index(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))  # expect: UDI001
    except (OSError, json.JSONDecodeError):
        return {}


def session_inputs(path: str) -> list | None:
    try:
        with open(path, encoding="utf-8") as fh:  # expect: UDI001
            return list(fh)
    except OSError:
        return None


def read_with_path_open(path: Path) -> str:
    try:
        with path.open("r", encoding="utf-8") as fh:  # expect: UDI001
            return fh.read()
    except FileNotFoundError:
        return ""


def head(repo: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", repo, "log", "-1"], capture_output=True, text=True, timeout=10)  # expect: UDI001
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout


def message(repo: str) -> str:
    try:
        return subprocess.check_output(["git", "-C", repo, "log"], encoding="utf-8")  # expect: UDI001
    except subprocess.CalledProcessError:
        return ""


def names(out: bytes) -> list[str]:
    try:
        return [p.decode() for p in out.split(b"\0")]  # expect: UDI001
    except OSError:
        return []


def nested(path: Path) -> str:
    try:
        try:
            return path.read_text()  # expect: UDI001
        except KeyError:
            return ""
    except OSError:
        return ""
