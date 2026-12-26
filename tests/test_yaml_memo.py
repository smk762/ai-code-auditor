"""The test process's YAML memo (tests/yaml_memo.py, installed by conftest) reads what PyYAML reads."""
from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
import yaml

from tests import yaml_memo

TEXT = "a: 1\nb: &x [x, 2.5, null, true]\nc: *x\nwhen: 2026-12-15\n"
EXPECTED = {"a": 1, "b": ["x", 2.5, None, True], "c": ["x", 2.5, None, True], "when": date(2026, 12, 15)}


def test_each_caller_gets_its_own_copy_of_what_the_parser_reads() -> None:
    assert yaml.safe_load is yaml_memo.safe_load
    first, again = yaml.safe_load(TEXT), yaml.safe_load(TEXT)
    assert first == again == EXPECTED
    assert first is not again and first["b"] is not again["b"]
    assert first["b"] is first["c"] and again["b"] is again["c"]  # an alias is one object, as the parser builds it
    first["b"].append("first-only")
    again["b"].append("changed")
    third = yaml.safe_load(TEXT)
    assert third == EXPECTED and third is not first and third is not again and third["b"] is third["c"]


def test_a_file_is_read_again_and_an_error_is_raised_every_time(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    for value in ("a: 1\n", "a: 2\n", "a: 2\n"):
        p.write_text(value, encoding="utf-8")
        with p.open(encoding="utf-8") as f:
            assert yaml.safe_load(f) == {"a": int(value[3])}
    p.write_text("a: [1\n", encoding="utf-8")
    for _ in range(2):
        with p.open(encoding="utf-8") as f, pytest.raises(yaml.YAMLError, match="c.yaml"):
            yaml.safe_load(f)
    p.write_bytes(b"a: \xff\n")
    for _ in range(2):
        with p.open(encoding="utf-8") as f, pytest.raises(UnicodeDecodeError):
            yaml.safe_load(f)
