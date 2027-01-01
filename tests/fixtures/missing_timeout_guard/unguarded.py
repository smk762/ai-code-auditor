"""Positive fixture for the missing-timeout guard: every marked line waits with no bound.

``# expect: <code>`` marks a line the stdlib check must report. A trailing ``suite`` means argus-ci's rule of that
name reports it too, and ``ruff`` that ruff's S113 does.
"""
import subprocess
import urllib.request
from subprocess import Popen, check_output
from typing import Optional
from urllib.request import urlopen

import requests


def one_call_helpers(cmd: list[str]) -> str:
    subprocess.run(cmd, check=True)  # expect: subprocess-timeout suite
    subprocess.call(cmd)  # expect: subprocess-timeout suite
    subprocess.check_call(cmd, cwd="/")  # expect: subprocess-timeout suite
    return subprocess.check_output(cmd, text=True)  # expect: subprocess-timeout suite


def imported_by_name(cmd: list[str]) -> bytes:
    return check_output(cmd)  # expect: subprocess-timeout suite


def a_timeout_of_none(cmd: list[str]) -> None:
    subprocess.run(cmd, timeout=None)  # expect: subprocess-timeout


def popen_then_wait(cmd: list[str]) -> int:
    proc = subprocess.Popen(cmd)
    return proc.wait()  # expect: subprocess-timeout suite


def popen_then_communicate(cmd: list[str]) -> bytes:
    with Popen(cmd, stdout=subprocess.PIPE) as child:
        out, _ = child.communicate()  # expect: subprocess-timeout suite
    return out


def a_bare_wait_after_the_kill(cmd: list[str]) -> None:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()  # expect: subprocess-timeout suite


def a_child_handed_in(proc: subprocess.Popen) -> None:
    proc.wait()  # expect: subprocess-timeout suite


def _reap_unannotated(proc) -> None:
    proc.kill()
    proc.wait()  # expect: subprocess-timeout


def a_bare_wait_in_an_unannotated_helper(cmd: list[str]) -> None:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        _reap_unannotated(proc)


def a_child_that_may_be_none(proc: subprocess.Popen | None, other: Optional[Popen]) -> None:
    if proc is not None:
        proc.wait()  # expect: subprocess-timeout
    if other is not None:
        other.communicate()  # expect: subprocess-timeout


def built_and_waited_on_in_one_expression(cmd: list[str]) -> bytes:
    subprocess.Popen(cmd).wait()  # expect: subprocess-timeout
    return Popen(cmd, stdout=subprocess.PIPE).communicate()[0]  # expect: subprocess-timeout


def bound_in_one_block_and_waited_on_in_another(cmd: list[str], lock) -> int:
    with lock:
        proc = subprocess.Popen(cmd)
    return proc.wait()  # expect: subprocess-timeout


def a_waiver_comment_is_not_a_bound(cmd: list[str]) -> None:
    subprocess.run(cmd)  # nosemgrep: subprocess-timeout it is quick  # expect: subprocess-timeout suite


def fetch(url: str) -> bytes:
    with urllib.request.urlopen(url) as resp:  # expect: urlopen-timeout
        return resp.read()


def fetch_by_name(url: str) -> bytes:
    with urlopen(url, None) as resp:  # expect: urlopen-timeout
        return resp.read()


def http_get(url: str) -> str:
    return requests.get(url).text  # expect: S113 ruff suite


def http_post(url: str, body: dict) -> int:
    return requests.post(url, json=body, timeout=None).status_code  # expect: S113 ruff suite


def http_session_get(url: str) -> str:
    with requests.Session() as session:
        return session.get(url).text  # expect: S113
