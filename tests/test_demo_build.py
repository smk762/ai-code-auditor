"""demo/build.py: a deny-list named by AI_AUDIT_OPSEC_DENYLIST that can't be loaded stops the build; it never
builds with no deny-list screening."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TAPE = ROOT / "demo" / "tape" / "tape.json"


def _build_module():
    spec = importlib.util.spec_from_file_location("demo_build", ROOT / "demo" / "build.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    return build


@pytest.mark.parametrize("deny", ["missing", "empty"])
def test_a_named_deny_list_that_cant_load_stops_the_build(tmp_path: Path, monkeypatch, deny: str) -> None:
    path = tmp_path / "deny.txt"
    if deny == "empty":
        path.write_text("# nothing yet\n")
    monkeypatch.setenv("AI_AUDIT_OPSEC_DENYLIST", str(path))
    with pytest.raises((FileNotFoundError, ValueError)):
        _build_module().build(tmp_path / "out", json.loads(TAPE.read_text()))
    assert not (tmp_path / "out").exists()


def test_a_named_deny_list_is_applied(tmp_path: Path, monkeypatch) -> None:
    tape = json.loads(TAPE.read_text())
    term = tape["packs"][0]["title"].split()[0]
    (tmp_path / "deny.txt").write_text(term + "\n")
    monkeypatch.setenv("AI_AUDIT_OPSEC_DENYLIST", str(tmp_path / "deny.txt"))
    from auditor.demo_tape import TapeError

    # the opsec gate's own refusal, naming the term: not any failure whose message happens to quote the title
    with pytest.raises(TapeError, match=rf"^opsec gate refused the tape \(.*{re.escape(repr(term))}"):
        _build_module().build(tmp_path / "out", tape)
    assert not (tmp_path / "out").exists()


def test_a_tape_with_no_claim_in_its_history_still_builds(tmp_path: Path, monkeypatch) -> None:
    # pack-ai-code-auditor-21dd4abd63: min() of no claims raised ValueError and the whole build aborted
    monkeypatch.delenv("AI_AUDIT_OPSEC_DENYLIST", raising=False)
    tape = json.loads(TAPE.read_text())
    for p in tape["packs"]:
        p["history"] = [h for h in p["history"] if h["status"] != "claimed"]
    _build_module().build(tmp_path / "out", tape)
    index = (tmp_path / "out" / "index.html").read_text()
    assert "Last pack validated" in index and "An agent claims them" not in index


def test_a_pack_id_that_leaves_the_output_dir_is_refused(tmp_path: Path, monkeypatch) -> None:
    # pack-ai-code-auditor-89fd8d49ca: out / "packs" / id wrote wherever a tape's id pointed
    monkeypatch.delenv("AI_AUDIT_OPSEC_DENYLIST", raising=False)
    tape = json.loads(TAPE.read_text())
    tape["packs"][0]["id"] = "../../escaped"
    with pytest.raises(SystemExit, match="escaped"):
        _build_module().build(tmp_path / "site" / "out", tape)
    assert not (tmp_path / "site" / "escaped").exists() and not (tmp_path / "site" / "out").exists()


def test_a_pack_id_is_joined_under_the_packs_dir(tmp_path: Path, monkeypatch) -> None:
    # pack-ai-code-auditor-f526ac067b: even if the id check is bypassed, the write stays under out/packs
    monkeypatch.delenv("AI_AUDIT_OPSEC_DENYLIST", raising=False)
    build = _build_module()
    monkeypatch.setattr(build, "PACK_ID", type("P", (), {"fullmatch": staticmethod(lambda _s: True)})())
    tape = json.loads(TAPE.read_text())
    tape["packs"][0]["id"] = "../../escaped"
    with pytest.raises((SystemExit, ValueError)):
        build.build(tmp_path / "site" / "out", tape)
    assert not (tmp_path / "site" / "escaped").exists()


def test_an_offset_timestamp_is_labelled_in_utc(tmp_path: Path, monkeypatch) -> None:
    # a non-zero offset was printed as its wall clock with a hard-coded UTC suffix
    monkeypatch.delenv("AI_AUDIT_OPSEC_DENYLIST", raising=False)
    tape = json.loads(TAPE.read_text())
    pack = tape["packs"][0]
    offset = "2026-11-24T05:35:00+01:00"
    pack["history"][0]["at"] = offset
    build = _build_module()
    build.build(tmp_path / "out", tape)
    page = (tmp_path / "out" / "packs" / pack["id"] / "index.html").read_text()
    assert f'<time datetime="{offset}">24 Nov 2026, 04:35 UTC</time>' in page
    assert build.when(offset, with_date=False) == "04:35 UTC"
    # a date-crossing offset, and a Z / naive stamp the tape's producers already write as UTC
    assert build.when("2026-11-24T00:30:00+02:00") == "23 Nov 2026, 22:30 UTC"
    assert build.when("2026-11-23T17:30:03Z") == "23 Nov 2026, 17:30 UTC"
    assert build.when("2026-11-24T04:35:00") == "24 Nov 2026, 04:35 UTC"


def test_hunk_lines_that_look_like_diff_headers_are_content(tmp_path: Path, monkeypatch) -> None:
    # pack-ai-code-auditor-fa2554c9d0: a removed '-- ' line is '--- ...' in the diff and was styled as meta, not del
    monkeypatch.delenv("AI_AUDIT_OPSEC_DENYLIST", raising=False)
    tape = json.loads(TAPE.read_text())
    pack = tape["packs"][0]
    # inside the hunk, a removed sql comment '-- an old sql comment' shows as a '--- ...' line: content, not a header
    pack["commit"]["diff"] = ("diff --git a/a.sql b/a.sql\nindex 1a1b2c..3d4e5f 100644\n--- a/a.sql\n+++ b/a.sql\n"
                              "@@ -1,2 +1,2 @@\n--- an old sql comment\n+++ a new one\n select 1\n")
    build = _build_module()
    build.build(tmp_path / "out", tape)
    page = (tmp_path / "out" / "packs" / pack["id"] / "index.html").read_text()
    assert '<span class="d-del">--- an old sql comment</span>' in page
    assert '<span class="d-add">+++ a new one</span>' in page
    # the file's own headers, before its first hunk, stay meta
    assert '<span class="d-meta">--- a/a.sql</span>' in page and '<span class="d-meta">+++ b/a.sql</span>' in page


def test_a_source_link_percent_encodes_the_path_and_keeps_line_zero(tmp_path: Path, monkeypatch) -> None:
    # pack-ai-code-auditor-fa36ee256e: the path went into the blob URL raw, and a line of 0 was dropped
    monkeypatch.delenv("AI_AUDIT_OPSEC_DENYLIST", raising=False)
    tape = json.loads(TAPE.read_text())
    pack = tape["packs"][0]
    pack["file"] = "src/a#b?c%d name.py"
    pack["line"] = 0
    build = _build_module()
    build.build(tmp_path / "out", tape)
    page = (tmp_path / "out" / "packs" / pack["id"] / "index.html").read_text()
    src = f'{tape["run"]["repo_url"]}/blob/{tape["run"]["scanned_sha"]}/src/a%23b%3Fc%25d%20name.py#L0'
    assert f'href="{src}"' in page
    assert "<code>src/a#b?c%d name.py:0</code>" in page


def test_the_sitemap_lists_every_page_by_its_canonical_link_and_robots_names_it(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AI_AUDIT_OPSEC_DENYLIST", raising=False)
    build, out = _build_module(), tmp_path / "out"
    build.build(out, json.loads(TAPE.read_text()))
    pages = [f.read_text(encoding="utf-8") for f in out.rglob("*.html")]
    canonical = [url for html in pages for url in re.findall(r'<link rel="canonical" href="([^"]+)">', html)]
    assert len(canonical) == len(pages) - 1  # every page but the 404
    assert sorted(re.findall(r"<loc>([^<]+)</loc>", (out / "sitemap.xml").read_text())) == sorted(canonical)
    assert (out / "robots.txt").read_text() == f"User-agent: *\nAllow: /\n\nSitemap: {build.ORIGIN}/sitemap.xml\n"


@pytest.mark.parametrize("markup", ['<p style="color:red">x</p>', "<p style='color:red'>x</p>", "<p style=color:red>x</p>",
                                    '<p STYLE = "color:red">x</p>', "<STYLE>p{}</STYLE>", "<SCRIPT>f()</SCRIPT>",
                                    "<script defer>f()</script>", '<button onclick="f()">x</button>'])
def test_a_page_with_inline_style_or_script_stops_the_build(tmp_path: Path, monkeypatch, markup: str) -> None:
    # pack-ai-code-auditor-fd7b676660: only a lower-case tag or a double-quoted style was seen; the CSP blocks them all
    monkeypatch.delenv("AI_AUDIT_OPSEC_DENYLIST", raising=False)
    build = _build_module()
    page = build.page
    monkeypatch.setattr(build, "page", lambda *a, **kw: page(*a, **kw).replace("</main>", markup + "</main>"))
    with pytest.raises(SystemExit, match="has inline style or script"):
        build.build(tmp_path / "out", json.loads(TAPE.read_text()))


def test_text_that_only_shows_markup_is_not_inline_code() -> None:
    build = _build_module()
    assert build.inline_code(f"<p>{build.md('set `<p style=x>`, a style = b, <script>')}</p>"
                             '<script src="/a.js" defer></script>') == []


def test_javascript_urls_are_inline_code() -> None:
    build = _build_module()
    assert build.inline_code('<a href="  JavaScript:alert(1)">x</a><form action="/ok">') == [
        "href=javascript: on <a>",
    ]


@pytest.mark.parametrize("url", ["java\tscript:f()", "java\nscript:f()", "j&#13;avascript&Tab;:f()", "\x01 javascript:f()"])
def test_a_javascript_url_split_by_characters_a_browser_drops_stops_the_build(tmp_path: Path, monkeypatch, url: str) -> None:
    monkeypatch.delenv("AI_AUDIT_OPSEC_DENYLIST", raising=False)
    build = _build_module()
    page = build.page
    monkeypatch.setattr(build, "page", lambda *a, **kw: page(*a, **kw).replace("</main>", f'<a href="{url}">x</a></main>'))
    with pytest.raises(SystemExit, match="has inline style or script"):
        build.build(tmp_path / "out", json.loads(TAPE.read_text()))


def test_a_url_a_browser_would_not_run_is_not_inline_code() -> None:
    assert _build_module().inline_code('<a href="java script:f()">x</a><a href="/javascript:f()">y</a>') == []
