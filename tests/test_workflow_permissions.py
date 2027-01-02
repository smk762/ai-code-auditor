"""CI workflows: each job's token is read-only unless a workflow says otherwise, and the lint guards run on a
pinned ruff, so a new release can't change what they catch with no change in the repo."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

_RUFF_PIN = re.compile(r"ruff==\d+\.\d+\.\d+")


@pytest.mark.parametrize("name", sorted(p.name for p in WORKFLOWS.glob("*.y*ml")))
def test_every_workflow_sets_its_token_permissions(name: str) -> None:
    """pack-ai-code-auditor-40afa46daa: lint.yml (and tests.yml, migrations.yml) ran with the repo's default
    token scope, which can be read/write, on every push to every branch."""
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    assert re.search(r"^permissions:", text, re.MULTILINE), f"{name}: no top-level permissions: block"


def _join_shell_continuations(text: str) -> str:
    """`pip install \\` then `ruff` is one command; a line-local match never sees the continued token."""
    return re.sub(r"\\[ \t]*\r?\n[ \t]*", " ", text)


_SHELL_SEPARATORS = re.compile(r"&&|\|\||;|\|")


def _ruff_install_lines(text: str) -> list[str]:
    """Each pip-install command that names ruff. A chained command is split at its separators first, so
    ``pip install pytest && ruff check .`` installs no ruff."""
    lines: list[str] = []
    for line in _join_shell_continuations(text).splitlines():
        for segment in _SHELL_SEPARATORS.split(line):
            install = re.search(r"\bpip3?\s+install\b.*", segment)
            if install and "ruff" in install.group(0):
                lines.append(install.group(0))
    return lines


def test_a_chained_command_that_only_runs_ruff_is_not_a_ruff_install() -> None:
    assert _ruff_install_lines("pip install pytest && ruff check .\n") == []
    assert _ruff_install_lines("pip install pytest; ruff format\n") == []


def _ruff_install_is_pinned(text: str) -> bool:
    """True only when some pip-install line mentions ruff and every such line pins ``ruff==x.y.z``.

    ``all()`` over no ruff line is True, so a missing, continued or relocated install must not pass
    (pack-ai-code-auditor-d5ec3c69e9).
    """
    ruff_lines = _ruff_install_lines(text)
    return bool(ruff_lines) and all(_RUFF_PIN.search(line) for line in ruff_lines)


def test_the_lint_guards_run_on_a_pinned_ruff() -> None:
    """pack-ai-code-auditor-e206ebaa27: `pip install ruff` took whatever ruff was current."""
    text = (WORKFLOWS / "lint.yml").read_text(encoding="utf-8")
    ruff_lines = _ruff_install_lines(text)
    assert ruff_lines and all(_RUFF_PIN.search(line) for line in ruff_lines), ruff_lines


_SHELLCHECK_PIN = re.compile(
    r"SHELLCHECK_URL: https://github.com/koalaman/shellcheck/releases/download/v(\d+\.\d+\.\d+)/"
    r"shellcheck-v\1\.linux\.x86_64\.tar\.xz"
)
_SHELLCHECK_SHA = re.compile(r"SHELLCHECK_SHA256: ([0-9a-f]{64})")


def _shellcheck_install_is_pinned(text: str) -> bool:
    """True when lint.yml downloads one ShellCheck tarball, checks its sha256, and never apt-installs the tool."""
    return bool(_SHELLCHECK_PIN.search(text) and _SHELLCHECK_SHA.search(text)
                and "sha256sum -c" in text and "apt-get install" not in text
                and "apt install shellcheck" not in text)


def test_the_lint_shellcheck_runs_on_a_pinned_tarball() -> None:
    """A new ShellCheck release can change what it catches; the runner image's package is unpinned."""
    text = (WORKFLOWS / "lint.yml").read_text(encoding="utf-8")
    assert _shellcheck_install_is_pinned(text), text
    version = _SHELLCHECK_PIN.search(text).group(1)
    assert f"shellcheck-v{version}" in text


@pytest.mark.parametrize("text", [
    "run: apt-get install -y shellcheck\n",
    "SHELLCHECK_URL: https://github.com/koalaman/shellcheck/releases/download/v0.12.0/shellcheck-v0.12.0.linux.x86_64.tar.xz\n",
    "SHELLCHECK_SHA256: 28827970d4166f58329182a0593f506ea54b40e34f18414ff43392baff9dc754\nrun: sha256sum -c\n",
    "run: shellcheck scripts/*.sh\n",
    "",
])
def test_an_unpinned_or_missing_shellcheck_install_fails_the_pin_check(text: str) -> None:
    assert not _shellcheck_install_is_pinned(text), text


@pytest.mark.parametrize("text", [
    "run: pip install --upgrade pip\n",
    "run: pip install \\\n  ruff\n",
    "run: pipx install ruff\nrun: pip install --upgrade pip\n",
    "run: uvx ruff\nrun: pip install --upgrade pip\n",
    "uses: astral-sh/ruff-action@v1\nrun: pip install --upgrade pip\n",
    "run: pip install ruff\n",
    "",
])
def test_an_unpinned_or_missing_ruff_install_fails_the_pin_check(text: str) -> None:
    """pack-ai-code-auditor-d5ec3c69e9: no single-line `pip install` mentioning ruff used to pass, because
    ``all()`` over that empty filter is True whenever some other `pip install` line remains."""
    assert not _ruff_install_is_pinned(text), text


def test_a_ruff_pin_split_across_a_backslash_continuation_counts() -> None:
    text = 'run: python -m pip install --upgrade pip \\\n  "ruff==0.17.6"\n'
    assert _ruff_install_is_pinned(text)


def test_the_alembic_head_step_fails_off_the_head() -> None:
    """pack-ai-code-auditor-568eae1e23: `alembic current` exits 0 whatever revision it prints."""
    text = (WORKFLOWS / "migrations.yml").read_text(encoding="utf-8")
    step = text.split("name: Verify Alembic head", 1)[1].split("\n\n", 1)[0]
    assert re.search(r"alembic current[^\n]*grep -q \"\(head\)\"", step), step


def test_a_pinned_ruff_install_does_not_hide_an_unpinned_pip3_one() -> None:
    """pack-ai-code-auditor-603a699c2e: `pip3 install ruff` and spaced `pip  install` are installs too; one pinned
    line must not pass the check while an unpinned one from another spelling is still there."""
    text = 'run: python -m pip install --upgrade pip "ruff==0.17.7"\nrun: pip3 install ruff\n'
    assert not _ruff_install_is_pinned(text)
    assert not _ruff_install_is_pinned('run: pip  install ruff\n')
    assert _ruff_install_is_pinned('run: pip3 install "ruff==0.17.7"\n')
