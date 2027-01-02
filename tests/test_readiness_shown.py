"""A readiness pack's check run on a PR's change (auditor/readiness_shown.py): what clears that PR's evidence labels
before it merges. Real git, no network."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from auditor import merge_trust, pr_labels, readiness_shown

ROOT = Path(__file__).resolve().parents[1]
PID = "pack-ready-demo-branch-rules"
RULES = ("diff --git a/.github/workflows/branch-rules.yml b/.github/workflows/branch-rules.yml\nnew file mode 100644\n"
         "--- /dev/null\n+++ b/.github/workflows/branch-rules.yml\n@@ -0,0 +1,6 @@\n+name: Branch rules\n+on: [push]\n"
         "+jobs:\n+  a:\n+    runs-on: x\n+    steps: [{run: check}]\n")
README = "diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n-hi\n+hello\n"


@pytest.fixture
def patched(tmp_path: Path):
    """``patched(diff)`` applies *diff* to a fresh repo as validate_patch does: (tree, index, applied diff). *gone* are
    files the repo's history holds and its tip has deleted."""
    made = iter(range(9))

    def make(diff: str, gone: dict[str, str] | None = None) -> tuple[Path, Path, str]:
        n = next(made)
        tree, patch, index = tmp_path / f"t{n}", tmp_path / f"{n}.patch", tmp_path / f"{n}.index"
        tree.mkdir()
        (tree / "README.md").write_text("hi\n")
        for name, text in (gone or {}).items():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_text(text)
        delete = [["rm", "-q", *gone], ["commit", "-qm", "y"]] if gone else []
        for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"], *delete):
            subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=tree, check=True)
        patch.write_text(diff)
        mode, err = merge_trust.apply_patch(tree, patch)
        assert mode, err
        return tree, index, merge_trust.applied_diff(tree, patch, mode, index)

    return make


def test_a_check_that_passes_on_the_patch_clears_that_diff_only(patched, tmp_path: Path) -> None:
    tree, index, applied = patched(RULES)
    got = readiness_shown.on_patch("demo", {PID: "branch_rules"}, tree, index)
    assert got[PID]["status"] == "pass"
    assert readiness_shown.record(tmp_path, repo="demo", applied=applied, got=got)
    assert readiness_shown.shown(tmp_path, "demo", RULES) == {PID}
    assert not readiness_shown.shown(tmp_path, "other", RULES)
    assert not readiness_shown.shown(tmp_path, "demo", RULES.replace("run: check", "run: other"))
    pack = pr_labels.PackEvidence(PID, status="in_progress", last_outcome="in_progress")
    assert pr_labels.evidence([pack], [], [PID]) == {}
    assert pr_labels.TEST_MISSING in pr_labels.evidence([pack], [])
    fixed = pr_labels.PackEvidence("pack-demo-0123456789", status="unverified", last_outcome="unverified")
    assert pr_labels.NEEDS_EVIDENCE in pr_labels.evidence([pack, fixed], [], [PID])  # it vouches for itself alone


@pytest.mark.parametrize("dev_passed_first", [False, True])
def test_a_check_dev_passed_and_lost_again_needs_a_new_run(patched, tmp_path: Path, dev_passed_first: bool) -> None:
    """The change merged and was reverted: the run from before says nothing for a PR that lands it again."""
    from datetime import UTC, datetime, timedelta

    from auditor.agent_pack import write_pack
    from auditor.readiness_packs import build_pack

    pack = build_pack("demo", {"id": "branch_rules", "label": "x", "status": "fail", "detail": "d"}, "d" * 40)
    pid, now = pack.work_item_id, datetime.now(UTC)
    _, _, applied = patched(RULES)
    readiness_shown.record(tmp_path, repo="demo", applied=applied, got={pid: {"check": "branch_rules", "status": "pass"}})

    def history(*steps: tuple[str, int]) -> None:
        pack.status = steps[-1][0]
        pack.status_history = [{"status": s, "note": "", "at": (now + timedelta(hours=h)).isoformat()} for s, h in steps]
        write_pack(pack, tmp_path, preserve_status=False)

    resolved = ("resolved", -1 if dev_passed_first else 1)
    for steps in ((("in_progress", 1),), (("in_progress", 1), ("open", 2)), (resolved,)):
        history(*steps)
        assert readiness_shown.shown(tmp_path, "demo", RULES) == {pid}, steps
    history(resolved, ("open", 2), ("in_progress", 3))
    assert not readiness_shown.shown(tmp_path, "demo", RULES)
    history(("resolved", -3), ("open", -2))  # reopened before the run: the run still counts
    assert readiness_shown.shown(tmp_path, "demo", RULES) == {pid}


def test_a_check_the_files_cannot_show_or_that_still_fails_shows_nothing(patched, tmp_path: Path) -> None:
    tree, index, applied = patched(README)
    got = readiness_shown.on_patch("demo", {"a": "branch_rules", "b": "test_env", "c": "ci_green", "d": "gone"},
                                   tree, index)
    assert got["a"]["status"] == "fail" and got["b"]["status"] == got["d"]["status"] == "unknown"
    assert got["c"]["status"] != "pass"
    assert not readiness_shown.record(tmp_path, repo="demo", applied=applied, got=got)
    assert readiness_shown.on_patch("demo", {"a": "branch_rules"}, tree, tmp_path / "no" / "index")["a"][
        "status"] != "pass"
    assert not readiness_shown.shown(tmp_path, "demo", README)


def test_a_doc_reference_to_a_deleted_directory_still_fails_on_the_patch(patched) -> None:
    """The history says what was deleted, so the patched files are read as a commit on the base, not a bare tree."""
    doc = ("diff --git a/AGENTS.md b/AGENTS.md\nnew file mode 100644\n--- /dev/null\n+++ b/AGENTS.md\n@@ -0,0 +1 @@\n"
           "+Read `guides/setup.md` first.\n")
    gone = {"guides/setup.md": "x\n"}
    tree, index, _ = patched(doc, gone=gone)
    assert readiness_shown.on_patch("demo", {PID: "doc_refs"}, tree, index)[PID]["status"] == "fail"
    tree, index, _ = patched(doc.replace("guides/setup.md", "README.md"), gone=gone)
    assert readiness_shown.on_patch("demo", {PID: "doc_refs"}, tree, index)[PID]["status"] == "pass"


def test_the_patchs_own_code_cannot_write_the_answer(patched) -> None:
    tree, index, _ = patched(README)
    (tree / ".github/workflows").mkdir(parents=True)
    (tree / ".github/workflows/branch-rules.yml").write_text("name: Branch rules\non: [push]\njobs: {}\n")
    assert readiness_shown.on_patch("demo", {PID: "branch_rules"}, tree, index)[PID]["status"] == "fail"
    src = (ROOT / "auditor/api_evidence.py").read_text(encoding="utf-8")
    body = src[src.index("def validate_patch_endpoint("):]
    assert body.index("readiness_shown.on_patch(") < body.index("val_result = validate_patch_tree(")


def test_a_check_that_takes_too_long_is_unknown(patched, monkeypatch) -> None:
    tree, index, _ = patched(RULES)
    monkeypatch.setattr(readiness_shown, "READ_TIMEOUT_S", 0.0)
    assert readiness_shown.on_patch("demo", {PID: "branch_rules"}, tree, index)[PID]["status"] == "unknown"


def test_only_the_labels_and_the_sweeper_read_it() -> None:
    readers = {f.name for f in (ROOT / "auditor").rglob("*.py")
               if "readiness_shown" in f.read_text(encoding="utf-8")} - {"readiness_shown.py"}
    # pr_state only sees that a record changed, and has pr_labeller work the labels out again
    assert readers == {"api_evidence.py", "pr_labeller.py", "pr_labels.py", "awaiting_evidence.py", "pr_state.py"}


def test_a_damaged_record_whose_packs_is_not_a_map_shows_nothing_and_breaks_nothing(patched, tmp_path: Path) -> None:
    """A damaged record shows nothing: a packs value that is a number, a flag or a list used to raise (or count a
    word of the list as a pack) and abort the audit run that asked."""
    import json

    tree, index, applied = patched(RULES)
    got = readiness_shown.on_patch("demo", {PID: "branch_rules"}, tree, index)
    assert readiness_shown.record(tmp_path, repo="demo", applied=applied, got=got)
    path = tmp_path / readiness_shown.RECORD_NAME
    good = path.read_text(encoding="utf-8").splitlines()[-1]
    damaged = [json.dumps({**json.loads(good), "packs": value}) for value in (5, True, ["x"])]
    path.write_text("\n".join([good, *damaged]) + "\n", encoding="utf-8")
    assert readiness_shown.shown(tmp_path, "demo", RULES) == {PID}
