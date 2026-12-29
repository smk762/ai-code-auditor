"""wiki/critical.py: a stray quote on a line must not hide a block-comment opener that follows it."""
from __future__ import annotations

from wiki.critical import normalize_line


def test_an_apostrophe_in_a_regex_literal_does_not_hide_a_block_comment_opened_after_it() -> None:
    # /'/ is a regex: the quote in it is not a string, so the /* after it opens a comment left open at the end
    assert normalize_line("const re = /'/; /* start", "js") == ("constre=/'/;", True)
    # and the comment closes on a later line
    assert normalize_line("still a comment */ x = 1", "js", True) == ("x=1", False)
