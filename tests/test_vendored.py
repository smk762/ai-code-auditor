"""Vendored copies (#303): never scanned or packed in the consumer, unless the copy has been edited."""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from auditor import trust_metrics as tm
from auditor import vendored
from auditor.config import RepoConfig
from auditor.pack_gc import Mirror, plan
from auditor.repo_scanner import scan_repo

T0 = datetime(2026, 11, 1, tzinfo=UTC)
COPY = b"export function sync() { /* shared */ }\n"


def _manifest(files: dict[str, bytes], dest: str = "vendor/dh") -> str:
    return json.dumps({"name": "dh-shared", "dest": dest,
                       "files": {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}})


def _repo(tmp_path: Path, *, edited: bool = False) -> Path:
    """web/ vendors sync-shared.mjs (pinned), an unpinned third-party file sits under lib/vendor/, and
    src/app.js is the repo's own code."""
    (tmp_path / "web" / "vendor" / "dh").mkdir(parents=True)
    (tmp_path / "web" / ".dh-shared.json").write_text(_manifest({"sync-shared.mjs": COPY}))
    (tmp_path / "web" / "vendor" / "dh" / "sync-shared.mjs").write_bytes(COPY + (b"// local fix\n" if edited else b""))
    (tmp_path / "lib" / "vendor").mkdir(parents=True)
    (tmp_path / "lib" / "vendor" / "three-pass.js").write_text("export class Pass {}\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.js").write_text("export const app = 1;\n")
    return tmp_path


def _scanned(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in scan_repo(RepoConfig(name="r", path=str(root)))}


def test_an_unedited_pinned_copy_and_third_party_vendor_code_are_not_scanned(tmp_path: Path) -> None:
    assert _scanned(_repo(tmp_path)) == {"src/app.js"}


def test_an_edited_copy_is_the_repos_own_code_and_is_scanned(tmp_path: Path) -> None:
    """The skip never hides an edit: a copy whose hash no longer matches its pin is scanned."""
    assert "web/vendor/dh/sync-shared.mjs" in _scanned(_repo(tmp_path, edited=True))


def test_a_broken_manifest_pins_nothing(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "web" / ".dh-shared.json").write_text("{not json")
    # Unpinned, the copy still sits under a vendor/ directory, so it is third-party code.
    v = vendored.for_checkout(root)
    assert v.pinned == {}
    assert v.why("web/vendor/dh/sync-shared.mjs", vendored.disk_reader(root)).startswith("vendored third-party")


def test_a_pinned_copy_outside_a_vendor_dir_is_judged_by_its_pin(tmp_path: Path) -> None:
    (tmp_path / "shared").mkdir()
    (tmp_path / ".dh-shared.json").write_text(_manifest({"tokens.js": COPY}, dest="shared"))
    (tmp_path / "shared" / "tokens.js").write_bytes(COPY)
    v, read = vendored.for_checkout(tmp_path), vendored.disk_reader(tmp_path)
    assert v.why("shared/tokens.js", read).startswith("a vendored copy pinned by .dh-shared.json")
    (tmp_path / "shared" / "tokens.js").write_bytes(COPY + b"//\n")
    assert v.why("shared/tokens.js", read) == ""


# ── pack GC ──────────────────────────────────────────────────────────────────

class BlobMirror(Mirror):
    def __init__(self, files: dict[str, bytes]):
        self.path, self.ref = Path("/m"), "origin/dev"
        self._files = set(files)
        self._blobs = files
        self._text = {k: v.decode().splitlines() for k, v in files.items()}

    def blob(self, path: str) -> bytes | None:
        return self._blobs.get(path)

    def last_change(self, path: str) -> datetime | None:
        return None


def _pack(pid: str, path: str, status: str = "open") -> tm.PackView:
    return tm.pack_view({
        "work_item_id": pid, "kind": "nightly", "status": status, "repo": {"name": "x"},
        "location": {"file_path": path, "line": 1, "code_snippet": "    1| export function sync() {"},
        "narrative": {"title": "cleanup trusts lock-file paths"},
        "provenance": {"detected_at": T0.isoformat(), "run_id": "r0"}, "governance": {},
    })


def _mirror(copy: bytes) -> BlobMirror:
    return BlobMirror({"web/.dh-shared.json": _manifest({"sync-shared.mjs": COPY}).encode(),
                       "web/vendor/dh/sync-shared.mjs": copy, "src/app.js": b"export const app = 1;\n"})


def test_gc_closes_open_packs_on_an_unedited_vendored_copy_and_keeps_wontfix() -> None:
    packs = [_pack("v", "web/vendor/dh/sync-shared.mjs"), _pack("w", "web/vendor/dh/sync-shared.mjs", "wontfix"),
             _pack("own", "src/app.js")]
    res = plan(packs, [], {"x": _mirror(COPY)}, now=T0 + timedelta(days=1))
    assert {c.pack_id: c.rule for c in res["closures"]} == {"v": "vendored"}
    assert "pinned by web/.dh-shared.json" in res["closures"][0].reason


def test_gc_leaves_a_pack_on_an_edited_copy_or_an_unreadable_listing_alone() -> None:
    packs = [_pack("v", "web/vendor/dh/sync-shared.mjs")]
    assert plan(packs, [], {"x": _mirror(COPY + b"// local\n")}, now=T0 + timedelta(days=1))["closures"] == []
    unknown = _mirror(COPY)
    unknown._files, unknown._files_failed = None, True  # ls-tree failed: nothing is known to be vendored
    assert unknown.vendored_why("web/vendor/dh/sync-shared.mjs") == ""


# ── diff audit and merge refresh ─────────────────────────────────────────────

def test_a_diff_audit_reviews_the_repos_own_change_and_not_the_vendored_copy(tmp_path: Path, monkeypatch) -> None:
    """A re-vendoring merge changes the copy; only the repo's own code in the same diff is reviewed."""
    import auditor.diff_auditor as da
    from auditor.contracts import ImpactResult

    root = _repo(tmp_path)
    (root / "src" / "app.py").write_text("def f():\n    return 1\n")
    diff = ("diff --git a/web/vendor/dh/sync-shared.mjs b/web/vendor/dh/sync-shared.mjs\n"
            "--- a/web/vendor/dh/sync-shared.mjs\n+++ b/web/vendor/dh/sync-shared.mjs\n"
            "@@ -1 +1 @@\n-export function old() {}\n+export function sync() { /* shared */ }\n"
            "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n"
            "@@ -1,2 +1,2 @@\n def f():\n-    return 0\n+    return 1\n")
    seen: list[list[str]] = []

    class FakeLLM:
        def __init__(self, **kw):
            pass

        def analyze_code(self, unit, repo_path=None):
            return []

    monkeypatch.setattr(da.repo_resolver, "resolve_repo_path", lambda repo: root)
    monkeypatch.setattr(da, "analyze_impact", lambda rp, changed: seen.append(sorted(changed)) or
                        ImpactResult(directly_changed=frozenset(changed), transitively_affected=frozenset()))
    monkeypatch.setattr(da, "build_repo_briefing", lambda *a, **k: "")
    monkeypatch.setattr(da, "LLMClient", FakeLLM)
    statics: list[list[str]] = []
    monkeypatch.setattr(da, "run_static_checks_on_files",
                        lambda name, files, root=None, **_: statics.append(list(files)) or [])
    da.run_diff_audit(RepoConfig(name="r", path=str(root)), diff)
    assert seen == [["src/app.py"]]
    assert statics == [[str(root / "src" / "app.py")]]  # the static pass never sees the copy either (#647)


# ── static checks (#647) ─────────────────────────────────────────────────────

def test_static_findings_on_a_vendored_copy_are_dropped_and_the_repos_own_are_kept(tmp_path: Path, monkeypatch) -> None:
    """The whole-repo static pass runs over everything, so a bandit (or any scanner's) hit on a pinned copy or on
    vendor/ code would become a pack that pack GC closes and the next scan reopens. The same hit in the repo's own
    code is still reported."""
    import subprocess

    from auditor import static_tools, suite_rules, workaround
    from auditor.contracts import Finding

    root = _repo(tmp_path)
    copy, third, own = "web/vendor/dh/sync-shared.mjs", "lib/vendor/three-pass.js", "src/app.js"
    (root / "web" / "vendor" / "dh" / "tool.py").write_text("x = 1\n")  # under vendor/, unpinned
    hit = {"test_id": "B602", "test_name": "subprocess_popen_with_shell_equals_true", "issue_severity": "HIGH",
           "line_number": 1, "issue_text": "shell=True", "code": "1 x"}
    bandit = {"results": [{**hit, "filename": str(root / p)} for p in (copy, "web/vendor/dh/tool.py", own)]}

    def fake_run(cmd, **kw):
        out = bandit if "bandit" in cmd[0] else {"results": [], "errors": []}
        return subprocess.CompletedProcess(cmd, 1, json.dumps(out), "")

    def other(source: str):
        return lambda name, path, *a, **k: [
            Finding(id=f"{source}:x:{p}:1", type="security", severity="MEDIUM", repo=name, file_path=p, line=1,
                    title="t", description="", evidence="", recommendation="", source=source) for p in (third, own)]

    monkeypatch.setattr(static_tools, "tool_path", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(static_tools.subprocess, "run", fake_run)
    monkeypatch.setattr(suite_rules, "scan", other("suite_rules"))
    monkeypatch.setattr(workaround, "scan", other("workaround"))

    found = static_tools.run_static_checks("r", str(root))
    assert sorted((f.source, f.file_path) for f in found) == [
        ("bandit", str(root / own)), ("suite_rules", own), ("workaround", own)]

    # An edited copy is the repo's own code now: its hit is reported.
    (root / copy).write_bytes(COPY + b"// local fix\n")
    assert str(root / copy) in {f.file_path for f in static_tools.run_static_checks("r", str(root))}


def test_disk_reader_never_reads_outside_the_checkout(tmp_path: Path) -> None:
    # pack-ai-code-auditor-e8a857c4d4
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.json").write_bytes(b'{"dest": "x", "files": {}}')
    root = tmp_path / "root"
    root.mkdir()
    read = vendored.disk_reader(root)
    assert read("../outside/secret.json") is None
    (root / "ok.json").write_bytes(b"{}")
    assert read("ok.json") == b"{}"
