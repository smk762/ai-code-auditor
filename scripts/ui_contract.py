#!/usr/bin/env python3
"""Write the web app's API contract, or hold a running API to it.

    python scripts/ui_contract.py                      # write web/openapi.json (then: cd web && npm run api:types)
    python scripts/ui_contract.py --check              # exit 1 if it is out of date
    python scripts/ui_contract.py --live http://127.0.0.1:8765 [path ...]
        # GET each route (default: every one that needs no parameter) and check the answer against its model

``--live`` only reads. Run it before changing a model: real data has shapes the fixtures don't.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests

from auditor import ui_contract
from auditor.audit_api import app

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "web" / "openapi.json"


def text() -> str:
    return json.dumps(ui_contract.document(app), indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def live(base: str, paths: list[str]) -> int:
    if not paths:
        paths = [r.path for r in ui_contract.ui_routes(app)
                 if "GET" in r.methods and "{" not in r.path
                 and not any(p.field_info.is_required() for p in r.dependant.query_params)]
    bad = 0
    for path in paths:
        route = ui_contract.route_for(app, "GET", path.split("?", 1)[0])
        if route is None:
            print(f"?? {path}: no such route")
            bad += 1
            continue
        r = requests.get(base.rstrip("/") + path, timeout=120)
        problem = f"HTTP {r.status_code}" if r.status_code != 200 else ui_contract.mismatch(route, r.json())
        print(f"{'ok' if not problem else 'XX'} {path}{': ' + problem if problem else ''}")
        bad += bool(problem)
    return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--live", metavar="URL")
    ap.add_argument("paths", nargs="*")
    args = ap.parse_args()
    if args.live:
        return live(args.live, args.paths)
    want = text()
    if args.check:
        if not TARGET.is_file() or TARGET.read_text(encoding="utf-8") != want:
            print("web/openapi.json is out of date: run python scripts/ui_contract.py, then npm run api:types in web/")
            return 1
        return 0
    TARGET.write_text(want, encoding="utf-8")
    print(f"wrote {TARGET.relative_to(ROOT)}: {len(ui_contract.ui_routes(app))} routes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
