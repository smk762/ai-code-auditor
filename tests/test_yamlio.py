"""``yamlio.safe_load_unique``: two keys are the same key when the loader builds the same value from them."""
from __future__ import annotations

import pytest
import yaml

from auditor import yamlio

SAME_KEY = ("yes: 1\ntrue: 2\n", "~: 1\nnull: 2\n", "0x1F: 1\n31: 2\n", "1: a\ntrue: b\n", "1.0: a\n1: b\n",
            "a: 1\n'a': 2\n", "top:\n  On: 1\n  on: 2\n", "? [a, {x: 1, x: 2}]\n: v\n")
DIFFERENT_KEYS = ("'yes': 1\ntrue: 2\n", "'31': 1\n31: 2\n", "a: 1\nA: 2\n", "base: &b {x: 1}\nother:\n  <<: *b\n  y: 2\n",
                  "'null': 1\n~: 2\n")


@pytest.mark.parametrize("text", SAME_KEY)
def test_keys_that_load_as_one_value_are_given_twice(text: str) -> None:
    with pytest.raises(yaml.YAMLError, match="is given twice"):
        yamlio.safe_load_unique(text)


@pytest.mark.parametrize("text", DIFFERENT_KEYS)
def test_keys_that_load_as_different_values_are_kept(text: str) -> None:
    assert yamlio.safe_load_unique(text) == yaml.safe_load(text)
