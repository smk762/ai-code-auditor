"""auditor/safe_paths.py: ``extract_tar``'s commit into *dest* when the rename crosses filesystems."""
from __future__ import annotations

import errno
import io
import tarfile
from pathlib import Path

import pytest

from auditor import safe_paths


def _cross_device(monkeypatch: pytest.MonkeyPatch) -> None:
    def rename(self: Path, target: Path) -> Path:
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(self))

    monkeypatch.setattr(Path, "rename", rename)


def _archive(with_link: bool = False) -> tarfile.TarFile:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        dir_info = tarfile.TarInfo("pkg")
        dir_info.type = tarfile.DIRTYPE
        dir_info.mode = 0o755
        tar.addfile(dir_info)
        data = b"new"
        info = tarfile.TarInfo("pkg/a.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
        if with_link:
            link = tarfile.TarInfo("pkg/link")
            link.type = tarfile.SYMTYPE
            link.linkname = "a.txt"
            tar.addfile(link)
    buf.seek(0)
    return tarfile.open(fileobj=buf, mode="r")


def test_cross_device_extract_onto_an_existing_member_dir_refuses_instead_of_nesting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "dest"
    (dest / "pkg").mkdir(parents=True)
    _cross_device(monkeypatch)

    with _archive() as tar, pytest.raises(FileExistsError):
        safe_paths.extract_tar(tar, dest)
    assert not (dest / "pkg" / "pkg").exists()
    assert not (dest / "pkg" / "a.txt").exists()


def test_cross_device_extract_to_a_new_dest_lands_exactly_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "dest"
    _cross_device(monkeypatch)

    with _archive(with_link=True) as tar:
        safe_paths.extract_tar(tar, dest)
    assert (dest / "pkg" / "a.txt").read_text() == "new"
    assert (dest / "pkg" / "link").is_symlink()
    assert not (dest / "stage").exists()
