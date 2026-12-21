"""#557: the API image and CI must compute the same review cache keys.

The API container reviews code (merge refresh, diff audit) into ``index/llm_review_cache.db``, the cache the
host's nightly scan shares, and the key holds the unit's code tokenised by the running interpreter
(``llm_cache.normalise_code``). Python 3.12 tokenises f-strings into parts (PEP 701), so on 3.11 every unit
with an f-string (about a fifth of the scanned Python units) gets another key: a review cached on one side
never hits on the other. CI pins the keys of a frozen corpus on its own Python (``test_review_key_stability``),
so the image runs CI's version, and both are 3.12 or newer, where 3.12 and 3.13 (the host's) agree. The project's
own floor (``requires-python``, mypy's target) is 3.12 too, so a host install on 3.11 is refused rather than keying
the cache its own way.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _image_python() -> str:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    [v] = re.findall(r"^ARG PYTHON_VERSION=(\d+\.\d+)\s*$", text, re.M)
    return v


def test_the_image_runs_the_python_ci_pins_the_review_keys_on() -> None:
    from auditor.validator import ci_python

    ci = ci_python(ROOT)
    assert ci, "the CI workflows no longer name one Python version: pin one, and the image's beside it"
    image = _image_python()
    assert image == ci, (
        f"the API image runs Python {image}, CI {ci}: review cache keys can differ between them (#557), so "
        "units the container reviews never hit the host's entries. Move the Dockerfile's ARG PYTHON_VERSION, "
        "its FROM tag and digest with CI's pin.")


def _minor(v: str) -> tuple[int, int]:
    major, minor = v.split(".")[:2]
    return int(major), int(minor)


def test_the_floor_ci_and_the_image_tokenise_f_strings_as_the_host_does() -> None:
    import tomllib

    from auditor.validator import ci_python

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    floor = re.fullmatch(r">=\s*(\d+\.\d+)", pyproject["project"]["requires-python"].strip())
    lock = re.search(r'^requires-python = ">=(\d+\.\d+)"', (ROOT / "uv.lock").read_text(encoding="utf-8"), re.M)
    found = {
        "requires-python": floor.group(1) if floor else "unreadable",
        "uv.lock": lock.group(1) if lock else "unreadable",
        "mypy python_version": str(pyproject["tool"]["mypy"]["python_version"]),
        "CI's pin": ci_python(ROOT) or "none",
        "the image": _image_python(),
    }
    low = {k: v for k, v in found.items() if not re.fullmatch(r"\d+\.\d+", v) or _minor(v) < (3, 12)}
    assert not low, f"below 3.12 f-strings tokenise whole, so their review keys differ (#557): {low}"
