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
    with pytest.raises(ValueError, match="suite's sensitive list can't be read from .*suite.yaml"):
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


@pytest.mark.parametrize(("content", "expected"), [
    ("", "empty file"),
    ("null\n", "empty file"),
    ("[]\n", "expected a mapping"),
    ('""\n', "expected a mapping"),
    ("0\n", "expected a mapping"),
    ("false\n", "expected a mapping"),
], ids=["empty", "null", "empty_list", "empty_string", "zero", "false"])
def test_suite_load_config_refuses_empty_or_falsy_non_mapping(tmp_path: Path, content: str, expected: str) -> None:
    """In the default suite, an empty or falsy non-mapping autonomy.yaml must fail closed, not return Config()."""
    p = tmp_path / "autonomy.yaml"
    p.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=expected):
        au.load_config(p)


@pytest.mark.parametrize("content", ["[]\n", '""\n', "0\n", "false\n"],
                         ids=["empty_list", "empty_string", "zero", "false"])
def test_profile_load_config_refuses_falsy_non_mapping_and_keeps_suite_on_empty(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str) -> None:
    suite_path = tmp_path / "suite.yaml"
    suite_path.write_text("sensitive:\n  classes: [secret_exposure]\n  paths: ['*auth*']\n")
    monkeypatch.setattr(au, "CONFIG_PATH", str(suite_path))
    p = activate(monkeypatch, make_profile(tmp_path))
    (p.dir / "autonomy.yaml").write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="expected a mapping"):
        au.load_config(p.dir / "autonomy.yaml")
    # An empty, null, or comment-only profile autonomy.yaml falls back to PROFILE_BASE + the suite's sensitive floor.
    for blank in ("", "null\n", "# comment only\n"):
        (p.dir / "autonomy.yaml").write_text(blank, encoding="utf-8")
        cfg = au.load_config(p.dir / "autonomy.yaml")
        assert (cfg.default, cfg.floor, cfg.ceiling) == ("report", "report", "report")
        assert cfg.sensitive_classes == {"secret_exposure"} and cfg.sensitive_paths == ("*auth*",)


@pytest.mark.parametrize("section", ["sensitive", "irreversible"])
@pytest.mark.parametrize("val", ["[]", '""', "0", "false"],
                         ids=["empty_list", "empty_string", "zero", "false"])
def test_sensitive_section_refuses_falsy_non_mappings(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, section: str, val: str) -> None:
    """A falsy non-mapping `sensitive:` / `irreversible:` value must fail closed, never coerce via `or {}`."""
    p = tmp_path / "autonomy.yaml"
    p.write_text(f"{section}: {val}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=f"{section}: must be a mapping"):
        au.load_config(p)
    # Same when the bad section lives in the suite config read by a profile.
    suite_path = tmp_path / "suite" / "autonomy.yaml"
    suite_path.parent.mkdir(exist_ok=True)
    suite_path.write_text(f"{section}: {val}\n", encoding="utf-8")
    monkeypatch.setattr(au, "CONFIG_PATH", str(suite_path))
    prof = activate(monkeypatch, make_profile(tmp_path / "prof"))
    (prof.dir / "autonomy.yaml").write_text("default: pr\nceiling: pr\n", encoding="utf-8")
    with pytest.raises(ValueError, match=f"{section}: must be a mapping"):
        au.load_config(prof.dir / "autonomy.yaml")


@pytest.mark.parametrize("val", ["null", "false", "0", '""', "{}", "true", "1", "{repo: a, rank: report, reason: x}"],
                         ids=["null", "false", "zero", "empty_string", "empty_dict", "true", "one", "mapping"])
def test_overrides_refuses_non_list_values(tmp_path: Path, val: str) -> None:
    """Non-list `overrides:` values must raise ValueError, never coerce to [] or crash with TypeError."""
    p = tmp_path / "autonomy.yaml"
    p.write_text(f"overrides: {val}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="overrides: must be a list"):
        au.load_config(p)


@pytest.mark.parametrize("key", ["agent", "tier", "repo"])
@pytest.mark.parametrize("val", ["false", '""', "0", "[]", "true"],
                         ids=["false", "empty_string", "zero", "empty_list", "true"])
def test_override_selectors_never_widen_falsy_or_non_string_values_to_wildcard(
        tmp_path: Path, key: str, val: str) -> None:
    """A falsy or non-string selector must fail closed, never silently widen to '*' via `or ANY`."""
    p = tmp_path / "autonomy.yaml"
    p.write_text(f"overrides:\n  - {{{key}: {val}, rank: report, reason: pin}}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=f"{key}.*must be a non-empty string"):
        au.load_config(p)
