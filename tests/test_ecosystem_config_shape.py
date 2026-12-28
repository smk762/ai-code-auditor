"""A wrongly shaped ``ecosystem.yaml`` is a config error (``ValueError``), never a ``TypeError`` or ``AttributeError``.

Callers that can go without the config catch ``auditor.config.CONFIG_ERRORS``, which a code bug must not match.
So the loader checks the file's shape itself, and the brand mark, the wiki viewer and pack GC's exclude globs fall
back on each shape as they do on a missing file (#940 review).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from auditor import brand, config, pack_gc, ui_wiki

SHAPES = {
    "a top-level list": "- name: a\n  path: /x\n",
    "a top-level scalar": "just text\n",
    "repos as a mapping": "repos:\n  a:\n    path: /x\n",
    "a repo that is a string": "repos:\n  - a\n",
    "a repo without a name": "repos:\n  - path: /x\n",
    "a repo whose name is not a string": "repos:\n  - name: [a]\n    path: /x\n",
    "a repo without a path": "repos:\n  - name: a\n",
    "a repo whose path is null": "repos:\n  - name: a\n    path:\n",
    "a repo whose path is not a string": "repos:\n  - name: a\n    path: [x]\n",
    "a repo whose path is blank": "repos:\n  - name: a\n    path: '   '\n",
}


@pytest.fixture(params=sorted(SHAPES))
def bad_config(request, tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "ecosystem.yaml"
    path.write_text(SHAPES[request.param], encoding="utf-8")
    real = config.load_ecosystem_config
    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda p=None: real(p or path))
    return path


def test_a_wrongly_shaped_config_is_a_value_error(bad_config: Path) -> None:
    with pytest.raises(ValueError):
        config.load_ecosystem_config(bad_config)


SVG = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><circle cx="12" cy="12" r="2"/></svg>'


def test_the_callers_that_can_go_without_it_fall_back(bad_config: Path, tmp_path: Path, monkeypatch) -> None:
    cache = tmp_path / "out" / "_brand" / "argus-forge-light.svg"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(SVG)
    assert brand.mark_svg(tmp_path / "out", "forge", "light") == SVG  # no mirror from the config: the cache
    monkeypatch.delenv("AI_AUDIT_MERGE_POLL_STATE", raising=False)
    assert ui_wiki.wiki_repos(tmp_path / "out") == {"repos": [], "missing": [], "updated_at": None}
    assert pack_gc.path_excludes(bad_config) == {}


def test_a_well_shaped_config_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "ecosystem.yaml"
    path.write_text("repos:\n  - name: a\n    path: /x\n", encoding="utf-8")
    assert [r.name for r in config.load_ecosystem_config(path).repos] == ["a"]
