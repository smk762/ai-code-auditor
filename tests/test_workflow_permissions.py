"""CI workflows: each job's token is read-only unless a workflow says otherwise, and the lint guards run on a
pinned ruff, so a new release can't change what they catch with no change in the repo."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


@pytest.mark.parametrize("name", sorted(p.name for p in WORKFLOWS.glob("*.y*ml")))
def test_every_workflow_sets_its_token_permissions(name: str) -> None:
    """pack-ai-code-auditor-40afa46daa: lint.yml (and tests.yml, migrations.yml) ran with the repo's default
    token scope, which can be read/write, on every push to every branch."""
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    assert re.search(r"^permissions:", text, re.MULTILINE), f"{name}: no top-level permissions: block"


def test_the_lint_guards_run_on_a_pinned_ruff() -> None:
    """pack-ai-code-auditor-e206ebaa27: `pip install ruff` took whatever ruff was current."""
    text = (WORKFLOWS / "lint.yml").read_text(encoding="utf-8")
    installs = re.findall(r"pip install[^\n]*", text)
    assert installs and all(re.search(r"ruff==\d+\.\d+\.\d+", line) for line in installs if "ruff" in line)


def test_the_alembic_head_step_fails_off_the_head() -> None:
    """pack-ai-code-auditor-568eae1e23: `alembic current` exits 0 whatever revision it prints."""
    text = (WORKFLOWS / "migrations.yml").read_text(encoding="utf-8")
    step = text.split("name: Verify Alembic head", 1)[1].split("\n\n", 1)[0]
    assert re.search(r"alembic current[^\n]*grep -q \"\(head\)\"", step), step
