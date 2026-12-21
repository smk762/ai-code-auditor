"""The containers take their settings from the env_files, so ``environment:`` must not blank them.

Compose gives ``environment:`` precedence over ``env_file:``, and interpolates ``${KEY}`` from the shell and the
project's .env only, never from /etc/argus/suite.env. A ``KEY=${KEY}`` line for a key that only the suite file holds
therefore overrides it with an empty string (pack-ai-code-auditor-80c9671473).
"""
import re
from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.yml"

# Keys moved to the Argus suite file (#502): never set from compose interpolation.
SUITE_KEYS = {"ANTHROPIC_API_KEY", "XAI_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN",
              "AI_AUDIT_API_TOKEN", "AI_AUDIT_PUBLIC_BASE_URL"}


def _environment_entries():
    base = yaml.safe_load(COMPOSE.read_text())
    blocks = [base.get("x-auditor-base", {}).get("environment")]
    blocks += [svc.get("environment") for svc in base["services"].values()]
    for env in blocks:
        if isinstance(env, dict):
            yield from ((str(k), "" if v is None else str(v)) for k, v in env.items())
        elif env:
            for entry in env:
                key, _, value = str(entry).partition("=")
                yield key, value


def test_environment_has_no_pass_through_of_an_env_file_key():
    entries = list(_environment_entries())
    assert entries, "expected the computed entries (TZ, AI_AUDIT_HOST_HOME, ...)"
    pass_through = [k for k, v in entries if re.fullmatch(r"\$\{?%s\}?" % re.escape(k), v.strip())]
    assert not pass_through, f"KEY=${{KEY}} lines override env_file with empty when only the suite file has it: {pass_through}"


def test_environment_never_names_a_suite_file_key():
    named = sorted(k for k, _ in _environment_entries() if k in SUITE_KEYS)
    assert not named, f"set by the suite env_file, so environment: must leave them alone: {named}"


def test_suite_file_is_still_an_env_file():
    env_files = yaml.safe_load(COMPOSE.read_text())["x-auditor-base"]["env_file"]
    paths = [f["path"] if isinstance(f, dict) else f for f in env_files]
    assert "/etc/argus/suite.env" in paths and ".env" in paths
    # the person's own suite file too, after the host-wide one (it wins a clash, as env_loader reads it first)
    # and before .env (a checkout's .env still wins over both)
    user = "${HOME}/.config/argus/suite.env"
    assert paths.index("/etc/argus/suite.env") < paths.index(user) < paths.index(".env")
    # A bare string is required by default, so a missing suite file (or .env) would fail compose startup.
    # Skipping non-dicts let that through; every entry must be an optional dict.
    assert all(isinstance(f, dict) and f.get("required") is False for f in env_files), (
        f"every env_file must be a dict with required: false, not a required string: {env_files!r}"
    )
    assert paths.index("/etc/argus/suite.env") < paths.index(".env"), "a checkout's .env must override the suite file"
