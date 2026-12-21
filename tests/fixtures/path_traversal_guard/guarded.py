"""Negative fixture for tests/test_path_traversal_guard.py: archives go through the helper."""
import re
import tarfile

from auditor.safe_paths import extract_tar


def through_the_helper(path, dest):
    with tarfile.open(path) as tar:
        extract_tar(tar, dest)


def links_dropped(path, dest):
    with tarfile.open(path, mode="r|") as tar:
        extract_tar(tar, dest, drop_escaping_links=True)


def waived(path, dest):
    with tarfile.open(path) as tar:
        tar.extractall(dest, filter="data")  # noqa: S202 a fixture showing a reasoned waiver


def unrelated(text):
    return re.compile("x").findall(text)
