#!/usr/bin/env python3
"""Check a PR body against the v1 structured schema (.github/workflows/pr-schema.yml, #1458).

    python3 scripts/check_pr_schema.py --body-file pr.md [--draft] [--label ...] [--commit-msg ...] [--strict]

Advisory by default (exits 0 while printing errors/warnings so existing or external PRs are not blocked
during rollout). Pass ``--strict`` to exit 1 when errors are present.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auditor import github_schema


def _read_github_event(path: Path) -> tuple[str, bool, list[str]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return "", False, []
    pr = raw.get("pull_request") or {}
    # Treat malformed/non-PR payloads as an empty PR rather than crashing the
    # advisory check while dereferencing an unexpected JSON value.  GitHub's
    # normal payload is a mapping; this also makes replaying a minimal fixture
    # useful for local validation.
    if not isinstance(pr, dict):
        return "", False, []
    body = str(pr.get("body") or "")
    is_draft = bool(pr.get("draft"))
    raw_labels = pr.get("labels") or []
    if not isinstance(raw_labels, (list, tuple)):
        raw_labels = []
    labels = [str(lb.get("name")) for lb in raw_labels if isinstance(lb, dict) and lb.get("name")]
    return body, is_draft, labels


def format_report(res: github_schema.ValidationResult) -> str:
    status = "PASS" if res.ok else "ADVISORY FAIL"
    ver = f"v{res.version}" if res.version is not None else "legacy/unstructured"
    lines = [f"### PR Schema Check ({status}, {ver})"]
    if res.errors:
        lines.append("")
        lines.append("**Errors:**")
        lines.extend(f"- {e}" for e in res.errors)
    if res.warnings:
        lines.append("")
        lines.append("**Warnings:**")
        lines.extend(f"- {w}" for w in res.warnings)
    if res.ok and not res.warnings:
        lines.append("")
        lines.append("All required at-a-glance schema fields and cross-checks passed.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate a PR body against github_schema v1 (#1458)")
    parser.add_argument("--event", default="", help="Path to GitHub Actions event JSON ($GITHUB_EVENT_PATH)")
    parser.add_argument("--body-file", default="", help="Path to a markdown file holding the PR body")
    parser.add_argument("--draft", action="store_true", help="Treat the PR as a draft (with --body-file)")
    parser.add_argument("--label", action="append", default=[], help="PR label (repeatable, with --body-file)")
    parser.add_argument("--commit-msg", action="append", default=[], help="Commit message (repeatable)")
    parser.add_argument("--strict", action="store_true", help="Exit 1 on schema errors (default: advisory exit 0)")
    args = parser.parse_args(argv)

    if args.event:
        body, is_draft, labels = _read_github_event(Path(args.event))
    elif args.body_file:
        body = Path(args.body_file).read_text(encoding="utf-8")
        is_draft = bool(args.draft)
        labels = list(args.label)
    else:
        body = sys.stdin.read()
        is_draft = bool(args.draft)
        labels = list(args.label)

    res = github_schema.validate_pr_body(
        body,
        is_draft=is_draft,
        labels=labels,
        commit_messages=args.commit_msg,
    )
    report = format_report(res)
    print(report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as fh:
            fh.write(report + "\n")
    if args.strict and not res.ok:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
