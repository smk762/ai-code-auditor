"""README.md and the commands page match the code and hold nothing private (#162)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from scripts import update_readme_cli as gen

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
DEPLOYMENT = (ROOT / "docs" / "deployment.md").read_text(encoding="utf-8")
COMMANDS = gen.DOC.read_text(encoding="utf-8")


def test_commands_page_matches_the_cli() -> None:
    assert gen.render(COMMANDS) == COMMANDS, "run python scripts/update_readme_cli.py"


def test_a_missing_or_stale_command_is_noticed() -> None:
    row = next(line for line in COMMANDS.splitlines() if line.startswith("| `ai-audit trust`"))
    removed = COMMANDS.replace(row + "\n", "")
    added = COMMANDS.replace(row, row + "\n| `ai-audit gone` | removed |")
    assert row not in removed.splitlines() and "| `ai-audit gone`" in added
    for changed in (removed, added):
        rendered = gen.render(changed)
        assert rendered != changed  # secondary: any difference is not enough on its own
        # The regenerated table is the CLI's command set: a removed row comes back, an extra one is dropped.
        assert row in rendered.splitlines()
        assert "| `ai-audit gone`" not in rendered


def test_the_table_lists_nested_commands() -> None:
    assert "| `ai-audit eval trust` |" in gen.table()


def test_missing_markers_are_an_error() -> None:
    with pytest.raises(ValueError):
        gen.render("no markers")


@pytest.mark.parametrize("text", [README, DEPLOYMENT, COMMANDS], ids=["README", "deployment", "commands"])
def test_no_private_addresses_or_home_paths(text: str) -> None:
    private = r"\b(?:10\.\d+|192\.168|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d+\.\d+\b"
    assert not re.findall(private, text)
    assert not re.findall(r"/home/\w+", text)
    assert not re.findall(r"[\w.+-]+@[\w-]+\.(?!invalid\b)\w+", text)  # an email address


def test_readme_names_no_scanned_repo_or_internal_host() -> None:
    mirrors = yaml.safe_load((ROOT / "config" / "repo_mirrors.yaml").read_text(encoding="utf-8"))["mirrors"]
    names = {m["name"] for m in mirrors} - {"ai-code-auditor"}
    names |= {"mithrandir", "jarrah", "gothmog", "mimiri"}
    found = [n for n in sorted(names) for text in (README, COMMANDS)
             if re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", text, re.IGNORECASE)]
    assert not found


def test_quick_start_names_semgrep_metrics_and_rule_fetch_and_disables_them() -> None:
    """The quick start must not claim the scan makes no network calls while leaving semgrep's metrics and
    registry rule fetch enabled, or while a token still makes repo-run list pull requests."""
    start = README.split("## Quick start", 1)[1].split("\n## ", 1)[0]
    assert "makes no network calls other than" not in start
    assert "SEMGREP_SEND_METRICS=off" in start
    assert "SEMGREP_ENABLE_VERSION_CHECK=0" in start
    assert 'AI_AUDIT_SEMGREP_CONFIG="$PWD/config/semgrep-local.yaml"' in start
    assert "metrics" in start and "rule fetch" in start
    assert "lists pull requests" in start
    assert "unset GITHUB_TOKEN GH_TOKEN AI_AUDIT_GITHUB_TOKEN" in start
    table = README.split("## What data leaves the machine", 1)[1].split("\n## ", 1)[0]
    assert "--config=auto`, which fetches rules from and reports metrics" not in table
    assert "p/default" in table


def test_local_links_and_images_exist() -> None:
    for text, base in ((README, ROOT), (DEPLOYMENT, ROOT / "docs")):
        for target in re.findall(r"\]\(([^)#\s]+)", text):
            if "://" not in target:
                assert (base / target).exists(), target


def test_merge_app_bypass_is_pull_requests_only_and_the_push_gap_is_stated() -> None:
    """The App holds Contents write, so a bypass "always" lets it push to dev past the route (pack 826ff248b3)."""
    section = DEPLOYMENT.split("## Server-side merge", 1)[1].split("\n## ", 1)[0]
    bypass = next(line for line in section.splitlines() if line.startswith("- **Bypass list**"))
    assert "always" not in bypass and "pull requests only" in bypass
    gap = section.split("A known gap:", 1)[1]
    assert "direct push" in gap and "reconciliation" in gap and "merges" in gap


def test_deployment_does_not_call_the_route_the_only_way_into_dev() -> None:
    """The owner's admin bypass, classic protection and an unset merge identity all sit outside the route, so the
    section must say "automated" and list each of those paths with how it is detected (pack e62b64e60e)."""
    section = DEPLOYMENT.split("## Server-side merge", 1)[1].split("\n## ", 1)[0]
    assert "only automated way into `dev`" in section
    assert "only way into `dev`" not in section
    assert section.count("only automated way") == 1
    outside = section.split("What is not the route", 1)[1]
    assert "admin bypass" in outside and "Classic branch protection" in outside
    assert "direct push" in outside
    assert "AI_AUDIT_MERGE_IDENTITY" in outside and "nothing alerts" in outside


def test_trust_results_are_a_dated_snapshot_with_its_command_not_live_status() -> None:
    """The gate table is one dated evaluation whose report is not published, so the README must say so and
    name the command that regenerates it (pack 384d37328c). A refreshed snapshot changes its date in every place."""
    assert "**Current results**" not in README
    summary = README.split("**Results on one date, not live status:**", 1)[1].split("\n\n", 1)[0]
    stamp = r"\b20\d\d-\d\d-\d\d \d\d:\d\d UTC"
    dates = set(re.findall(stamp, summary))
    assert "ai-audit eval trust" in summary and len(dates) == 1
    assert "not published" in summary
    section = README.split("## How it checks itself", 1)[1].split("\n## ", 1)[0]
    head = section.split("| Gate |", 1)[0]
    assert "Snapshot, not live status" in head
    assert set(re.findall(stamp, head)) == dates
    assert "regenerate with `ai-audit eval trust`" in head
    assert "cannot be rebuilt from this repository" in head


def test_go_and_cargo_network_opt_in_is_stated_as_keeping_the_file_sandbox() -> None:
    """The network switch lifts only the network namespace for go/cargo test: Landlock still confines them
    (``validator._exec_confined``, ``netns.plan_for``). The README must not say they run with no sandbox
    (pack ebd7b6d05b)."""
    row = next(line for line in README.splitlines() if line.startswith("| Patch validation |"))
    go = row.split("`go test` and `cargo test`", 1)[1].split(". ", 1)[0]
    assert "no sandbox" not in go
    assert "Landlock" in go and "AI_AUDIT_VALIDATE_FS=allow" in go
