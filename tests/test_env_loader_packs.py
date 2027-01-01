from __future__ import annotations

from pathlib import Path

import pytest

from auditor.env_loader import load_env_file


def test_export_prefix_and_quote_pairs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / ".env").write_text(
        "export PACKH_EXPORTED=one\n"
        "PACKH_TRAILING_QUOTE=abc\"\n"
        "PACKH_MISMATCHED=\"abc'\n"
        "PACKH_QUOTED=\"two words\"\n"
        "PACKH_SINGLE='x'\n"
        "PACKH_NESTED=\"'inner'\"\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    names = ["PACKH_EXPORTED", "PACKH_TRAILING_QUOTE", "PACKH_MISMATCHED", "PACKH_QUOTED", "PACKH_SINGLE",
             "PACKH_NESTED", "export PACKH_EXPORTED"]
    for name in names:
        monkeypatch.delenv(name, raising=False)
    load_env_file()
    import os

    try:
        assert os.environ.get("PACKH_EXPORTED") == "one"
        assert "export PACKH_EXPORTED" not in os.environ
        assert os.environ["PACKH_TRAILING_QUOTE"] == 'abc"'
        assert os.environ["PACKH_MISMATCHED"] == "\"abc'"
        assert os.environ["PACKH_QUOTED"] == "two words"
        assert os.environ["PACKH_SINGLE"] == "x"
        assert os.environ["PACKH_NESTED"] == "'inner'"
    finally:
        for name in names:
            os.environ.pop(name, None)


# ── the Argus suite file ─────────────────────────────────────────────────────

SUITE_NAMES = ("SUITEH_ONLY", "SUITEH_BOTH", "SUITEH_PROC")


@pytest.fixture
def suite_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A checkout .env and a suite file, with the suite file named by ARGUS_ENV_FILE, as cortex reads it."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".env").write_text("SUITEH_BOTH=from-dotenv\n", encoding="utf-8")
    suite = tmp_path / "suite.env"
    suite.write_text("SUITEH_ONLY=from-suite\nSUITEH_BOTH=from-suite\nSUITEH_PROC=from-suite\n", encoding="utf-8")
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("ARGUS_ENV_FILE", str(suite))
    for name in SUITE_NAMES:
        monkeypatch.delenv(name, raising=False)
    yield suite
    import os

    for name in SUITE_NAMES:
        os.environ.pop(name, None)


def test_the_suite_file_supplies_what_dotenv_and_the_process_dont(suite_env, monkeypatch, caplog):
    import os

    monkeypatch.setenv("SUITEH_PROC", "from-process")
    with caplog.at_level("WARNING", logger="auditor.env_loader"):
        load_env_file()
    assert os.environ["SUITEH_ONLY"] == "from-suite"
    assert os.environ["SUITEH_BOTH"] == "from-dotenv"  # a checkout's .env overrides the suite default
    assert os.environ["SUITEH_PROC"] == "from-process"
    # the clash is named, and no value is logged
    assert "SUITEH_BOTH" in caplog.text and "from-" not in caplog.text


def test_a_blank_dotenv_line_does_not_clear_the_suite_files_key(suite_env, tmp_path):
    # pack-ai-code-auditor-208c2d1345: .env.example shipped ANTHROPIC_API_KEY= and the like; copied unedited, the
    # blank line won over the suite file's real key and nightly calls ran keyless.
    import os

    (tmp_path / "checkout" / ".env").write_text("SUITEH_ONLY=\nSUITEH_BOTH=from-dotenv\n", encoding="utf-8")
    load_env_file()
    assert os.environ["SUITEH_ONLY"] == "from-suite"
    assert os.environ["SUITEH_BOTH"] == "from-dotenv"


def _is_blank_env_value(value: str) -> bool:
    import re

    s = value.strip()
    if s.startswith("#"):
        return True
    if not (len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'"):
        s = re.split(r"\s+#", s, maxsplit=1)[0]
    return not s.strip().strip("\"'").strip()


def test_the_example_file_leaves_no_credential_blank() -> None:
    """In docker compose .env is the last env_file, so a blank line copied from the example clears the suite file's
    value in the container (pack-ai-code-auditor-39bda155bb)."""
    lines = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8").splitlines()
    blank = [
        name.strip()
        for name, sep, value in (line.partition("=") for line in lines if not line.lstrip().startswith("#"))
        if sep
        and _is_blank_env_value(value)
        and name.strip().endswith(("_TOKEN", "_KEY", "_SECRET", "_CODE", "_PASSWORD"))
    ]
    assert blank == [], "comment these out"
    assert not [line for line in lines if line.startswith("ARGUS_GPU_") and line.endswith("=")]


def test_the_example_file_leaves_no_auth_setting_blank() -> None:
    """The same for what switches auth on or off: a blank
    AI_AUDIT_REFUSE_SHARED_TOKEN_ON_WORK_ROUTES turned off a protection the suite file had on
    (pack-ai-code-auditor-91e313d5d6)."""
    words = {"AUTH", "TOKEN", "TOKENS", "KEY", "KEYS", "SECRET", "SECRETS", "PASSWORD", "JWT"}
    meant = {"AI_AUDIT_EMBEDDER_API_KEY_ENV"}  # blank says "send no key"
    lines = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8").splitlines()
    blank = [
        name.strip()
        for name, sep, value in (line.partition("=") for line in lines if not line.lstrip().startswith("#"))
        if sep and _is_blank_env_value(value) and words & set(name.strip().split("_"))
    ]
    assert set(blank) - meant == set(), "comment these out"


def test_argus_env_file_off_reads_no_suite_file(suite_env, monkeypatch):
    import os

    monkeypatch.setenv("ARGUS_ENV_FILE", "off")
    load_env_file()
    assert "SUITEH_ONLY" not in os.environ


def test_the_suite_file_is_looked_up_in_cortex_order(tmp_path: Path):
    from auditor.env_loader import ETC_SUITE_FILE, suite_file, suite_file_candidates

    home = tmp_path / "home"
    assert suite_file_candidates({}, home) == [home / ".config/argus/suite.env", ETC_SUITE_FILE]
    assert suite_file_candidates({"XDG_CONFIG_HOME": str(tmp_path / "x")}, home)[0] == tmp_path / "x/argus/suite.env"
    assert suite_file_candidates({"ARGUS_ENV_FILE": "none"}, home) == []
    # cortex >= 0.20 ignores a relative XDG_CONFIG_HOME (the XDG spec): it would name a file under the cwd
    assert suite_file_candidates({"XDG_CONFIG_HOME": "rel"}, home) == [home / ".config/argus/suite.env", ETC_SUITE_FILE]
    (home / ".config/argus").mkdir(parents=True)
    (home / ".config/argus/suite.env").write_text("A=1\n", encoding="utf-8")
    assert suite_file({}, home) == home / ".config/argus/suite.env"  # the first that exists, and only that one


def test_tests_never_read_the_hosts_suite_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The loader itself, run here, reads no host suite file while the tests run.

    A stand-in for /etc/argus/suite.env stands where the lookup would read it; were ARGUS_ENV_FILE unset or the
    conftest line applied too late to matter, the loader would read it and SUITEH_HOST would reach the process.
    """
    import os

    from auditor import env_loader

    assert os.environ.get("ARGUS_ENV_FILE") == "off"  # tests/conftest.py

    # A stand-in for the host's suite file, where the lookup would read it (real provider keys live in that file).
    # Were ARGUS_ENV_FILE unset, or the conftest line applied too late to matter, the loader would read this one and
    # SUITEH_HOST would reach the test process: run the loader here and watch what it opens, not the setting alone.
    planted = tmp_path / "xdg" / "argus" / "suite.env"
    planted.parent.mkdir(parents=True)
    planted.write_text("SUITEH_HOST=hunter2\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("SUITEH_LOCAL=from-dotenv\n", encoding="utf-8")  # to see the loader did run
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    for name in ("SUITEH_HOST", "SUITEH_LOCAL"):
        monkeypatch.delenv(name, raising=False)
    # the file the lookup names when ARGUS_ENV_FILE is unset, and the one "off" must keep out of the environment
    assert env_loader.suite_file({"XDG_CONFIG_HOME": str(tmp_path / "xdg")}, home=Path.home()) == planted

    opened: list[Path] = []
    real_read_env = env_loader.read_env

    def spy(path: Path) -> dict[str, str]:
        opened.append(path)
        return real_read_env(path)

    monkeypatch.setattr(env_loader, "read_env", spy)
    env_loader.load_env_file()
    try:
        assert os.environ["SUITEH_LOCAL"] == "from-dotenv"  # the loader ran, and its .env read is in force
        assert env_loader.suite_file() is None  # ARGUS_ENV_FILE=off leaves no candidate to read
        assert "SUITEH_HOST" not in os.environ  # nor a value from it, this or any other host suite file
        assert planted not in opened and env_loader.ETC_SUITE_FILE not in opened
    finally:
        for name in ("SUITEH_HOST", "SUITEH_LOCAL"):
            os.environ.pop(name, None)


def test_a_later_duplicate_key_overrides_the_earlier_one(tmp_path: Path) -> None:
    # pack-ai-code-auditor-15460bd31c: first-wins disagreed with a sourced env file
    from auditor.env_loader import read_env

    path = tmp_path / "dup.env"
    path.write_text("PACKH_DUP=first\nPACKH_DUP=second\n", encoding="utf-8")
    assert read_env(path)["PACKH_DUP"] == "second"
