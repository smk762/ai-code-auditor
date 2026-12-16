"""Lenient text reads (``pack-class-undecodable-input``, CWE-172).

A strict UTF-8 decode raises ``UnicodeDecodeError`` on one bad byte: a history file whose last append was
cut mid-character, a Latin-1 commit message, a stray byte in ``git diff``. That error is a ``ValueError``,
not an ``OSError`` or ``json.JSONDecodeError``, so a ``try`` written to skip or rebuild a damaged file lets
it through and crashes the caller. Where input should be skipped or replaced rather than refused, read it
through here: a bad byte becomes U+FFFD, so it spoils only its own line (which the line's own parse then
skips), and a leading BOM is dropped.

Where a bad byte should be *reported* instead (a config file a person must fix), keep the strict read and
catch ``UnicodeDecodeError`` (or ``ValueError``) with the other load errors.

``tests/test_undecodable_input_guard.py`` (``UDI001``) flags a strict decode inside a ``try`` that misses
the decode error; ``UDI002`` to ``UDI004`` there cover line-by-line JSONL, ``git`` output and unnamed encodings. A
read that must stay strict (a record that grants or withholds authority) says why in ``# strict-decode: <why>``.
"""

from __future__ import annotations

from pathlib import Path
from typing import overload

#: ``subprocess.run(..., **LENIENT_TEXT)`` in place of ``text=True``: decoded output, never a decode error.
LENIENT_TEXT: dict[str, str] = {"encoding": "utf-8", "errors": "replace"}

_MISSING = object()


@overload
def read_text_lenient(path: str | Path) -> str: ...
@overload
def read_text_lenient(path: str | Path, *, default: str) -> str: ...


def read_text_lenient(path: str | Path, *, default: object = _MISSING) -> str:
    """*path* decoded as UTF-8 with bad bytes replaced and a leading BOM dropped. An ``OSError`` (a missing
    or unreadable file) propagates unless *default* is given."""
    try:
        return Path(path).read_bytes().decode("utf-8-sig", errors="replace")
    except OSError:
        if default is _MISSING:
            raise
        return default  # type: ignore[return-value]


def decode_lenient(data: bytes) -> str:
    """*data* decoded as UTF-8 with bad bytes replaced and a leading BOM dropped."""
    return data.decode("utf-8-sig", errors="replace")
