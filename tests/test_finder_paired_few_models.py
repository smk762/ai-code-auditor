from pathlib import Path
from types import SimpleNamespace
import pytest
from auditor import finder_paired

def test_finder_paired_price_few_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor.config import RepoConfig
    from auditor.model_registry import REGISTRY

    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "f.py").write_text("password = 1\n", encoding="utf-8")
    repos = [RepoConfig(name="repo", path=str(tmp_path / "repo"))]

    for count in (0, 1):
        fake_mix = SimpleNamespace(models=("m1",) if count == 1 else ())
        monkeypatch.setitem(REGISTRY.mixes, "test_mix", fake_mix)
        est = finder_paired.price(repos, mix="test_mix", units=2)
        assert est["mix"] == "test_mix"
        assert est["known_bugs_per_pair"] == 0
        assert all(v is None for v in est["detectable"].values())
