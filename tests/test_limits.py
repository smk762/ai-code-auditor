"""config/limits.yaml (#501): one file holds every cap, limit and threshold, and no code reads them from the
environment again (auditor/limits.py)."""
from __future__ import annotations

import argparse
import logging
import os
import re
from pathlib import Path

import pytest
import yaml

from auditor import limits
from auditor.providers import BY_ID
from auditor.spend_ledger import BudgetExceeded, SpendLedger

ROOT = Path(__file__).resolve().parents[1]
REAL = ROOT / "config" / "limits.yaml"


@pytest.fixture
def real_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(limits, "SHARED", REAL)
    limits._cache = None


def _write(tmp_path: Path, text: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    p = tmp_path / "limits.yaml"
    p.write_text(text, encoding="utf-8")
    monkeypatch.setattr(limits, "SHARED", p)
    limits._cache = None
    return p


# ── the checked-in file ──────────────────────────────────────────────────────

def test_the_checked_in_file_loads_with_the_suites_tuned_values(real_file) -> None:
    v = limits.load()
    assert limits.night_packs_per_severity()["openrouter"] == 80  # low-openrouter-1's sample, nightly
    assert v["validate.max_concurrent"] == 8
    assert v["wiki.min_interval_days"] == 28 and v["wiki.internal_min_interval_days"] == 56
    assert (v["dedupe.ast_min"], v["dedupe.embed_min"], v["dedupe.sig_min"]) == (0.72, 0.78, 0.60)


def test_the_checked_in_spend_caps_are_the_code_defaults(real_file) -> None:
    """The repo is public: what a host spends goes in its own file outside git, never here."""
    own = {k: v for k, v in limits.load().items() if k.startswith("spend.") and v != limits.SPEC[k][1]}
    assert own == {}, f"set these in {limits.LOCAL_DEFAULT} instead: {', '.join(own)}"


def _local(tmp_path: Path, text: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    p = tmp_path / "local.yaml"
    p.write_text(text, encoding="utf-8")
    monkeypatch.setenv(limits.LOCAL_ENV, str(p))
    return p


def test_the_local_file_overrides_spend_only(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path, "spend:\n  total_usd: 100\n  lanes:\n    audit_usd: 7\n", monkeypatch)
    p = _local(tmp_path, "spend:\n  total_usd: 300\n  pack_loop_night_usd:\n    xai: 4\n", monkeypatch)
    assert limits.usd("spend.total_usd") == 300 and limits.usd("spend.lanes.audit_usd") == 7
    assert limits.pack_loop_night_usd()["xai"] == 4
    assert str(p) in limits.source()
    p.write_text("spend:\n  total_usd: 3000\n", encoding="utf-8")  # an edit applies on the next read
    assert limits.usd("spend.total_usd") == 3000
    for text in ("tokens:\n  max_scope_by_model:\n    m: admin\n", "validate:\n  max_concurrent: 2\n"):
        _local(tmp_path, text, monkeypatch)
        with pytest.raises(limits.LimitsError, match="spend caps only"):
            limits.load()


def test_a_profiles_file_is_laid_over_the_local_one(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path, "{}\n", monkeypatch)
    _local(tmp_path, "spend:\n  total_usd: 300\n  lanes:\n    audit_usd: 9\n", monkeypatch)
    own = tmp_path / "profile-limits.yaml"
    own.write_text("spend:\n  lanes:\n    audit_usd: 1\n", encoding="utf-8")
    monkeypatch.setattr(limits, "config_path", lambda name, default: own)
    assert limits.usd("spend.lanes.audit_usd") == 1 and limits.usd("spend.total_usd") == 300


def test_a_bad_local_file_is_refused_not_passed_over(tmp_path: Path, monkeypatch) -> None:
    for text in ("spend:\n  total_usd: lots\n", "spend:\n  totl_usd: 5\n", "spend: [\n",
                 "spend:\n  total_usd: 5\nspend:\n  reset_day: 2\n"):  # plain YAML keeps the second block only
        _local(tmp_path, text, monkeypatch)
        with pytest.raises(limits.LimitsError):
            limits.load()
    (tmp_path / "dir").mkdir()
    monkeypatch.setenv(limits.LOCAL_ENV, str(tmp_path / "dir"))
    with pytest.raises(limits.LimitsError, match="can't read"):
        limits.load()


def test_without_a_local_file_the_defaults_apply_quietly(tmp_path: Path, monkeypatch, caplog) -> None:
    monkeypatch.delenv(limits.LOCAL_ENV)
    monkeypatch.setenv("AI_AUDIT_HOST_HOME", str(tmp_path))
    with caplog.at_level(logging.WARNING, logger="auditor.limits"):
        assert limits.usd("spend.total_usd") == 190.0
    assert str(tmp_path) not in caplog.text and "no such file" in limits.source()


def test_a_process_without_a_home_still_reads_its_limits(monkeypatch) -> None:
    """A bare `docker run` of the image: no passwd entry, HOME=/ and no AI_AUDIT_HOST_HOME."""
    monkeypatch.delenv(limits.LOCAL_ENV)
    monkeypatch.delenv("AI_AUDIT_HOST_HOME", raising=False)
    monkeypatch.setenv("HOME", "/")
    assert limits.usd("spend.total_usd") == 190.0


def test_a_local_file_that_is_a_broken_link_is_refused(tmp_path: Path, monkeypatch) -> None:
    """A link out of the mounted directory (a dotfiles checkout) dangles in the API's container."""
    link = tmp_path / "limits.yaml"
    link.symlink_to(tmp_path / "dotfiles" / "limits.yaml")
    monkeypatch.setenv(limits.LOCAL_ENV, str(link))
    with pytest.raises(limits.LimitsError, match="links to a file"):
        limits.load()


def test_a_broken_link_made_after_a_read_without_the_file_is_refused(tmp_path: Path, monkeypatch) -> None:
    """A running API read "no file" and cached the defaults; the link must not pass for that."""
    link = tmp_path / "limits.yaml"
    monkeypatch.setenv(limits.LOCAL_ENV, str(link))
    assert limits.usd("spend.total_usd") == 190.0
    link.symlink_to(tmp_path / "gone.yaml")
    with pytest.raises(limits.LimitsError, match="links to a file"):
        limits.load()


def test_a_local_file_named_but_missing_is_warned_about(tmp_path: Path, monkeypatch, caplog) -> None:
    """A path set in .env reaches the API's container too, where only the default directory is mounted."""
    monkeypatch.setenv(limits.LOCAL_ENV, str(tmp_path / "elsewhere.yaml"))
    with caplog.at_level(logging.WARNING, logger="auditor.limits"):
        assert limits.usd("spend.total_usd") == 190.0
    assert limits.LOCAL_ENV in caplog.text and "elsewhere.yaml" in caplog.text


def test_compose_mounts_the_local_files_directory_read_only() -> None:
    """Without the mount the API runs on the defaults while the host's timers run on the owner's caps."""
    base = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["x-auditor-base"]
    d = os.path.dirname(limits.LOCAL_DEFAULT).replace("~", "${HOME}")
    assert f"{d}:{d}:ro" in base["volumes"]


# A quoted YAML scalar, single or double quoted. Its text is replaced before a '#' is looked for, so a '#' inside a
# value (`reset_day: "#1"`) is not read as a comment.
_QUOTED = re.compile(r""""(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""")
# A YAML comment: '#' at the start of a line, or after whitespace. A '#' inside a word or a URL
# (`url: http://x/#frag`) belongs to the scalar, which is why `"#" in line` was wrong.
_COMMENT = re.compile(r"(?:^|\s)#")


def _has_comment(line: str) -> bool:
    """Whether *line* carries a real YAML comment. A '#' inside a quoted value or a URL is not one, so a key
    whose value holds a '#' is not documented by it."""
    return _COMMENT.search(_QUOTED.sub('""', line)) is not None


def _undocumented(lines: list[str]) -> list[str]:
    """The keys in *lines* with no comment of their own and none on the last non-blank line above them."""
    out: list[str] = []
    for i, line in enumerate(lines):
        m = re.match(r"\s*(\w+):\s*\S", line)
        if not m or line.lstrip().startswith("#"):
            continue
        prev = next((x for x in reversed(lines[:i]) if x.strip()), "")
        if not (_has_comment(line) or prev.lstrip().startswith("#")):
            out.append(m.group(1))
    return out


def test_the_checked_in_file_names_every_key_with_a_comment() -> None:
    lines = REAL.read_text(encoding="utf-8").splitlines()
    flat = limits._flatten(yaml.safe_load("\n".join(lines)), REAL)
    numeric = {k for k in flat if not k.startswith(limits.SCOPE_POLICY)}
    assert numeric == set(limits.SPEC), "config/limits.yaml must list every key, so it documents them all"
    missing = _undocumented(lines)
    assert missing == [], f"no comment says what these keys bound: {', '.join(missing)}"


def test_a_hash_inside_a_quoted_value_or_a_url_is_not_a_comment(tmp_path: Path) -> None:
    """`"#" in line` passed on any '#' on the line, so a value like `"#1"` or `http://x/#frag` read as the comment
    documenting the key. A key whose value holds one and has no comment of its own is undocumented, and is named."""
    p = tmp_path / "limits.yaml"
    p.write_text('spend:\n'
                 '  total_usd: 800  # what it bounds\n'
                 '  reset_day: "2026-12-#1"\n'
                 '  other: http://x/#frag\n', encoding="utf-8")
    lines = p.read_text(encoding="utf-8").splitlines()
    assert _undocumented(lines) == ["reset_day", "other"]
    assert _has_comment("  total_usd: 800  # what it bounds") and not _has_comment("  reset_day: '#1'")


# ── loading ──────────────────────────────────────────────────────────────────

def test_a_missing_file_gives_the_code_defaults_never_uncapped(tmp_path: Path, monkeypatch, caplog) -> None:
    monkeypatch.setattr(limits, "SHARED", tmp_path / "absent.yaml")
    monkeypatch.setattr(limits, "_cache", None)
    with caplog.at_level(logging.WARNING, logger="auditor.limits"):
        caps = SpendLedger(tmp_path / "spend.db").caps()
    assert caps["total"] == 190.0 and caps["audit"] == 15.0 and caps["recurrence"] == 0.0
    assert all(c is not None for c in caps.values())
    pcaps = SpendLedger(tmp_path / "spend.db").provider_caps()
    assert all(c == (0.0 if BY_ID[p].hosted else limits.PROVIDER_DEFAULT) for p, c in pcaps.items())  # #571
    assert set(limits.pack_loop_night_usd().values()) == {None}  # no night budget: no provider runs a session
    assert "absent.yaml" in caplog.text


def test_an_unreadable_limits_file_fails_closed(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-107e0858fe: an existing path that cannot be read (non-FileNotFoundError OSError) must raise."""
    unreadable = tmp_path / "limits.yaml"
    unreadable.mkdir()  # IsADirectoryError is an OSError on every uid (including root in containers)
    monkeypatch.setattr(limits, "SHARED", unreadable)
    with pytest.raises(limits.LimitsError, match="can't read"):
        limits.load()


def test_a_missing_key_takes_its_default_and_null_means_uncapped(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path, "spend:\n  total_usd: null\n  lanes:\n    audit_usd: 2.5\n", monkeypatch)
    caps = SpendLedger(tmp_path / "spend.db").caps()
    assert caps["total"] is None and caps["audit"] == 2.5 and caps["conductor"] == 80.0


@pytest.mark.parametrize("text, says", [
    ("spend:\n  total_usd: lots\n", "must be a number"),
    ("spend:\n  total_usd: -1\n", "at least 0"),
    ("spend:\n  totl_usd: 5\n", "unknown key 'spend.totl_usd'"),
    ("spend:\n  lanes:\n    nightly_usd: 5\n", "unknown key"),
    ("spend:\n  providers:\n    anthropic_usd: 5\n", "unknown key"),  # spend.total_usd is Anthropic's cap
    ("validate:\n  max_concurrent: 0\n", "at least 1"),
    ("validate:\n  max_concurrent: 2.5\n", "whole number"),
    ("validate:\n  max_concurrent: null\n", "can't be null"),
    ("validate:\n  cache_max_gb: 0\n", "more than 0"),
    ("scan:\n  api_run_max_hours: 0\n", "more than 0"),  # never "no limit"
    ("scan:\n  api_run_max_hours: -8\n", "more than 0"),
    ("scan:\n  api_run_max_hours: 8h\n", "must be a number"),
    ("scan:\n  api_run_max_hours: null\n", "can't be null"),
    ("scan:\n  api_run_max_hours: .inf\n", "at most 168"),
    ("scan:\n  api_run_max_hours: .nan\n", "at most 168"),
    ("dedupe:\n  ast_min: 1.5\n", "at most 1"),
    ("dedupe:\n  ast_min: true\n", "must be a number"),
    ("spend:\n  reset_day: 31\n", "at most 28"),
    ("- 5\n", "must be a mapping"),
    ("spend: 5\n", "spend is a section, got 5"),
    ("spend:\n  lanes:\n", "spend.lanes is a section, got None"),  # every key under it commented out
    ("spend: [\n", "not valid YAML"),
])
def test_a_bad_value_is_a_config_error_at_load(tmp_path: Path, monkeypatch, text: str, says: str) -> None:
    _write(tmp_path, text, monkeypatch)
    with pytest.raises(limits.LimitsError, match=re.escape(says)):
        limits.load()


@pytest.mark.parametrize("text", [
    "validate.max_concurrent: 1\nvalidate:\n  max_concurrent: 2\n",
    "validate:\n  max_concurrent: 2\nvalidate.max_concurrent: 1\n",
    "spend.lanes:\n  audit_usd: 1\nspend:\n  lanes:\n    audit_usd: 2\n",
])
def test_a_limit_set_both_dotted_and_nested_is_refused_not_silently_overwritten(tmp_path: Path, monkeypatch,
                                                                                 text: str) -> None:
    _write(tmp_path, text, monkeypatch)
    with pytest.raises(limits.LimitsError, match=r"(validate\.max_concurrent|spend\.lanes\.audit_usd) is set twice"):
        limits.load()


def test_a_moved_tag_limit_is_refused_naming_where_it_went(tmp_path: Path, monkeypatch) -> None:
    """#825: tag.trust_max_age_hours is merge policy now (config/autonomy.yaml). A line left here is refused, never
    read, and the error says where it went."""
    assert "tag.trust_max_age_hours" not in limits.SPEC
    _write(tmp_path, "tag:\n  trust_max_age_hours: 24\n", monkeypatch)
    with pytest.raises(limits.LimitsError, match="moved to config/autonomy.yaml"):
        limits.load()


def test_an_edit_applies_without_a_restart(tmp_path: Path, monkeypatch) -> None:
    p = _write(tmp_path, "validate:\n  max_concurrent: 2\n", monkeypatch)
    assert limits.count("validate.max_concurrent") == 2
    p.write_text("validate:\n  max_concurrent: 12\n", encoding="utf-8")
    assert limits.count("validate.max_concurrent") == 12


def test_a_newer_shared_file_under_a_running_process_leaves_out_only_its_new_keys(tmp_path: Path, monkeypatch, caplog) -> None:
    """2027-01-02: a pull during the night brought the file a key the running pack loop's code didn't know, and ended it."""
    p = _write(tmp_path, "validate:\n  max_concurrent: 5\nspend:\n  total_usd: 12\n", monkeypatch)
    assert limits.count("validate.max_concurrent") == 5
    p.write_text("validate:\n  max_concurrent: 6\n  next_years_limit: 3\nbrand_new:\n  a: 1\nspend:\n  total_usd: 9\n")
    with caplog.at_level(logging.WARNING, logger="auditor.limits"):
        assert limits.count("validate.max_concurrent") == 6 and limits.usd("spend.total_usd") == 9
        limits.load()
    said = [r.getMessage() for r in caplog.records if "left out" in r.getMessage()]
    assert len(said) == 1 and "validate.next_years_limit, brand_new.a" in said[0]  # once, not on every lookup
    assert "validate.next_years_limit" not in limits.load()
    # a limit the newer file renamed keeps its value; a spend cap gone from it takes its default, never an older number
    p.write_text("validate:\n  concurrent_renamed: 6\n")
    assert limits.count("validate.max_concurrent") == 6
    assert limits.usd("spend.total_usd") == limits.SPEC["spend.total_usd"][1]
    # with nothing unknown in it, a limit gone from the file takes its default as always
    p.write_text("{}\n")
    assert limits.count("validate.max_concurrent") == limits.SPEC["validate.max_concurrent"][1]


@pytest.mark.parametrize("case", ["first load", "bad value beside it", "moved key", "not YAML", "local file", "profile file",
                                  "another file"])
def test_an_unknown_key_is_still_refused_everywhere_else(case: str, tmp_path: Path, monkeypatch) -> None:
    new = "validate:\n  next_years_limit: 3\n"
    shared = _write(tmp_path, new if case == "first load" else "validate:\n  max_concurrent: 5\n", monkeypatch)
    local, own = _local(tmp_path, "", monkeypatch), tmp_path / "own.yaml"
    if case == "profile file":
        own.write_text("")
        monkeypatch.setattr(limits, "config_path", lambda *a: own)
    if case != "first load":
        assert limits.count("validate.max_concurrent") == 5
    if case == "another file":  # not the file this process started on, so nothing says it is merely newer
        other = tmp_path / "other.yaml"
        other.write_text(new)
        monkeypatch.setattr(limits, "SHARED", other)
    elif case == "local file":
        local.write_text("spend:\n  next_years_cap: 3\n")
    elif case == "profile file":
        own.write_text(new)
    elif case != "first load":
        shared.write_text({"bad value beside it": new + "  max_concurrent: -1\n",
                           "moved key": new + "tag:\n  trust_max_age_hours: 1\n", "not YAML": new + "a: [\n"}[case])
    for _ in range(2):  # and it stays refused: a failed load is never cached
        with pytest.raises(limits.LimitsError):
            limits.load()


def test_per_provider_caps_reach_the_ledger(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path, "spend:\n  providers:\n    xai_usd: 0.5\n    gemini_usd: null\n", monkeypatch)
    ledger = SpendLedger(tmp_path / "spend.db")
    assert ledger.provider_caps() == {"gemini": None, "xai": 0.5, "openai": 10.0,
                                     "vertex": 0.0, "bedrock": 0.0, "azure": 0.0, "openrouter": 0.0}
    ledger.record("classes", "grok-4.7", 0, 100_000)  # $0.60
    with pytest.raises(BudgetExceeded):
        ledger.check("classes", "grok-4.7")
    ledger.check("classes", "gemini-3.8-flash")  # uncapped provider, lane still has room


def test_a_profiles_file_overrides_key_by_key_but_not_the_shared_bill(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path, "spend:\n  total_usd: 100\n  lanes:\n    audit_usd: 7\n", monkeypatch)
    own = tmp_path / "profile" / "limits.yaml"
    own.parent.mkdir()
    first = "spend:\n  lanes:\n    audit_usd: 1\n"
    own.write_text(first, encoding="utf-8")
    monkeypatch.setattr(limits, "config_path", lambda name, default: own)
    assert limits.usd("spend.lanes.audit_usd") == 1 and limits.usd("spend.total_usd") == 100
    before = own.stat()
    second = "spend:\n  total_usd: 1000\n"
    own.write_text(second + "#" * (len(first) - len(second) - 1) + "\n", encoding="utf-8")
    os.utime(own, ns=(before.st_atime_ns, before.st_mtime_ns))  # same size and mtime: nothing invalidates _cache
    assert own.stat().st_size == len(first)
    limits._cache = None  # so the rejection is read from the file, never from a cached mapping
    with pytest.raises(limits.LimitsError, match="a profile can't set spend.total_usd"):
        limits.load()


def test_a_retired_variable_is_ignored_with_a_warning_naming_it_not_its_value(monkeypatch, caplog) -> None:
    monkeypatch.setenv("AI_AUDIT_BUDGET_TOTAL_USD", "424242")
    monkeypatch.setenv("AI_AUDIT_BUDGET_SOMELANE_USD", "17")
    monkeypatch.setattr(limits, "_warned", set())
    with caplog.at_level(logging.WARNING, logger="auditor.limits"):
        assert limits.usd("spend.total_usd") == 190.0
        limits.load()
    assert caplog.text.count("AI_AUDIT_BUDGET_TOTAL_USD is set but ignored") == 1
    assert f"spend.total_usd in {limits.spend_file()}" in caplog.text  # never the checked-in file: the repo is public
    assert "AI_AUDIT_BUDGET_SOMELANE_USD is set but ignored" in caplog.text
    assert "424242" not in caplog.text


def test_the_nightly_pack_loop_without_a_night_budget_is_skipped(monkeypatch, capsys, tmp_path) -> None:
    import cli
    from auditor import pack_loop

    monkeypatch.setattr(pack_loop, "run", lambda *a, **k: pytest.fail("a run without a night budget"))
    args = argparse.Namespace(nightly=True, budget_usd=None, per_pack_usd=None, limit=None, dry_run=False,
                              until="", claude="")
    cli._run_pack_loop(args, str(tmp_path))
    assert "skipped" in capsys.readouterr().out


def test_the_nightly_pack_loop_caps_each_severity_and_has_no_total(monkeypatch, set_limits, tmp_path) -> None:
    import cli
    from auditor import pack_loop

    seen: dict = {}
    monkeypatch.setattr(pack_loop, "run", lambda *a, **k: seen.update(k) or pack_loop.Report(started_at=""))
    monkeypatch.setattr(pack_loop, "preflight", lambda _b: "ok")
    monkeypatch.setenv("AI_AUDIT_PUBLIC_BASE_URL", "https://x")
    set_limits({"spend.pack_loop_night_usd.anthropic": 10, "spend.pack_loop_night_usd.xai": 2,
                "pack_loop.night_packs_per_severity.anthropic": 7})
    args = argparse.Namespace(nightly=True, budget_usd=None, per_pack_usd=None, limit=None, dry_run=False, until="",
                              claude="claude", stale_days=7, severity=[], repo=[], ids="", ci_only=False, model="",
                              json=True)
    cli._run_pack_loop(args, str(tmp_path))  # never the checkout's reports/: the night-start record is written there
    assert (seen["limit"], seen["budget_usd"]) == (None, 10)
    assert seen["per_severity"] == {"anthropic": 7, "gemini": 20, "xai": 20, "openai": 20, "openrouter": 20}
    assert seen["provider_budgets"] == {"anthropic": 10, "xai": 2, "gemini": None, "openai": None,
                                        "openrouter": None}


def test_pack_loop_until_after_midnight_is_tomorrow(monkeypatch, tmp_path) -> None:
    import datetime as dt
    import cli
    from auditor import pack_loop

    seen: dict = {}
    monkeypatch.setattr(pack_loop, "run", lambda *a, **k: seen.update(k) or pack_loop.Report(started_at=""))
    zone = dt.datetime.now().astimezone().tzinfo
    fixed = dt.datetime(2026, 12, 17, 23, 30, tzinfo=zone)

    class _Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is None else fixed.astimezone(tz)

    monkeypatch.setattr(dt, "datetime", _Clock)
    args = argparse.Namespace(nightly=False, budget_usd=1, per_pack_usd=1, limit=1, dry_run=True, until="06:00",
                              claude="", stale_days=7, severity=[], repo=[], ids="", ci_only=False, model="",
                              json=True, box=None, claim_night=False)
    cli._run_pack_loop(args, str(tmp_path))
    assert (seen["deadline"].day, seen["deadline"].hour, seen["deadline"].minute) == (18, 6, 0)


# ── nothing reads the retired variables ──────────────────────────────────────

CODE = ("auditor", "conductor", "wiki", "scripts", "patterns", "pipelines", "semantic", "copilot", "qa", "ecosystem")


def _code_files() -> list[Path]:
    files = [p for d in CODE for p in (ROOT / d).rglob("*") if p.suffix in {".py", ".sh"}]
    files += [ROOT / "cli.py", ROOT / "docker-compose.yml", *(ROOT / "contrib" / "systemd").rglob("*.service")]
    return [p for p in files if p.is_file() and p != ROOT / "auditor" / "limits.py"]


def test_no_code_reads_a_retired_limit_variable() -> None:
    names = sorted(limits.RETIRED_ENV, key=len, reverse=True)
    pattern = re.compile("|".join(map(re.escape, [*names, limits.RETIRED_PREFIX])))
    hits = [f"{p.relative_to(ROOT)}:{n}: {m.group(0)}" for p in _code_files()
            for n, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1)
            if (m := pattern.search(line))]
    assert hits == [], "a limit lives in config/limits.yaml (auditor/limits.py), not an env var"


def test_env_example_sets_no_retired_limit_variable() -> None:
    keys = [line.split("=", 1)[0].lstrip("# ").removeprefix("export ").strip()
            for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines() if "=" in line]
    assert [k for k in keys if k in limits.RETIRED_ENV or k.startswith(limits.RETIRED_PREFIX)] == []
