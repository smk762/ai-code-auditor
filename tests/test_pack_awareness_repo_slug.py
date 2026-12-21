"""The fetch line in the committed stub quotes *repo* inside a double-quoted shell string, so a repo name that is
not a plain slug (a checkout directory named ``x$(id)`` with no origin remote, say) must be refused, not written in."""
from __future__ import annotations

import pytest

from auditor import pack_awareness as pa


@pytest.mark.parametrize("repo", ['x$(id)', 'x`id`', 'x"; id; "', "x$HOME", "a b", "..", ""])
@pytest.mark.parametrize("base", [pa.DEFAULT_API_BASE, "https://audit.example.com"])
def test_stub_refuses_repo_that_is_not_a_slug(repo: str, base: str) -> None:
    with pytest.raises(ValueError):
        pa.render_agents_section(repo, base)


@pytest.mark.parametrize("repo", ["argus-proof", "ai-code-auditor", "foo.bar_baz"])
def test_stub_keeps_a_plain_slug(repo: str) -> None:
    assert f"?repo={repo}" in pa.render_agents_section(repo)
