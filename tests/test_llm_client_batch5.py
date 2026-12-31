"""A findings array survives other brackets around it in the model's output."""
from __future__ import annotations

from typing import Any

import pytest

import auditor.llm_client as lc

F = [{"title": "x"}]
CUT = '[{"type": "bug", "title": "x", "description": "returns %s on error", "recommendation": "rai'  # at max_tokens


@pytest.mark.parametrize("raw,expected", [
    ('{"findings": [{"title": "x"}], "notes": []}', F),
    ('{"notes": [], "findings": [{"title": "x"}]}', F),
    ('See items[0] in the loop.\n```json\n[{"title": "x"}]\n```', F),
    ('Line [12] is wrong:\n[{"title": "x"}]', F),
    ('[{"title": "x"}]\nAlso check foo[1].', F),
    ('Nothing found: [] (checked a[0])', []),
    ('[{"title": "x"}]', F),
    ('{"note": "nothing"}', None),
    ("no array here", None),
    # a bracket inside a findings array that can't be read is not the answer
    (CUT % "[]", None),
    (CUT % "rows[0]", None),
    (CUT % "[{}]", None),
    ("Here is the review:\n```json\n" + CUT % "[]", None),
    ('{"findings": ' + CUT % "[]", None),
    ('[{"title": "a", "lines": [3], "related": [{"line": 4}]}, {"title": "b"', None),
    ('[{"title": "he said "items[0]" twice"}]', None),
    ('[{"title": "a" "refs": [{"file": "a.py"}]}]', None),
    ('[{"title": "a\nb", "refs": [{"file": "a.py"}]}]', None),
    ('[{"title": "a"}}, {"title": "b", "refs": [{"file": "a.py"}]}]', None),
    ('{"findings": [{"title": "a" "refs": [{"file": "a.py"}]}]}', None),
    # and a whole one beside it still is
    ('[{"title": "a" "refs": [{"file": "a.py"}]}]\nFixed:\n[{"title": "x"}]', F),
    ('{"findings": [{"title": "a" oops}]}\n{"findings": [{"title": "x"}]}', F),
    ('As [{...}] was asked for:\n[{"title": "x"}]', F),
    ('First try: [{"title": "x" oops}]\nFixed:\n[{"title": "x"}]', F),
    ('```json\n[{"title": "x"}]\n```\nThat covers [{"tit', F),
    ('[{"title": "returns [] or rows[0]"}]', [{"title": "returns [] or rows[0]"}]),
], ids=["wrapper_two_arrays", "wrapper_findings_second", "prose_bracket_then_fence", "prose_bracket_before",
        "trailing_bracket", "empty_array_in_prose", "plain", "object_without_array", "prose_only",
        "cut_empty", "cut_index", "cut_objects", "cut_fenced", "cut_wrapped", "cut_between_strings", "malformed",
        "nested_after_a_missing_comma", "nested_after_a_raw_newline", "nested_after_an_extra_brace", "nested_in_a_wrapper",
        "a_broken_try_with_a_nested_list", "a_broken_wrapper_first",
        "placeholder_first", "a_broken_try_first", "cut_after_the_array", "brackets_in_a_whole_finding"])
def test_the_findings_array_is_found_among_other_brackets(raw: str, expected: Any) -> None:
    assert lc._extract_json_array(raw) == expected
