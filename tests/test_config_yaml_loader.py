"""The config readers (``config._read_yaml``, ``mirrors.load_mirrors_config``) parse through ``yamlio``'s C loader: same
values from every config file, and a broken file is still a config error."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from auditor import yamlio
from auditor.config import CONFIG_ERRORS, load_ecosystem_config
from conductor.mirrors import load_mirrors_config

CONFIG = Path(__file__).resolve().parent.parent / "config"
FILES = sorted(p.relative_to(CONFIG).as_posix() for p in CONFIG.rglob("*.yaml"))


@pytest.mark.skipif(not yamlio.LIBYAML, reason="PyYAML was built without libyaml: there is one loader")
@pytest.mark.parametrize("name", FILES)
def test_both_loaders_read_the_same_from_every_config_file(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    text = (CONFIG / name).read_text(encoding="utf-8")
    fast = yamlio.safe_load(text)
    monkeypatch.setattr(yamlio, "LIBYAML", False)
    slow = yamlio.safe_load(text)
    assert fast == slow
    assert repr(fast) == repr(slow)  # the same types and key order too: 1, 1.0 and True are equal


def test_the_config_readers_parse_through_yamlio(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(_stream: object) -> None:
        raise AssertionError("parsed with yaml.safe_load")

    seen: list[object] = []
    real = yamlio.safe_load

    def recording(stream: object) -> object:
        seen.append(stream)  # both readers must come through yamlio, the one place that picks the loader
        return real(stream)

    monkeypatch.setattr(yaml, "safe_load", slow)
    monkeypatch.setattr(yamlio, "safe_load", recording)
    assert load_ecosystem_config(CONFIG / "ecosystem.yaml").repos
    assert load_mirrors_config(CONFIG / "repo_mirrors.yaml")["mirrors"]
    assert len(seen) >= 2


@pytest.mark.parametrize("libyaml", sorted({yamlio.LIBYAML, False}))
@pytest.mark.parametrize("text", ["repos: [a\n", "repos:\n\t- a\n", "a: b: c\n", "a: *gone\n", "a: \x07\n"])
def test_a_broken_file_is_a_config_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, libyaml: bool, text: str) -> None:
    monkeypatch.setattr(yamlio, "LIBYAML", libyaml)
    path = tmp_path / "broken.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(CONFIG_ERRORS, match="broken.yaml"):  # the message says which file
        load_ecosystem_config(path)
    with pytest.raises(CONFIG_ERRORS):
        load_mirrors_config(path)
