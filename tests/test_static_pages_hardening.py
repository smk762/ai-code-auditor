"""Static UI pages (auditor/static): third-party scripts are pinned by hash, API links can't run script, and an
answer that arrives late can't overwrite the page's newer state."""
from __future__ import annotations

import re

import pytest

from auditor import ui

CDN = re.compile(r'<script\b[^>]*\bsrc="https?://[^"]+"[^>]*>')


@pytest.mark.parametrize("page", sorted(p.name for p in ui.STATIC_DIR.glob("*.html")))
def test_every_cdn_script_is_pinned_by_its_hash(page: str) -> None:
    """pack-ai-code-auditor-a161b2e5e3, -09a6c3b3fd, -af2ea304f8, -1696c814fa: a CDN script without integrity
    runs whatever the CDN serves, in the audit UI's origin (it holds the API token in the hand-off pages)."""
    html = (ui.STATIC_DIR / page).read_text(encoding="utf-8")
    for tag in CDN.findall(html):
        assert re.search(r'\bintegrity="sha(384|512)-[A-Za-z0-9+/=]+"', tag), f"{page}: {tag}"
        assert 'crossorigin="anonymous"' in tag, f"{page}: {tag}"


def _work() -> str:
    return (ui.STATIC_DIR / "work.html").read_text(encoding="utf-8")


def test_work_page_links_a_draft_pr_only_when_it_is_https() -> None:
    """pack-ai-code-auditor-90ebeac6a8: draft_pr_url went into href escaped but unchecked, so javascript: ran."""
    html = _work()
    assert "esc(i.draft_pr_url)" not in html
    assert re.search(r"safeUrl\(i\.draft_pr_url\)", html)
    # defined before anything renders, not after the first use
    assert html.index("const safeUrl") < html.index("function renderGroups")


def test_work_page_drops_an_answer_for_a_repo_it_has_left() -> None:
    """pack-ai-code-auditor-f224f23d7e: a slow answer for the old repo replaced the new repo's data."""
    body = _work().split("async function load() {", 1)[1].split("\n}\n", 1)[0]
    assert "const repo = state.repo;" in body
    guard = body.index("if (repo !== state.repo) return;")
    assert guard < body.index("data = got;")
    assert "data = await" not in body


def test_class_relabel_saves_one_label_at_a_time() -> None:
    """pack-ai-code-auditor-d2f793d606: two quick picks sent two saves that could land out of order."""
    html = (ui.STATIC_DIR / "class_relabel.html").read_text(encoding="utf-8")
    body = html.split("async function pick(id) {", 1)[1].split("\n}\n", 1)[0]
    assert body.lstrip().startswith("if (saving) return;")
    assert "saving = true;" in body and "finally {\n    saving = false;" in body
