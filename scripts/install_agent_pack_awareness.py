#!/usr/bin/env python3
"""Install agent-pack awareness (AGENTS.md section, .cursor rule, write-time guard hook) into ecosystem repos.

Usage:
    python scripts/install_agent_pack_awareness.py [--dry-run] [--repo NAME | --path DIR ... [--name REPO]] [--api-base URL]
                                                   [--force] [--no-guard-hook | --hook-only]

Targets the working checkouts at ~/<name> of the scanned repos (or --path), never a scan mirror.

Local files only — never runs git in the target repos. The guard hook goes into each repo's untracked
.claude/settings.local.json and runs this interpreter (so run it from the venv with ai-audit installed).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auditor.pack_awareness import (  # noqa: E402
    BASE_URL_VAR,
    DEFAULT_API_BASE,
    base_url_source,
    install_all,
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="Show what would change; write nothing")
    ap.add_argument("--repo", default="", metavar="NAME", help="Install into a single ecosystem repo")
    ap.add_argument("--config", default=None, help="Ecosystem config path (default: config/ecosystem.yaml)")
    ap.add_argument("--api-base", default="", metavar="URL",
                    help=f"Audit API base written into the files (default: literal {DEFAULT_API_BASE}, which agents read from their environment or the Argus suite file)")
    ap.add_argument("--force", action="store_true",
                    help="Overwrite an existing user-authored agent-coding-packs.mdc (no marker)")
    ap.add_argument("--path", action="append", default=[], metavar="DIR",
                    help="Install into this checkout instead of ~/<name> per scanned repo (repeatable); the repo "
                         "name comes from its origin remote, else the directory name")
    ap.add_argument("--name", default="", metavar="REPO",
                    help="The repo name to write for a single --path (overrides the origin remote)")
    hook = ap.add_mutually_exclusive_group()
    hook.add_argument("--no-guard-hook", action="store_true",
                      help="Leave .claude/settings.local.json alone (no write-time guard hook)")
    hook.add_argument("--hook-only", action="store_true",
                      help="Install only the write-time guard hook; leave AGENTS.md, rules and templates alone")
    args = ap.parse_args(argv)
    if args.path and args.repo:
        ap.error("--repo and --path are alternatives")
    if args.name and len(args.path) != 1:
        ap.error("--name needs exactly one --path")

    try:
        results = install_all(
            ecosystem_config=args.config, repo=args.repo, api_base=args.api_base,
            dry_run=args.dry_run, force=args.force, guard_hook=not args.no_guard_hook,
            hook_only=args.hook_only, paths=args.path, name=args.name,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    changed = 0
    for r in results:
        if r.skipped:
            print(f"- {r.repo}: skipped ({r.skipped}: {r.path})")
            continue
        changed += r.changed
        print(f"- {r.repo} ({r.path})")
        for a in r.actions:
            print(f"    {a}")
    mode = "dry-run" if args.dry_run else "installed"
    print(f"\n{mode}: {len(results)} repo(s) considered, {changed} with changes")
    if not args.api_base:
        print(base_url_note(base_url_source()))
    return 0


def base_url_note(source: str) -> str:
    """Where agents on this host will read the API base, or what to do when they can't (#277). Names only."""
    if source:
        return f"{BASE_URL_VAR} for agents: {source}"
    return (f"note: {BASE_URL_VAR} is set neither in the environment, nor in the env block of "
            f"~/.claude/settings.json, nor in an Argus suite file, so agents following these instructions will "
            f"ask for it. Set it in one of those (python -m argus_cortex.settings --init creates "
            f"~/.config/argus/suite.env) before dropping it from repos' .env files.")


if __name__ == "__main__":
    raise SystemExit(main())
