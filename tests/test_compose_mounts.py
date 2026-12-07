"""The checkout is mounted read-only: validate_patch runs untrusted patch tests in these containers, and a
writable checkout would let them change code, scripts or config the host later runs."""
from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.yml"


def _volumes(entry):
    return entry.get("volumes") or []


def test_repo_checkout_is_mounted_read_only():
    doc = yaml.safe_load(COMPOSE.read_text())
    entries = [doc.get("x-auditor-base") or {}, *doc["services"].values()]
    root_mounts = [v for e in entries for v in _volumes(e)
                   if isinstance(v, str) and v.split(":", 1)[0].rstrip("/") in {".", ""}]
    assert root_mounts, "expected the checkout to be mounted"
    writable = [v for v in root_mounts if "ro" not in (v.split(":")[2].split(",") if v.count(":") >= 2 else [])]
    assert not writable, f"checkout mounted read-write: {writable}"
