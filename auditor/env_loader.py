from __future__ import annotations

import os
from pathlib import Path


def load_env_file() -> None:
    """Load ``.env`` (never overriding the process env), then apply the audit profile, if one is selected
    (``auditor/profile.py``): every entry point runs this before the DB engine binds."""
    _load_dotenv()
    from auditor import profile

    profile.apply_from_env()


def _load_dotenv() -> None:
    candidates = [
        Path.cwd() / ".env",
        Path(__file__).resolve().parents[1] / ".env",
    ]
    env_path = next((path for path in candidates if path.exists()), None)
    if env_path is None:
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export ") or key.startswith("export\t"):
            key = key[len("export"):].strip()
        if not key:
            continue
        value = value.strip()
        # Remove exactly one matched pair of surrounding quotes; a lone or mismatched
        # quote is part of the value.
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)
