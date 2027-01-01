"""The checkout is mounted read-only: validate_patch runs untrusted patch tests in these containers, and a
writable checkout would let them change code, scripts or config the host later runs."""
import os.path
import re
from pathlib import Path

import pytest
import yaml

COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.yml"
# What the containers write: reports, the ledger and audit database, embeddings and a person's recorded decisions.
WRITTEN = {"reports", "index", "memory", "rules"}
_PWD = re.compile(r"^\$(?:PWD\b|\{PWD[^}]*\})")


def _checkout_mount(volume) -> tuple[str, bool] | None:
    """``(source, read_only)`` of a ``volumes`` entry, in compose's short or long form, when it mounts the checkout (".")
    or a path relative to it; None for anything else (a host path, a named volume, a tmpfs)."""
    if isinstance(volume, dict):
        source, read_only = str(volume.get("source") or ""), volume.get("read_only") is True
    else:
        parts = re.split(r":(?![^{]*\})", volume)  # a colon inside ${VAR:-default} separates nothing
        source, read_only = parts[0], len(parts) > 2 and "ro" in parts[2].split(",")
    source = _PWD.sub(".", source)
    return (os.path.normpath(source), read_only) if source.split("/")[0] in (".", "..") else None


def _writable_code(volumes) -> list[str]:
    """The writable mounts of the checkout, of a folder above it, or of anything in it the containers don't write."""
    return [m[0] for m in map(_checkout_mount, volumes) if m and not m[1] and m[0] not in WRITTEN]


def _entries() -> list[dict]:
    doc = yaml.safe_load(COMPOSE.read_text())
    return [doc.get("x-auditor-base") or {}, *doc["services"].values()]


def test_repo_checkout_is_mounted_read_only():
    volumes = [v for e in _entries() for v in e.get("volumes") or []]
    assert (".", True) in map(_checkout_mount, volumes), "expected the checkout to be mounted"
    assert _writable_code(volumes) == []


@pytest.mark.parametrize("volume", [
    ".:/app", "./:/app:rw", "..:/repos", "${PWD}:/app", "$PWD/scripts:/app/scripts", "./scripts:/app/scripts",
    "./reports/../config:/app/config",
    {"type": "bind", "source": ".", "target": "/app"},
    {"type": "bind", "source": "./auditor", "target": "/app/auditor", "read_only": False},
])
def test_a_writable_mount_of_code_is_seen_in_either_form(volume):
    assert _writable_code(["./:/repos/ai-code-auditor:ro", volume])


@pytest.mark.parametrize("volume", [
    ".:/app:ro", "./scripts:/app/scripts:ro,z", "./reports:/app/reports", "/etc/argus:/etc/argus", "~/mirrors:/m",
    "${KEY:-/dev/null}:${KEY:-/run/none}:ro", "${HOME}/.cache:/c",
    {"type": "bind", "source": ".", "target": "/app", "read_only": True},
    {"type": "tmpfs", "target": "/tmp"}, "data:/var/lib/data",
])
def test_other_mounts_are_left_alone(volume):
    assert _writable_code([volume]) == []
