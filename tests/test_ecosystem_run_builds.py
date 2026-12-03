"""The ecosystem auditor image bakes in the code and ``config/``, so ``docker compose run auditor``
without ``--build`` scans with whatever was built last. The 02:00 timer did that for days: its image
predated the switch to mirrors and still named working checkouts, so the run skipped repos it couldn't
find. Every place that starts an ecosystem run builds first."""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WHERE = [REPO / "contrib" / "systemd" / "user", REPO / "scripts", REPO / "docs", REPO / "CLAUDE.md", REPO / "README.md"]
RUN_AUDITOR = re.compile(r"docker compose run\b(?P<opts>(?:\s+--?[\w-]+)*)\s+auditor\b")


def _files() -> list[Path]:
    out: list[Path] = []
    for p in WHERE:
        if p.is_file():
            out.append(p)
        elif p.is_dir():
            out += [f for f in p.rglob("*") if f.is_file() and f.suffix in {".service", ".sh", ".md", ""}]
    return out


def _unbuilt(text: str) -> list[str]:
    return [m.group(0) for m in RUN_AUDITOR.finditer(text) if "--build" not in m.group("opts").split()]


def test_every_ecosystem_run_builds_the_image_first() -> None:
    offenders = {str(f.relative_to(REPO)): hits for f in _files() if (hits := _unbuilt(f.read_text(errors="replace")))}
    assert offenders == {}, "add --build: the image carries config/, so an old image scans with an old config"


def test_the_timer_unit_starts_a_built_run() -> None:
    unit = (REPO / "contrib/systemd/user/ai-audit-docker-ecosystem.service").read_text()
    assert re.search(r"^ExecStart=\S*docker compose run .*--build.* auditor$", unit, re.MULTILINE)


def test_the_check_sees_a_run_without_build() -> None:
    assert _unbuilt("docker compose run --rm --no-deps auditor") == ["docker compose run --rm --no-deps auditor"]
    assert _unbuilt("docker compose run --rm --no-deps --build auditor") == []
    assert _unbuilt("docker compose run --rm --no-deps --build auditor sh -lc 'x'") == []
