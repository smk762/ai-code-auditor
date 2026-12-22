"""The one YAML reader: ``yaml.safe_load`` through libyaml's C loader when PyYAML was built with it.

``CSafeLoader`` parses the ~2k pack files several times faster than the pure-Python ``SafeLoader`` and builds the
same plain objects (no tags that construct arbitrary Python), so a reader that wants speed gets it here instead of
picking a loader itself. ``tests/test_yaml_loader_guard.py`` refuses a loader picked anywhere else (a ``yaml.load`` or
``yaml.load_all`` call, a ``Loader=`` argument, a PyYAML loader class or ``yaml.cyaml``), and the lint workflow's S506
step refuses a ``yaml.load`` with an unsafe or unrecognised loader.
"""

from __future__ import annotations

from typing import IO, Any

import yaml

#: PyYAML was built with libyaml, so its C loader is there.
LIBYAML = hasattr(yaml, "CSafeLoader")


def safe_load(stream: str | bytes | IO[str] | IO[bytes]) -> Any:
    """``yaml.safe_load(stream)``, parsed by ``CSafeLoader`` when it is available."""
    if LIBYAML:
        return yaml.load(stream, Loader=yaml.CSafeLoader)
    return yaml.load(stream, Loader=yaml.SafeLoader)


def safe_load_unique(stream: str | bytes | IO[str] | IO[bytes]) -> Any:
    """:func:`safe_load`, but a key given twice in one mapping is a ``yaml.YAMLError`` naming the key and its line.
    Plain YAML loading keeps the last one without a word."""
    loader = (yaml.CSafeLoader if LIBYAML else yaml.SafeLoader)(stream)
    try:
        node = loader.get_single_node()
        if node is None:
            return None
        _refuse_duplicates(node)
        return loader.construct_document(node)
    finally:
        loader.dispose()


def _refuse_duplicates(root: yaml.Node) -> None:
    seen: set[int] = set()  # an alias is the same node again, and may point at its own parent
    todo = [root]
    while todo:
        node = todo.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            keys: set[tuple[str, str]] = set()
            for key, value in node.value:
                if isinstance(key, yaml.ScalarNode):
                    if (key.tag, key.value) in keys:
                        raise yaml.constructor.ConstructorError(
                            None, None, f"{key.value!r} is given twice", key.start_mark)
                    keys.add((key.tag, key.value))
                todo.append(value)
        elif isinstance(node, yaml.SequenceNode):
            todo.extend(node.value)
