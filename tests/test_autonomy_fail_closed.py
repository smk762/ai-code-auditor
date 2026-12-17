"""auditor.autonomy fails closed: a PR whose facts can't be read never earns, and a profile whose suite config can't
be read refuses to load rather than run without the sensitive list."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import autonomy as au
from tests.test_profile import activate, make_profile

NOW = datetime(2026, 12, 20, tzinfo=UTC)
CLEAN = {"url": "u", "merged_at": (NOW - timedelta(days=30)).isoformat(), "attribution": "verified",
         "observed": True, "packs": ["p"], "reverts": [], "fixes": [], "came_back": [], "unproven": []}


@pytest.mark.parametrize(("key", "value"), [
    ("attribution", None), ("attribution", "unverified"), ("attribution", "before_record"), ("attribution", "pending"),
    ("attribution", "VERIFIED"), ("observed", False), ("observed", None), ("merged_at", None),
    ("merged_at", "not a date"), ("merged_at", "absent"), ("attribution", "absent"), ("observed", "absent"),
], ids=lambda v: str(v))
def test_a_pr_whose_facts_cant_be_read_never_earns(key: str, value: object) -> None:
    pr = dict(CLEAN)
    if value == "absent":
        del pr[key]
    else:
        pr[key] = value
    run = au.assess([pr], au.Config(), NOW)
    assert (run.run, run.not_counted) == (0, 1)


def test_a_clean_pr_with_every_fact_earns() -> None:
    assert au.assess([CLEAN], au.Config(), NOW).run == 1


@pytest.mark.parametrize("suite", [None, "sensitive: [oops\n", "- a list\n", "sensitive: [auth]\n",
                                   "irreversible: [auth]\n"],
                         ids=["missing", "broken_yaml", "not_a_mapping", "sensitive_not_a_mapping",
                              "irreversible_not_a_mapping"])
def test_a_profile_refuses_to_load_when_the_suite_list_cant_be_read(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suite: str | None) -> None:
    suite_path = tmp_path / "suite" / "autonomy.yaml"
    if suite is not None:
        suite_path.parent.mkdir()
        suite_path.write_text(suite)
    monkeypatch.setattr(au, "CONFIG_PATH", str(suite_path))
    p = activate(monkeypatch, make_profile(tmp_path))
    (p.dir / "autonomy.yaml").write_text("default: pr\nceiling: pr\n")
    with pytest.raises(ValueError, match="sensitive|irreversible"):
        au.load_config(p.dir / "autonomy.yaml")


@pytest.mark.parametrize("suite", ["", "null\n", "[]\n", '""\n', "0\n", "false\n"],
                         ids=["empty", "null", "empty_list", "empty_string", "zero", "false"])
def test_a_profile_refuses_to_load_when_the_suite_file_is_empty_or_falsy_non_mapping(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suite: str) -> None:
    suite_path = tmp_path / "suite" / "autonomy.yaml"
    suite_path.parent.mkdir()
    suite_path.write_text(suite, encoding="utf-8")
    monkeypatch.setattr(au, "CONFIG_PATH", str(suite_path))
    p = activate(monkeypatch, make_profile(tmp_path))
    (p.dir / "autonomy.yaml").write_text("default: pr\nceiling: pr\n")
    with pytest.raises(ValueError, match="sensitive"):
        au.load_config()


def test_a_profile_still_loads_with_a_readable_suite_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    suite_path = tmp_path / "suite.yaml"
    suite_path.write_text("sensitive:\n  classes: [secret_exposure]\n  paths: ['*auth*']\n")
    monkeypatch.setattr(au, "CONFIG_PATH", str(suite_path))
    p = activate(monkeypatch, make_profile(tmp_path))
    (p.dir / "autonomy.yaml").write_text("default: pr\nceiling: pr\n")
    cfg = au.load_config(p.dir / "autonomy.yaml")
    assert cfg.sensitive_classes == {"secret_exposure"} and cfg.sensitive_paths == ("*auth*",)


def test_a_profile_with_no_autonomy_file_keeps_the_suite_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-202d3a2f10: leaving the profile's file out returned PROFILE_BASE before the suite's list
    was merged in, an easier way to drop it than the `{}` this module guards against."""
    suite_path = tmp_path / "suite.yaml"
    suite_path.write_text("sensitive:\n  classes: [secret_exposure]\n  paths: ['*auth*']\n")
    monkeypatch.setattr(au, "CONFIG_PATH", str(suite_path))
    p = activate(monkeypatch, make_profile(tmp_path))
    (p.dir / "autonomy.yaml").unlink(missing_ok=True)
    cfg = au.load_config(p.dir / "autonomy.yaml")
    assert cfg.sensitive_classes == {"secret_exposure"} and cfg.sensitive_paths == ("*auth*",)
    assert (cfg.default, cfg.ceiling) == ("report", "report")
    suite_path.unlink()
    with pytest.raises(ValueError, match="sensitive|irreversible"):
        au.load_config(p.dir / "autonomy.yaml")


@pytest.mark.parametrize("content", ["- a\n- b\n", "just a string\n", "42\n"])
def test_pack_facts_non_mapping_pack_is_high(tmp_path: Path, content: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import yaml

    from auditor import agent_pack

    path = agent_pack.pack_file_path(tmp_path, "p")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    assert au._pack_facts(tmp_path, ["p"]) == (["HIGH"], [""])  # the real loader on a real file
    # and a loader that hands back the non-mapping as-is still fails closed
    monkeypatch.setattr(agent_pack, "load_pack", lambda *_a, **_k: yaml.safe_load(content))
    assert au._pack_facts(tmp_path, ["p"]) == (["HIGH"], [""])
