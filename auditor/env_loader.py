"""Load the environment files every entry point reads before the DB engine binds.

Order, first wins (each file only ``setdefault``s): the process environment, this checkout's ``.env``, then the
Argus suite file, the one place the suite's shared keys live (provider API keys, agent work tokens, the API base).
The suite file is the first that exists of ``$ARGUS_ENV_FILE``, ``$XDG_CONFIG_HOME/argus/suite.env`` (or
``~/.config/argus/suite.env``) and ``/etc/argus/suite.env``, as ``argus_cortex.settings`` looks it up;
``ARGUS_ENV_FILE=off`` (or ``none``) reads none. A name set differently in ``.env`` and the suite file is logged
by name, never value: the ``.env`` copy is the stale one once keys move to the suite file. A blank ``NAME=`` in
``.env`` never shadows a value the suite file sets: an example line copied unedited means "unset", not "clear the
suite's key".
"""
from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from pathlib import Path

logger = logging.getLogger(__name__)

ETC_SUITE_FILE = Path("/etc/argus/suite.env")  # the host-wide copy, last in the lookup


def load_env_file() -> None:
    """Load ``.env`` and the Argus suite file (never overriding the process env), then apply the audit profile,
    if one is selected (``auditor/profile.py``)."""
    dotenv = _dotenv_path()
    local = read_env(dotenv) if dotenv else {}
    suite_path = suite_file()
    suite = read_env(suite_path) if suite_path else {}
    local = {k: v for k, v in local.items() if v or not suite.get(k)}  # a blank .env line doesn't clear a suite key
    for name in sorted(n for n in local.keys() & suite.keys() if local[n] != suite[n]):
        logger.warning("%s is set in both %s and %s with different values; %s wins", name, dotenv, suite_path,
                       dotenv)
    for values in (local, suite):
        for key, value in values.items():
            os.environ.setdefault(key, value)
    from auditor import profile

    profile.apply_from_env()


def suite_file_candidates(environ: Mapping[str, str] | None = None, home: Path | None = None) -> list[Path]:
    """Where ``argus_cortex.settings`` looks for the suite file, in its order."""
    environ = os.environ if environ is None else environ
    home = Path.home() if home is None else home
    named = (environ.get("ARGUS_ENV_FILE") or "").strip()
    if named.lower() in ("off", "none"):
        return []
    if named:
        return [Path(named).expanduser()]
    config_home = (environ.get("XDG_CONFIG_HOME") or "").strip()
    # A relative XDG_CONFIG_HOME is ignored, as cortex (>= 0.20) and the XDG spec do: it names a file under the cwd.
    if not config_home or not Path(config_home).is_absolute():
        return [home / ".config" / "argus" / "suite.env", ETC_SUITE_FILE]
    return [Path(config_home) / "argus" / "suite.env", ETC_SUITE_FILE]


def suite_file(environ: Mapping[str, str] | None = None, home: Path | None = None) -> Path | None:
    """The suite file in use: the first candidate that exists (cortex reads only that one), or None."""
    return next((p for p in suite_file_candidates(environ, home) if p.is_file()), None)


def _dotenv_path() -> Path | None:
    candidates = [Path.cwd() / ".env", Path(__file__).resolve().parents[1] / ".env"]
    return next((path for path in candidates if path.exists()), None)


def read_env(path: Path) -> dict[str, str]:
    """The ``NAME=value`` pairs of an env-style file; an unreadable file is empty."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("can't read %s: %s", path, type(exc).__name__)
        return {}
    out: dict[str, str] = {}
    for raw in text.splitlines():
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
        out[key] = value  # last assignment wins, as a sourced env file and dotenv loaders do
    return out
