"""auditor/safe_paths.py: the cross-filesystem fallback of ``_move``."""
from __future__ import annotations

import errno
from pathlib import Path

import pytest

from auditor import safe_paths


def _cross_device(monkeypatch: pytest.MonkeyPatch) -> None:
    def rename(self: Path, target: Path) -> Path:
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(self))

    monkeypatch.setattr(Path, "rename", rename)


def test_cross_device_move_onto_an_existing_directory_refuses_instead_of_nesting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "stage" / "pkg"
    src.mkdir(parents=True)
    (src / "a.txt").write_text("new")
    dst = tmp_path / "dest" / "pkg"
    dst.mkdir(parents=True)
    _cross_device(monkeypatch)

    with pytest.raises(FileExistsError):
        safe_paths._move(src, dst)
    assert not (dst / "pkg").exists()
    assert (src / "a.txt").read_text() == "new"


def test_cross_device_move_to_a_new_path_lands_exactly_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "stage" / "pkg"
    src.mkdir(parents=True)
    (src / "a.txt").write_text("new")
    (src / "link").symlink_to("a.txt")
    dst = tmp_path / "dest" / "pkg"
    dst.parent.mkdir()
    _cross_device(monkeypatch)

    safe_paths._move(src, dst)
    assert (dst / "a.txt").read_text() == "new"
    assert (dst / "link").is_symlink()
    assert not src.exists()
