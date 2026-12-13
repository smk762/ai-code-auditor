"""AI_AUDIT_AUTONOMY_CONFIG is honoured only inside the checkout's config/ tree or the active profile's directory
(``autonomy.config_file``); anything else refuses at load, and the merge and tag decisions fail closed on it."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from auditor import autonomy as au
from tests.test_profile import activate, make_profile

ROOT = Path(__file__).resolve().parents[1]
ENV = "AI_AUDIT_AUTONOMY_CONFIG"


def test_an_override_outside_config_is_refused_naming_the_variable_and_where(tmp_path: Path, monkeypatch) -> None:
    outside = tmp_path / "autonomy.yaml"
    outside.write_text("default: pr\nceiling: merge\n")
    monkeypatch.setenv(ENV, str(outside))
    with pytest.raises(au.ConfigRefused) as got:
        au.load_config()
    msg = str(got.value)
    assert ENV in msg and str(ROOT / "config") in msg, msg
    with pytest.raises(au.ConfigRefused):
        au.config_file()


def test_a_dotdot_path_that_leaves_config_is_refused(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "allowed").mkdir()
    (tmp_path / "autonomy.yaml").write_text("ceiling: merge\n")
    monkeypatch.setattr(au, "ALLOWED_ROOTS", (tmp_path / "allowed",))
    monkeypatch.setenv(ENV, str(tmp_path / "allowed" / ".." / "autonomy.yaml"))
    with pytest.raises(au.ConfigRefused):
        au.load_config()


def test_the_checked_in_config_named_by_the_override_is_honoured(monkeypatch) -> None:
    monkeypatch.setenv(ENV, str(ROOT / "config" / "autonomy.yaml"))
    assert au.config_file() == (ROOT / "config" / "autonomy.yaml").resolve()
    assert au.load_config() == au.load_config(ROOT / "config" / "autonomy.yaml")


def test_an_override_inside_an_allowed_root_is_read(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "autonomy.yaml").write_text("mature_days: 11\n")
    monkeypatch.setattr(au, "ALLOWED_ROOTS", (tmp_path,))
    monkeypatch.setenv(ENV, str(tmp_path / "autonomy.yaml"))
    assert au.load_config().mature_days == 11


def test_a_symlink_inside_pointing_outside_is_refused(tmp_path: Path, monkeypatch) -> None:
    allowed, outside = tmp_path / "allowed", tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    (outside / "autonomy.yaml").write_text("default: pr\nceiling: merge\n")
    (allowed / "autonomy.yaml").symlink_to(outside / "autonomy.yaml")
    monkeypatch.setattr(au, "ALLOWED_ROOTS", (allowed,))
    monkeypatch.setenv(ENV, str(allowed / "autonomy.yaml"))
    with pytest.raises(au.ConfigRefused, match=ENV):
        au.load_config()


def test_a_profile_reads_its_own_autonomy_file_through_the_variable_activation_sets(
        tmp_path: Path, monkeypatch) -> None:
    """Activation writes os.environ itself (the conftest puts it back): set the variable the same way here."""
    p = activate(monkeypatch, make_profile(tmp_path))
    assert Path(os.environ[ENV]).parent == p.dir
    (p.dir / "autonomy.yaml").write_text("default: pr\nceiling: pr\nmature_days: 12\n")
    assert au.load_config().mature_days == 12
    os.environ[ENV] = str(tmp_path / "elsewhere.yaml")  # outside both the suite's config/ and the profile
    with pytest.raises(au.ConfigRefused):
        au.load_config()


def test_unset_reads_the_default_path(monkeypatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    assert au.config_file() == Path(au.CONFIG_PATH)
