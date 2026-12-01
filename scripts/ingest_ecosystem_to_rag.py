#!/usr/bin/env python3
"""Push ecosystem architectural knowledge into the RAG ingest service.

This feeds the agent-composer copilot with structured knowledge about the stack
so it can answer cross-repo questions without hallucinating.  Run this once after
a significant architecture change, or as part of the nightly pipeline.

Usage:
    python scripts/ingest_ecosystem_to_rag.py [--dry-run]

Environment variables:
    RAG_INGEST_URL          Ingest endpoint (default: http://127.0.0.1:9050/ingest).
                            ``MIMIRI_URL`` is honoured as a deprecated alias.
    INGEST_SHARED_SECRET    HMAC secret matching the ingest service config.
    AI_AUDIT_RAG_COLLECTION The collection the shared RAG client writes to (default: ``rag_collection``
                            in ecosystem.yaml, audit_docs). The generic ``QDRANT_COLLECTION`` that
                            agent-composer's services use is ignored: an empty or shared value must
                            not redirect or break this ingest.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auditor.env_loader import load_env_file
load_env_file()

import requests

from auditor.ecosystem_briefing import _ENDPOINT_SKIP_DIRS, build_ecosystem_overview, build_repo_briefing, _get_repo_roles
from auditor.config import load_ecosystem_config
from ecosystem.api_mapper import discover_api_endpoints
from ecosystem.graph_builder import GraphBuilder
from auditor.repo_resolver import resolve_repo_path, resolve_scan_root

_DEFAULT_INGEST_URL = "http://127.0.0.1:9050/ingest"
_DEFAULT_COLLECTION = "audit_docs"
# tests and fixtures declare fake routes (``GET /a``, f-string formats); they are not the repo's API
_TEST_DIRS = frozenset({"tests", "test", "testing", "fixtures", "__fixtures__"})
_TEST_FILE = re.compile(r"^(test_.*|.*_test|conftest)\.py$")
_REPO_BRIEFING_CHARS = 4000
_REPO_DOC_MAX_CHARS = 6000  # briefing plus its endpoint list


def _with_endpoints(briefing: str, endpoints: list[str], max_chars: int = _REPO_DOC_MAX_CHARS) -> str:
    """Append the endpoint list, keeping the whole document within ``max_chars``.

    Endpoints that do not fit are summarised as "… and N more"."""
    unique = sorted(set(endpoints))
    if not unique:
        return briefing
    doc = briefing + "\n\nAll discovered endpoints:"
    for i, endpoint in enumerate(unique):
        line = f"\n  {endpoint}"
        more = f"\n  … and {len(unique) - i - 1} more" if i < len(unique) - 1 else ""
        if len(doc) + len(line) + len(more) > max_chars:
            return doc + f"\n  … and {len(unique) - i} more"
        doc += line
    return doc


def _target(cfg) -> tuple[str, str]:
    """(ingest URL, collection). Config first; env vars override only when set and non-empty."""
    url = os.getenv("RAG_INGEST_URL") or os.getenv("MIMIRI_URL") or cfg.rag_ingest_url  # MIMIRI_URL: deprecated
    # cfg.rag_collection already honours AI_AUDIT_RAG_COLLECTION, the variable the RAG client sends
    return url, (cfg.rag_collection or "").strip() or _DEFAULT_COLLECTION


def _endpoint_files(scan_root: Path) -> list[Path]:
    """The repo's own .py files: env/build dirs pruned before descending, tests and fixtures left out."""
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(scan_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _ENDPOINT_SKIP_DIRS and d not in _TEST_DIRS)
        files.extend(Path(dirpath) / n for n in sorted(filenames) if n.endswith(".py") and not _TEST_FILE.match(n))
    return files


def _ingest_document(
    url: str,
    secret: str,
    collection: str,
    doc_id: str,
    text: str,
    metadata: dict,
    dry_run: bool,
) -> bool:
    """One document through the shared client (current rag-ingest protocol: docs + nonce + signature)."""
    from auditor.rag_client import post_documents

    client_collection = os.getenv("AI_AUDIT_RAG_COLLECTION", "audit_docs")  # what post_documents sends
    if collection != client_collection:
        print(f"  ERROR {doc_id}: collection {collection!r} requested, but the RAG client writes to "
              f"{client_collection!r} (set AI_AUDIT_RAG_COLLECTION instead); not sent")
        return False
    if dry_run:
        print(f"  [dry-run] Would POST {len(text)} chars → {doc_id}")
        return True
    kind = metadata.get("kind") or metadata.get("type") or "ecosystem"
    tags = [f"kind:{kind}"] + ([f"repo:{metadata['repo']}"] if metadata.get("repo") else [])
    r = post_documents([{"id": doc_id, "title": metadata.get("title") or doc_id, "text": text}], tags=tags, url=url)
    if not r.get("ingested"):
        print(f"  ERROR ingesting {doc_id}: {r.get('status_code', '')} {r.get('error', '')}")
        return False
    return True


def main() -> None:
    from auditor.profile import refuse

    refuse("ingesting the suite's ecosystem docs")  # they describe the suite, not a profile's repos
    parser = argparse.ArgumentParser(description="Ingest ecosystem docs into the RAG ingest service.")
    parser.add_argument("--dry-run", action="store_true", help="Print what would be sent without posting.")
    args = parser.parse_args()

    cfg = load_ecosystem_config()

    # Config-first: ecosystem.yaml defines the isolated collection and URL.
    url, collection = _target(cfg)
    secret = os.getenv("INGEST_SHARED_SECRET", "")

    print(f"Target: {url}  collection: {collection}")

    if not secret and not args.dry_run:
        sys.exit("INGEST_SHARED_SECRET is required (set in env or .env file).")
    graph = GraphBuilder(cfg.graph_db_path)

    ok = 0
    fail = 0

    # 1. Ecosystem overview — one document describing the whole stack
    print("Ingesting ecosystem overview …")
    overview = build_ecosystem_overview(max_chars=8000)
    if _ingest_document(url, secret, collection, "ecosystem::overview", overview,
                        {"type": "architecture", "scope": "ecosystem"}, args.dry_run):
        ok += 1
    else:
        fail += 1

    # 2. Per-repo briefings
    roles = _get_repo_roles()
    for repo in cfg.repos:
        print(f"Ingesting briefing for {repo.name} …")
        repo_path = resolve_repo_path(repo)
        briefing = build_repo_briefing(repo.name, repo_path, graph=graph, max_chars=_REPO_BRIEFING_CHARS)

        # Append endpoint list if the repo is available. Honour subpath so
        # the briefing only includes APIs from areas the rest of the auditor
        # pipeline scans (excludes vendored / scoped-out subdirectories).
        endpoints: list[str] = []
        scan_root = resolve_scan_root(repo)
        if scan_root.exists():
            for py_file in _endpoint_files(scan_root):
                endpoints.extend(discover_api_endpoints(py_file))

        briefing = _with_endpoints(briefing, endpoints)

        meta = {
            "type": "repo_briefing",
            "repo": repo.name,
            "label": roles.get(repo.name, {}).get("label", ""),
        }
        if _ingest_document(url, secret, collection, f"ecosystem::{repo.name}", briefing, meta, args.dry_run):
            ok += 1
        else:
            fail += 1

    graph.close()
    print(f"\nDone. {ok} documents ingested, {fail} failed.")
    if fail:
        sys.exit(1)


if __name__ == "__main__":
    main()
