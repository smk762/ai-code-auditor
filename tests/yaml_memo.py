"""Parse each YAML text once per test process.

``route()`` and ``decide_pr()`` read their config files again on every call, through PyYAML's pure-Python parser: tests
that ask thousands of times spent most of the suite's CPU parsing the same few files. What ``yaml.safe_load`` makes of
a text depends on the text alone, so a text it has already parsed is answered from the first result. The readers still
open and read the file on every call (an edit, a missing file or a decode error shows as before), each caller gets its
own copy to change, and a text that fails to parse goes to the parser every time.
"""
from __future__ import annotations

import pickle
from collections import OrderedDict
from typing import Any

import yaml

#: Texts kept, least recently used dropped first.
MAX_TEXTS = 256
#: A text longer than this is parsed every time, so the memo stays small.
MAX_CHARS = 200_000

_parse = yaml.safe_load
_seen: OrderedDict[tuple[type, str | bytes], bytes] = OrderedDict()


def _text_of(stream: Any) -> str | bytes | None:
    """What *stream* holds, leaving a file where it was; None for one that can't be read twice or decoded."""
    if isinstance(stream, str | bytes):
        return stream
    try:
        start = stream.tell()
    except (AttributeError, OSError, ValueError):
        return None
    try:
        text = stream.read()
    except ValueError:  # undecodable: the parser meets the same error itself
        text = None
    stream.seek(start)
    return text if isinstance(text, str | bytes) else None


def safe_load(stream: Any) -> Any:
    text = _text_of(stream)
    if text is None or len(text) > MAX_CHARS:
        return _parse(stream)
    key = (type(text), text)
    if key in _seen:
        _seen.move_to_end(key)
        return pickle.loads(_seen[key])
    value = _parse(stream)
    try:
        _seen[key] = pickle.dumps(value, pickle.HIGHEST_PROTOCOL)
    except RecursionError:  # nested too deep to keep: parsed again next time
        return value
    if len(_seen) > MAX_TEXTS:
        _seen.popitem(last=False)
    return value


def install() -> None:
    yaml.safe_load = safe_load
