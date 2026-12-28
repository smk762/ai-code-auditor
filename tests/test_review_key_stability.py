"""A change that alters the review cache keys re-reviews every unit of every repo the next night.

The nightly scan's cache key is the provider, model, effort, scan prompt, repo, path, symbol and the unit's
normalised code (``auditor/llm_cache.review_key``). The 2026-11-21 chunker fixes changed how every unit is cut,
and the next night re-reviewed 8,594 units for about $40, unpriced. This test pins the keys of a frozen corpus:
if it fails, the change would do the same. Price it, record it, and only then refresh the snapshot with that recorded change:

    ai-audit harness-change add --component other --change "<what re-keys>" ... --spend-lane audit_batch
    python tests/test_review_key_stability.py --update --harness-change <change-id>

The updater reads the append-only harness-change log; an unrecorded refresh is a violation.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CORPUS = ROOT / "tests" / "fixtures" / "review_keys"
SNAPSHOT = CORPUS / "keys.json"
# Location-independent: the scan reads every repo from ~/mirrors/<name>, so the corpus poses as one.
MIRROR = Path("/home/scan/mirrors/demo")
# For the failure message: the scan's size and its measured cost per review on 2026-12-01 (6,363 reviews,
# $29.76). `ai-audit budget` shows today's figures.
PRODUCTION_UNITS = 27_000
USD_PER_REVIEW = 0.0047


def current_keys(monkeypatch: pytest.MonkeyPatch | None = None) -> dict[str, str]:
    from auditor.chunker import units_from_text
    from auditor.config import ModelProviderConfig
    from auditor.llm_client import LLMClient

    client = LLMClient(provider_config=ModelProviderConfig(provider="anthropic", model="claude-opus-5-5", endpoint=""))
    client.effort = "medium"  # what the nightly timer passes (contrib/systemd/user/ai-audit-batch-review.service)
    keys = {}
    for src in sorted(p for p in CORPUS.iterdir() if p.suffix in (".py", ".ts")):
        for unit in units_from_text("demo", MIRROR / src.name, src.read_text(encoding="utf-8")):
            keys[f"{src.name}::{unit.symbol}"] = client.cache_key(unit)
    return keys


def test_the_review_cache_keys_are_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_AUDIT_LLM_PROMPT", raising=False)  # the production default prompt
    keys = current_keys()
    pinned = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    changed = sorted(k for k in keys.keys() | pinned.keys() if keys.get(k) != pinned.get(k))
    if changed:
        share = len(changed) / max(len(keys | pinned), 1)
        pytest.fail(
            f"{len(changed)} of {len(keys | pinned)} corpus units would be reviewed again ({share:.0%}): {changed[:6]}. "
            f"At that share the nightly scan re-reviews about {share * PRODUCTION_UNITS:,.0f} units, "
            f"roughly ${share * PRODUCTION_UNITS * USD_PER_REVIEW:,.0f} (at ${USD_PER_REVIEW} a review). "
            "Record the change with its expected spend (ai-audit harness-change add ... --spend-lane audit_batch), "
            "then run `python tests/test_review_key_stability.py --update --harness-change <change-id>`.")


def test_snapshot_update_requires_a_recorded_harness_change(monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import harness_changes

    monkeypatch.setattr(harness_changes, "load", list)
    monkeypatch.setattr(sys.modules[__name__], "current_keys", dict)
    with pytest.raises(SystemExit, match="recorded harness change"):
        update_snapshot("hc-missing")


def test_the_corpus_covers_the_shapes_the_chunker_cuts() -> None:
    keys = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert any(k.startswith("client.ts::") for k in keys)  # a whole-file unit
    assert sum(k.startswith("service.py::") for k in keys) >= 5  # module code, functions, a class, methods


def update_snapshot(change_id: str) -> None:
    """Refresh only for a change already recorded in the append-only harness log."""
    from auditor.harness_changes import load

    if not change_id or change_id not in {row["id"] for row in load() if row.get("id")}:
        raise SystemExit("--harness-change must name a recorded harness change")
    import os

    os.environ.pop("AI_AUDIT_LLM_PROMPT", None)
    SNAPSHOT.write_text(json.dumps(current_keys(), indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {SNAPSHOT}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--update", action="store_true")
    parser.add_argument("--harness-change", default="")
    args = parser.parse_args()
    if args.update:
        update_snapshot(args.harness_change)
