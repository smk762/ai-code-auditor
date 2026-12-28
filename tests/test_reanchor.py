from __future__ import annotations

import pytest
from wiki import critical


def test_reanchor_preserves_single_line_citations() -> None:
    # When input citation has no end line (e.g. [path:L5]) and reanchors to a single line (5, 5),
    # it should emit [path:L5], not [path:L5-L5].
    moves = {"app.py": {(5, 5): (12, 12)}}
    md = "Check [app.py:L5] here."
    assert critical.reanchor(md, moves) == "Check [app.py:L12] here."

    # When input citation had an explicit range (e.g. [path:L5-L5]), emitting range form is preserved.
    moves_range = {"app.py": {(5, 5): (12, 12)}}
    md_range = "Check [app.py:L5-L5] here."
    assert critical.reanchor(md_range, moves_range) == "Check [app.py:L12-L12] here."

    # When input citation has no end line and reanchors to a multi-line range, emit range form.
    moves_multi = {"app.py": {(5, 5): (12, 15)}}
    md_multi = "Check [app.py:L5] here."
    assert critical.reanchor(md_multi, moves_multi) == "Check [app.py:L12-L15] here."
