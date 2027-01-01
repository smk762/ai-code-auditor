"""Positive fixture for tests/test_path_traversal_guard.py: every marked line unpacks an archive itself."""
import shutil
import tarfile
import zipfile


def bare(path, dest):
    with tarfile.open(path) as tar:
        tar.extractall(dest)  # expect: S202 ruff


def own_filter(path, dest):
    with tarfile.open(path) as tar:
        tar.extractall(dest, filter=lambda m, p: m)  # expect: S202 ruff


def data_filter_by_hand(path, dest):
    with tarfile.open(path) as tar:
        tar.extractall(dest, filter="data")  # expect: S202


def zip_members(path, dest):
    with zipfile.ZipFile(path) as zf:
        zf.extractall(dest)  # expect: S202 ruff


def unpack(path, dest):
    shutil.unpack_archive(path, dest)  # expect: S202


def waived_without_reason(path, dest):
    with tarfile.open(path) as tar:
        tar.extractall(dest, filter="data")  # noqa: S202  # expect: S202


def member_by_member(path, dest):
    with tarfile.open(path) as tar:
        for member in tar.getmembers():
            tar.extract(member, dest)  # expect: S202
