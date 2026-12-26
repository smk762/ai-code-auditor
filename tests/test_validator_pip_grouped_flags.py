"""pip reads short options with optparse, so ``-r`` can sit inside a group (``-qr f``, ``-Ur f``, ``-qrf``): the
CI requirement lookup must read the file those name, not skip it."""
from __future__ import annotations

from pathlib import Path

from auditor import validator


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def test_a_grouped_short_r_names_its_requirement_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write(repo, {
        ".git/HEAD": "",
        ".github/workflows/ci.yml": (
            "jobs:\n  t:\n    steps:\n"
            "      - run: pip install -qr scripts/requirements.txt\n"
            "      - run: pip install -Ur scripts/other.txt\n"
            "      - run: pip install -qrscripts/third.txt\n"
            # optparse passes the attached value as ``=scripts/fourth.txt``; pip does not read it as a requirement file
            "      - run: pip install -qr=scripts/fourth.txt\n"
            # an option that takes a value ends the group: ``-cr`` names constraint file "r", not a requirement
            "      - run: pip install -cr scripts/never.txt\n"),
        "scripts/requirements.txt": "pyyaml==6.0\n",
        "scripts/other.txt": "httpx\n",
        "scripts/third.txt": "attrs\n",
        "scripts/fourth.txt": "six\n",
        "scripts/never.txt": "never\n",
    })
    assert [f.resolve() for f in validator.ci_requirement_files(repo)] == [
        (repo / rel).resolve() for rel in (
            "scripts/requirements.txt", "scripts/other.txt", "scripts/third.txt")]
