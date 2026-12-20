"""The tagging fixture's rc 'aged' refusal must be a state server_tag can produce.

web/e2e/mock.ts serves web/fixtures/trust/tagging.json unchanged as
GET /audit/trust/tagging.json, and the tag-grants page prints each blocking
code's text beside its reasons. server_tag refuses rc (``no_aged_nightly``)
only when no nightly is ``tag_rc_age_nights`` old yet; a code that says the
nightly already is that old cannot sit next to a younger reason.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from auditor.server_tag import CONDITIONS

# Body of GET /audit/trust/tagging.json (web/fixtures/trust/index.json).
FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "trust" / "tagging.json"

_NIGHTS = re.compile(r"(\d+)\s+nights?")
# A positive claim that the nightly has already reached the age that would pass the gate.
_ALREADY_AGED = re.compile(r"(?<!no )(?<!not )at least (\d+) nights? old")


def test_rc_aged_refusal_matches_server_tag() -> None:
    body = json.loads(FIXTURE.read_text(encoding="utf-8"))
    rc_levels = [level for repo in body["repos"] for level in repo["levels"]
                 if level["level"] == "rc" and not level["would_tag"]]
    assert rc_levels, "the fixture no longer shows a blocked rc"
    # The refusal server_tag records: no nightly is tag_rc_age_nights old yet.
    assert "nights old" in CONDITIONS["no_aged_nightly"]
    for level in rc_levels:
        aged = [c for c in level["codes"] if c["code"] in ("aged", "no_aged_nightly")]
        assert aged, level["codes"]
        reasons = " ".join(level["reasons"])
        reason_ages = [int(n) for n in _NIGHTS.findall(reasons)]
        assert reason_ages, reasons
        for code in aged:
            text = code["text"]
            claimed = _ALREADY_AGED.search(text)
            assert claimed is None, (
                f"{code['code']!r} says the nightly is already {claimed.group(1) if claimed else '?'} "
                f"nights old, but server_tag blocks rc only when no nightly is that old yet "
                f"({CONDITIONS['no_aged_nightly']}); reason: {reasons}"
            )
            required = [int(n) for n in _NIGHTS.findall(text)]
            assert required, text
            # Same comparison as server_tag._rc: days >= tag_rc_age_nights passes, younger refuses.
            assert all(age < min(required) for age in reason_ages), (text, reasons)
