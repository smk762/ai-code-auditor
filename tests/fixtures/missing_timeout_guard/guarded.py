"""Negative fixture for the missing-timeout guard: every wait here has a bound, or is not a child or a fetch."""
import asyncio
import subprocess
import threading
import urllib.request

import requests

from auditor import http_open


def one_call_helpers(cmd: list[str]) -> str:
    subprocess.run(cmd, check=True, timeout=60)
    return subprocess.check_output(cmd, text=True, timeout=30)


def popen_bounded(cmd: list[str]) -> bytes:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    try:
        out, _ = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate(timeout=5)
    proc.wait(timeout=5)
    proc.wait(5)
    return out


def not_a_child(done: threading.Event, worker: threading.Thread) -> None:
    done.wait()
    worker.join()


async def awaited(cmd: list[str]) -> int:
    proc = await asyncio.create_subprocess_exec(*cmd)
    return await asyncio.wait_for(proc.wait(), timeout=30)


def fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=20) as resp:
        return resp.read()


def fetch_checked(url: str) -> bytes:
    with http_open.urlopen(url, timeout=20) as resp:
        return resp.read()


def http_get(url: str) -> str:
    return requests.get(url, timeout=10).text
