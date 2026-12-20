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


def test_the_sitemap_lists_every_page_by_its_canonical_link_and_robots_names_it(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AI_AUDIT_OPSEC_DENYLIST", raising=False)
    build, out = _build_module(), tmp_path / "out"
    build.build(out, json.loads(TAPE.read_text()))
    pages = [f.read_text(encoding="utf-8") for f in out.rglob("*.html")]
    canonical = [url for html in pages for url in re.findall(r'<link rel="canonical" href="([^"]+)">', html)]
    assert len(canonical) == len(pages) - 1  # every page but the 404
    assert sorted(re.findall(r"<loc>([^<]+)</loc>", (out / "sitemap.xml").read_text())) == sorted(canonical)
    assert (out / "robots.txt").read_text() == f"User-agent: *\nAllow: /\n\nSitemap: {build.ORIGIN}/sitemap.xml\n"
