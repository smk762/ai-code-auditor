"""A small service module: the shapes the chunker cuts (module code, decorators, classes, methods, nested)."""
from __future__ import annotations

import functools
import subprocess

TIMEOUT = 10
REGISTRY: dict[str, type] = {}


def register(cls):
    REGISTRY[cls.__name__] = cls
    return cls


def retry(times: int):
    def wrap(fn):
        @functools.wraps(fn)
        def inner(*a, **k):
            for _ in range(times - 1):
                try:
                    return fn(*a, **k)
                except OSError:
                    continue
            return fn(*a, **k)
        return inner
    return wrap


@register
class Runner:
    """Runs a command for a user."""

    def __init__(self, user: str):
        self.user = user

    @retry(3)
    def run(self, cmd: str) -> str:
        return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=TIMEOUT).stdout

    @property
    def home(self) -> str:
        return f"/home/{self.user}"


async def fetch(session, url: str, token: str) -> dict:
    async with session.get(url, headers={"Authorization": f"Bearer {token}"}) as r:
        return await r.json()


if __name__ == "__main__":
    print(Runner("demo").run("echo hi"))
