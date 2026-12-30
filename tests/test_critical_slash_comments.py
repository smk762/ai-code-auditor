"""wiki/critical.py: a stray quote on a line must not hide a block-comment opener that follows it."""
from __future__ import annotations

from wiki.critical import classify_file, normalize_line


def test_an_apostrophe_in_a_regex_literal_does_not_hide_a_block_comment_opened_after_it() -> None:
    # /'/ is a regex: the quote in it is not a string, so the /* after it opens a comment left open at the end
    assert normalize_line("const re = /'/; /* start", "js") == ("constre=/'/;", True, "")
    # and the comment closes on a later line
    assert normalize_line("still a comment */ x = 1", "js", True) == ("x=1", False, "")


def _kind(path: str, old: list[str], new: list[str], a: int, b: int) -> str:
    (verdict,) = classify_file(path, "\n".join(old), "\n".join(new), [[a, b]])
    return verdict.kind


def test_a_template_literal_left_open_is_still_a_string_on_the_next_lines() -> None:
    # "//" on a continuation line is text: the code after the closing backtick still counts
    old = ["const url = `", "  https://host/api`; const limit = 10;"]
    assert _kind("a.ts", old, [old[0], old[1].replace("10", "99")], 1, 2) == "changed"
    # "/*" there opens no comment, so the lines after the string still count
    old = ["const globs = `", "  /* every file", "`;", "const limit = 10;"]
    assert _kind("a.js", old, [*old[:3], "const limit = 99;"], 4, 4) == "changed"
    # a Go raw string spans lines too
    old = ["const q = `", "  http://host`; var limit = 10"]
    assert _kind("a.go", old, [old[0], old[1].replace("10", "99")], 1, 2) == "changed"
    # once it closes, a comment is a comment again, a stray apostrophe on the closing line or not
    old = ["const a = `", "it's // text`; f(/'/); // one", "g(); // two"]
    assert _kind("a.ts", old, [old[0], old[1].replace("one", "uno"), "g(); // dos"], 1, 3) == "cosmetic"


def test_a_range_cited_from_inside_a_template_literal_is_read_as_the_string_it_is() -> None:
    old = ["const url = `", "  https://old.host/api", "`;"]
    assert _kind("a.ts", old, [old[0], "  https://new.host/api", old[2]], 2, 2) == "changed"


def test_a_backtick_that_opens_no_multi_line_string_leaves_later_comments_alone() -> None:
    for path, first in (
        ("a.ts", "const bare = s.replace(/`/g, '');"),  # in a regex literal
        ("a.ts", "const bare = s.split(/[/`]/);"),  # in a regex's character class
        ("a.go", "const dir = `C:\\`"),  # a Go raw string has no escapes: the backtick closes it
        ("a.rs", "macro!(`);"),  # not a string delimiter in this language
    ):
        assert _kind(path, [first, "f(); // one"], [first, "f(); // two"], 1, 2) == "cosmetic", (path, first)
