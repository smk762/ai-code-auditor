"""Positive fixture for UDI001 to UDI004: strict decodes that one bad byte can break."""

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


def rows_direct(path: Path) -> list:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():  # expect: UDI002
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def rows_named(path: Path) -> list:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()  # expect: UDI002
    except (OSError, UnicodeDecodeError):
        return []  # one bad byte loses the whole file
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def rows_from_handle(path: Path) -> list:
    out = []
    with path.open(encoding="utf-8") as fh:  # expect: UDI002
        for n, line in enumerate(fh):
            try:
                out.append((n, json.loads(line)))
            except ValueError:
                continue
    return out


def rows_locale(path: Path) -> list:
    out = []
    for line in path.read_text().splitlines():  # expect: UDI002
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def rows_two_steps(path: Path) -> list:
    text = path.read_text(encoding="utf-8")  # expect: UDI002
    lines: list[str] = text.splitlines()
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def rows_mapped_helper(path: Path) -> list:
    def parse(line: str):
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            return None

    return [r for r in map(parse, path.read_text(encoding="utf-8").splitlines()) if r is not None]  # expect: UDI002


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout  # expect: UDI003


def subjects(repo: str) -> str:
    return subprocess.run(["git", "-C", repo, "log", "--format=%s"], capture_output=True, text=True).stdout  # expect: UDI003


def files(git_dir: str) -> str:
    return subprocess.run(["git", f"--git-dir={git_dir}", "ls-files"], capture_output=True, text=True).stdout  # expect: UDI003


def patch(repo: str) -> str:
    return subprocess.check_output(["git", "-c", "core.quotePath=off", "diff"], cwd=repo, text=True)  # expect: UDI003


def sh(args: list[str]) -> str:
    return subprocess.run(args, capture_output=True, text=True).stdout  # expect: UDI003


def sh_varargs(*cmd: str) -> str:
    return subprocess.run(cmd, capture_output=True, text=True).stdout  # expect: UDI003


def authors(repo: str) -> str:
    cmd = ["git", "-C", repo, "log", "--format=%an"]
    return subprocess.run(cmd, capture_output=True, text=True).stdout  # expect: UDI003


def git_extended(repo: str, *args: str) -> str:
    cmd = ["git"]
    cmd += ["-C", repo]
    return subprocess.run([*cmd, *args], capture_output=True, text=True).stdout  # expect: UDI003


def apply(patch_file: str) -> str:
    return subprocess.run(["git", "apply", patch_file], capture_output=True, text=True).stderr  # expect: UDI003


def subjects_from_bytes(repo: str) -> list[str]:
    out = subprocess.run(["git", "-C", repo, "log", "--format=%s"], capture_output=True, check=True).stdout
    return out.decode("utf-8").splitlines()  # expect: UDI003


def report(path: Path) -> dict:
    return json.loads(path.read_text())  # expect: UDI004


def config(path: str) -> str:
    with open(path) as fh:  # expect: UDI004
        return fh.read()


def notes(path: Path) -> str:
    with path.open("r") as fh:  # expect: UDI004
        return fh.read()
