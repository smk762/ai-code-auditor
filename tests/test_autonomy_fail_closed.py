"""auditor.autonomy fails closed: a threshold with no number never counts as met, and a profile whose suite
config can't be read refuses to load rather than run without the irreversible floor."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import autonomy as au
from tests.test_profile import activate, make_profile

NOW = datetime(2026, 12, 20, tzinfo=UTC)
CC = "claude-code:claude-opus-5.5"
CLEAN = {"prs": 20, "packs": 30, "reverted": 0, "revert_rate": 0.0, "observed": 30, "regressed": 0,
         "recurrence_rate": 0.0, "no_tests": 0, "false_resolve_rate": 0.0, "unproven": 0}


@pytest.mark.parametrize("key", au.THRESHOLDS)
@pytest.mark.parametrize("value", [None, "absent", "0.0", float("nan"), float("inf"), True],
                         ids=["none", "absent", "string", "nan", "inf", "bool"])
def test_a_threshold_metric_with_no_number_blocks_promotion(key: str, value: object) -> None:
    m = dict(CLEAN)
    if value == "absent":
        del m[key]
    else:
        m[key] = value
    level, why = au.step("draft_pr", NOW - timedelta(days=31), m, au.Config(), NOW, agent=CC)
    assert level == "draft_pr", why
    assert why.startswith("not yet") and key in why


@pytest.mark.parametrize("value", [None, float("nan"), float("inf")], ids=["none", "nan", "inf"])
def test_a_threshold_metric_with_no_number_is_not_a_breach(value: object) -> None:
    m = {**CLEAN, "recurrence_rate": value}
    level, why = au.step("ready_pr", NOW - timedelta(days=90), m, au.Config(ceiling="auto_merge"), NOW, agent=CC)
    assert level == "ready_pr" and not why.startswith("demoted")


def test_every_threshold_measured_still_promotes() -> None:
    assert au.step("draft_pr", NOW - timedelta(days=31), CLEAN, au.Config(), NOW, agent=CC)[0] == "ready_pr"


@pytest.mark.parametrize("suite", [None, "irreversible: [oops\n", "- a list\n", "irreversible: [auth]\n"],
                         ids=["missing", "broken_yaml", "not_a_mapping", "irreversible_not_a_mapping"])
def test_a_profile_refuses_to_load_when_the_suite_floor_cant_be_read(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suite: str | None) -> None:
    suite_path = tmp_path / "suite" / "autonomy.yaml"
    if suite is not None:
        suite_path.parent.mkdir()
        suite_path.write_text(suite)
    monkeypatch.setattr(au, "CONFIG_PATH", str(suite_path))
    p = activate(monkeypatch, make_profile(tmp_path))
    (p.dir / "autonomy.yaml").write_text("default: draft_pr\nceiling: draft_pr\n")
    with pytest.raises(ValueError, match="irreversible"):
        au.load_config(p.dir / "autonomy.yaml")


def test_a_profile_still_loads_with_a_readable_suite_floor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    suite_path = tmp_path / "suite.yaml"
    suite_path.write_text("irreversible:\n  classes: [secret_exposure]\n  paths: ['*auth*']\n")
    monkeypatch.setattr(au, "CONFIG_PATH", str(suite_path))
    p = activate(monkeypatch, make_profile(tmp_path))
    (p.dir / "autonomy.yaml").write_text("default: draft_pr\nceiling: draft_pr\n")
    cfg = au.load_config(p.dir / "autonomy.yaml")
    assert cfg.irreversible_classes == {"secret_exposure"} and cfg.irreversible_paths == ("*auth*",)
