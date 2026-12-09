"""auditor.ui_mcp: a table cell stays on its row."""
from __future__ import annotations

from auditor import ui_mcp


def test_a_line_break_in_a_cell_does_not_end_the_row() -> None:
    # pack-ai-code-auditor-8054a3978e: only "|" was escaped, so text with a newline broke the table
    assert ui_mcp._cell("one | two\r\nthree\nfour") == "one \\| two three four"
