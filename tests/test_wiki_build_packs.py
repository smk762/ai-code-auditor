"""Regression tests for wiki/build.py audit packs."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_wiki import FakeClient
from wiki import build as build_mod
from wiki.batch import Runner


def test_top_index_survives_a_write_that_dies_halfway(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "wiki"
    (root / "svc").mkdir(parents=True)
    (root / "svc" / "INDEX.json").write_text(json.dumps({"repo": "svc", "pages": [{"slug": "overview"}]}))
    build_mod._write_top_index(tmp_path)
    before = (root / "INDEX.json").read_text()

    real_fsync = os.fsync

    def full_disk(fd):  # a crash / full disk once the temp file holds data, before the rename
        if stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("No space left on device")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", full_disk)
    with pytest.raises(OSError):
        build_mod._write_top_index(tmp_path)
    monkeypatch.undo()

    assert (root / "INDEX.json").read_text() == before  # readers still see the whole old index
    assert json.loads(before)["repos"]["svc"]["pages"] == 1
    assert sorted(p.name for p in root.iterdir()) == ["INDEX.json", "svc"]  # no temp file left behind


def test_top_index_skips_malformed_repo_indexes(tmp_path: Path) -> None:
    root = tmp_path / "wiki"
    for name, body in {"good": {"repo": "good", "pages": [{"slug": "overview"}]},
                       "norepo": {"pages": []}, "alist": [1, 2], "scalar": 7}.items():
        (root / name).mkdir(parents=True)
        (root / name / "INDEX.json").write_text(json.dumps(body))
    build_mod._write_top_index(tmp_path)
    assert json.loads((root / "INDEX.json").read_text())["repos"] == {
        "good": {"built_at": None, "source_sha": None, "branch": None, "pages": 1}}


def test_build_top_index_survives_a_foreign_repo_index(ecosystem: Path) -> None:
    """A per-repo INDEX.json with a truthy non-string repo must not abort the top-level index.

    The file is what a foreign or older-format writer leaves under reports/wiki/<repo>/INDEX.json.
    ``build`` reads every one of them when it writes the top index; a list or dict ``repo`` used to
    raise TypeError before that write, so no repo's entry was updated.
    """
    root = ecosystem / "wiki"
    bodies = {
        "kept": {"repo": "kept", "built_at": "2026-01-01T00:00:00+00:00", "source_sha": "abc",
                 "branch": "dev", "pages": [{"slug": "overview"}]},
        "listrepo": {"repo": ["svc"], "pages": []},          # truthy, unhashable
        "dictrepo": {"repo": {"name": "svc"}, "pages": []},  # truthy, unhashable
        "intpages": {"repo": "intpages", "pages": 3},        # len() would raise
        "badbuilt": {"repo": "badbuilt", "built_at": ["2026"], "pages": []},
        "numrepo": {"repo": 1, "pages": []},                 # hashable, but not a str
    }
    for name, body in bodies.items():
        (root / name).mkdir(parents=True)
        (root / name / "INDEX.json").write_text(json.dumps(body))
    build_mod.build(["svc"], ecosystem, runner=Runner(ecosystem, client=FakeClient(), poll_s=0))
    repos = json.loads((root / "INDEX.json").read_text())["repos"]
    assert repos["kept"] == {"built_at": "2026-01-01T00:00:00+00:00", "source_sha": "abc",
                             "branch": "dev", "pages": 1}
    assert repos["svc"]["pages"] == 5
    assert set(repos) == {"kept", "svc"}


@pytest.mark.parametrize("previous", [
    [{"slug": "overview"}],                                  # top level is a list
    {"pages": [{"file": "overview.md"}]},                    # entry without slug
    {"pages": ["overview"]},                                 # non-dict entry
    {"pages": [{"slug": "overview"}]},                       # entry without file
])
def test_write_repo_ignores_a_malformed_previous_index(tmp_path: Path, previous) -> None:
    from types import SimpleNamespace

    d = tmp_path / "wiki" / "_public" / "svc"
    d.mkdir(parents=True)
    (d / "INDEX.json").write_text(json.dumps(previous))
    (d / "overview.md").write_text("# old\n")
    report = build_mod.BuildReport(repos={"svc": build_mod.RepoResult("svc")})
    c = {"repo": SimpleNamespace(path=str(tmp_path)), "root": tmp_path, "verify": {}, "requested": set()}
    assert build_mod._write_repo("svc", c, {}, report, tmp_path, public=True) == []
    idx = json.loads((d / "INDEX.json").read_text())
    assert idx["repo"] == "svc" and idx["pages"] == []


def test_public_variant_keeps_raw_drafts_and_dropped_claims_out_of_the_export(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    class _Rep:
        def to_dict(self):
            return {}

    monkeypatch.setattr(build_mod.citations, "drop_failed_claims",
                        lambda text, root: ("# Public page\n", ["internal claim that failed citation"]))
    monkeypatch.setattr(build_mod.citations, "check", lambda md, root: _Rep())
    monkeypatch.setattr(build_mod.citations, "cited_files", lambda *a, **k: {})
    monkeypatch.setattr(build_mod.citations, "cited_ranges", lambda *a, **k: {})
    report = build_mod.BuildReport(repos={"svc": build_mod.RepoResult("svc")})
    checked = {"cid": SimpleNamespace(ok=True, text="RAW SECRET DRAFT", error="", stop_reason="")}
    c = {"repo": SimpleNamespace(path=str(tmp_path)), "root": tmp_path,
         "verify": {"overview": "cid"}, "requested": {"overview"}}
    assert build_mod._write_repo("svc", c, checked, report, tmp_path, public=True) == ["overview"]
    public = tmp_path / "wiki" / "_public" / "svc"
    idx = json.loads((public / "INDEX.json").read_text())
    page = next(p for p in idx["pages"] if p["slug"] == "overview")
    blob = (public / "overview.md").read_text()
    assert "RAW SECRET DRAFT" not in blob and "internal claim" not in blob
    assert page["dropped_claims"] == [] and page["dropped_claim_count"] == 1
    assert not (tmp_path / "wiki" / "_raw_public").exists()
    # every regular file, not only *.md: INDEX.json and any other extension must not hold the draft or claim
    raw = "".join(p.read_text() for p in tmp_path.rglob("*") if p.is_file())
    assert "RAW SECRET DRAFT" not in raw and "internal claim" not in raw


def test_public_build_does_not_scan_notes_for_skipped_repos(tmp_path: Path, monkeypatch) -> None:
    from auditor.config import RepoConfig
    from wiki import notes as notes_mod
    from wiki import public

    class _Cfg:
        repos = [RepoConfig("argus-good", str(tmp_path)), RepoConfig("argus-private", str(tmp_path)),
                 RepoConfig("voluptas", str(tmp_path))]

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    monkeypatch.setattr(public, "public_inputs", lambda *a, **k: (
        lambda s: s, "", {"argus-good": "public", "argus-private": "private", "voluptas": "public"}))
    scanned: list[str] = []

    def scan(repo, out):
        scanned.append(repo.name)
        raise RuntimeError("mirror missing")

    monkeypatch.setattr(notes_mod, "scan_notes", scan)
    rep = build_mod.build(None, tmp_path / "reports", dry_run=True, public=True, runner=object())
    assert scanned == ["argus-good"]
    assert rep.repos["argus-private"].skipped == "not a public argus repo"
    assert rep.repos["voluptas"].skipped == "not a public argus repo"


def test_a_cut_short_draft_is_asked_again_on_the_next_build(ecosystem: Path) -> None:
    """A draft that stopped at max_tokens was stored and served from the store on every rerun, so the page
    failed until someone cleared the store by hand."""
    fake = FakeClient()
    original = fake.messages.batches.results

    def cut_overview_drafts(bid):
        for e in original(bid):
            if e.custom_id.startswith("d-svc-overview"):
                msg = SimpleNamespace(**{**vars(e.result.message), "stop_reason": "max_tokens"})
                e = SimpleNamespace(custom_id=e.custom_id, result=SimpleNamespace(type="succeeded", message=msg))
            yield e

    fake.messages.batches.results = cut_overview_drafts
    rep = build_mod.build(["svc"], ecosystem, runner=Runner(ecosystem, client=fake, poll_s=0))
    assert rep.repos["svc"].pages_failed == {"overview": "draft: max_tokens"}

    fake.messages.batches.results = original  # the model answers in full this time
    rep = build_mod.build(["svc"], ecosystem, runner=Runner(ecosystem, client=fake, poll_s=0))
    assert "overview" in rep.repos["svc"].pages_written and not rep.repos["svc"].pages_failed


def test_incremental_build_never_reuses_a_page_file_outside_the_wiki(ecosystem: Path) -> None:
    # pack-ai-code-auditor-aadb2621f4
    fake = FakeClient()
    build_mod.build(["svc"], ecosystem, runner=Runner(ecosystem, client=fake, poll_s=0))
    secret = ecosystem / "secret.md"
    secret.write_text("LEAKED PAGE\n")
    idx_path = ecosystem / "wiki" / "svc" / "INDEX.json"
    idx = json.loads(idx_path.read_text())
    for page in idx["pages"]:
        if page["slug"] == "overview":
            page["file"] = "../../secret.md"
    idx_path.write_text(json.dumps(idx))
    build_mod.build(["svc"], ecosystem, runner=Runner(ecosystem, client=fake, poll_s=0),
                    pages={"svc": {"architecture"}})
    kept = {p["slug"]: p for p in json.loads(idx_path.read_text())["pages"]}
    assert kept.get("overview", {}).get("file") != "../../secret.md"
    # the leak itself: the secret's text must not reach any file the build wrote, whether or not overview is kept
    assert [p for p in (ecosystem / "wiki").rglob("*") if p.is_file() and b"LEAKED PAGE" in p.read_bytes()] == []


def test_requested_page_without_verification_id_is_reported_failed(tmp_path: Path) -> None:
    d = tmp_path / "wiki" / "_public" / "svc"
    d.mkdir(parents=True)
    (d / "INDEX.json").write_text(json.dumps({"pages": [{"slug": "overview", "file": "overview.md"}]}))
    (d / "overview.md").write_text("# old\n")
    report = build_mod.BuildReport(repos={"svc": build_mod.RepoResult("svc")})
    c = {"repo": SimpleNamespace(path=str(tmp_path)), "root": tmp_path, "verify": {},
         "requested": {"overview"}}
    build_mod._write_repo("svc", c, {}, report, tmp_path, public=True)
    assert "overview" in report.repos["svc"].pages_failed


def test_missing_draft_result_records_page_failure_instead_of_keyerror(
    ecosystem: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pack-ai-code-auditor-196915ca7b: if runner.run('drafts', ...) omits one page's dcid, build must
    record a pages_failed entry for that page rather than crashing with KeyError."""
    fake = FakeClient()
    runner = Runner(ecosystem, client=fake, poll_s=0)
    real_run = runner.run

    def drop_overview_draft(stage, reqs):
        out, st = real_run(stage, reqs)
        if stage == "drafts":
            out = {cid: r for cid, r in out.items() if not cid.startswith("d-svc-overview")}
        return out, st

    monkeypatch.setattr(runner, "run", drop_overview_draft)
    rep = build_mod.build(["svc"], ecosystem, runner=runner)
    assert "overview" in rep.repos["svc"].pages_failed
    assert "missing" in rep.repos["svc"].pages_failed["overview"]
    assert "architecture" in rep.repos["svc"].pages_written


def test_write_repo_refuses_repo_name_escaping_wiki_dir(ecosystem: Path) -> None:
    """pack-ai-code-auditor-17bac8213a: build() must refuse writing raw drafts outside wiki/_raw (e.g. via symlink)."""
    from argus_cortex.fs import PathRefused

    outside = ecosystem / "outside"
    outside.mkdir(parents=True)
    raw_root = ecosystem / "wiki" / "_raw"
    raw_root.mkdir(parents=True)
    (raw_root / "svc").symlink_to(outside)
    with pytest.raises(PathRefused):
        build_mod.build(["svc"], ecosystem, runner=Runner(ecosystem, client=FakeClient(), poll_s=0),
                        pages={"svc": {"overview"}})
    assert not (outside / "overview.md").exists()


def test_build_refuses_symlinked_raw_repo_dir_outside_wiki_root(ecosystem: Path) -> None:
    from argus_cortex.fs import PathRefused

    outside = ecosystem / "outside_raw"
    outside.mkdir(parents=True)
    raw_root = ecosystem / "wiki" / "_raw"
    raw_root.mkdir(parents=True)
    (raw_root / "svc").symlink_to(outside)

    runner = Runner(ecosystem, client=FakeClient(), poll_s=0)
    with pytest.raises(PathRefused):
        build_mod.build(["svc"], ecosystem, runner=runner)
    assert list(outside.iterdir()) == []
