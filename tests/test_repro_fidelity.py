"""Do repro tests exercise the bug their pack describes (#251): a hand-labelled report that moves nothing.

The findings and tests here are written for the tests. Real queue items quote findings, so the queue is
gitignored and the labels live outside git."""
from __future__ import annotations

import inspect
import json
import re
import subprocess
from pathlib import Path

import pytest

from auditor import repro_fidelity as rf
from auditor import trust_metrics as tm

REPO_ROOT = Path(__file__).resolve().parents[1]


def view(pid: str, *, kind: str = "repro", status: str = "resolved", repo: str = "x", at: str = "2026-11-20T00:00:00",
         tests: list[str] | None = None) -> tm.PackView:
    ev = {"kind": kind, "finding_type": "bug", "at": at, "base_sha": "a" * 40, "changed": {"code": 1, "tests": 1},
          "repro": {"repro": tests if tests is not None else [f"tests/test_app.py::test_{pid}"]}}
    return tm.pack_view({
        "work_item_id": pid, "kind": "nightly", "status": status, "repo": {"name": repo},
        "location": {"file_path": f"/m/{repo}/app.py", "line": 3, "code_snippet": "  3| def f(x):"},
        "narrative": {"title": f"Bug {pid}", "description": f"f mishandles {pid}"},
        "verification": {"evidence": ev},
        "status_history": [{"status": status, "at": at, "note": ""}],
    })


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _mirror(tmp_path: Path) -> tuple[Path, str]:
    """A repo whose one fix commit carries a Pack: trailer and adds the repro test."""
    m = tmp_path / "mirror"
    (m / "tests").mkdir(parents=True)
    _git(m, "init", "-q", "-b", "dev")
    _git(m, "config", "user.email", "t@example.com")
    _git(m, "config", "user.name", "t")
    (m / "app.py").write_text("def f(x):\n    return x\n")
    (m / "tests/test_app.py").write_text(
        "import pytest\n\n\nclass TestF:\n    @pytest.mark.parametrize('v', [1, 2])\n    def test_p1(self, v):\n"
        "        assert v\n\n\ndef test_other():\n    assert True\n")
    _git(m, "add", "-A")
    _git(m, "commit", "-q", "-m", "Fix f\n\nPack: pack-p1")
    return m, _git(m, "rev-parse", "HEAD")


# ── report ───────────────────────────────────────────────────────────────────

def test_only_repro_resolutions_are_in_scope_and_unclear_never_counts() -> None:
    packs = [view("a"), view("b"), view("w", kind="waiver"), view("u", status="unverified")]
    r = rf.report(packs, labels={"a": "adjacent", "b": "unclear", "w": "unrelated", "gone": "adjacent", "a2": "bogus"})
    assert r["repro_resolved"] == 2 and r["informational"] is True
    assert r["labels"] == {"exercises_the_bug": 0, "adjacent": 1, "unrelated": 0, "unclear": 1}
    assert r["n"] == 1 and r["status"] == "insufficient"


def test_the_share_is_insufficient_below_the_minimum_sample_and_measured_at_it() -> None:
    packs = [view(f"p{i}", repo=f"r{i % 2}") for i in range(rf.MIN_LABELS)]
    labels = {f"p{i}": ("adjacent" if i % 5 == 0 else "exercises_the_bug") for i in range(rf.MIN_LABELS - 1)}
    assert rf.report(packs, labels=labels)["status"] == "insufficient"
    labels[f"p{rf.MIN_LABELS - 1}"] = "exercises_the_bug"
    r = rf.report(packs, labels=labels)
    assert r["status"] == "measured" and r["n"] == rf.MIN_LABELS and r["exercises_rate"] == 0.8
    assert set(r["by_repo"]) == {"r0", "r1"}


def test_labels_live_outside_git_and_a_missing_or_bad_file_is_empty(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_EVAL_DIR", str(tmp_path))
    assert rf.labels_path() == tmp_path / rf.LABELS_NAME
    assert rf.load_labels() == {}
    rf.labels_path().write_text("{not json")
    assert rf.load_labels() == {}
    rf.labels_path().write_text(json.dumps({"labels": {"p1": "adjacent"}}))
    assert rf.load_labels() == {"p1": "adjacent"}


def test_the_queue_quoting_findings_is_gitignored() -> None:
    r = subprocess.run(["git", "check-ignore", "-q", f"reports/{rf.QUEUE_NAME}"], cwd=REPO_ROOT, check=False)
    assert r.returncode == 0, "the repro-fidelity queue quotes findings: it must never be committable"


# ── the rules: labels move nothing ───────────────────────────────────────────

def test_labels_change_no_status_headline_or_gate(monkeypatch) -> None:
    packs = [view("a"), view("b"), view("w", kind="waiver")]
    before = [(p.id, p.status, json.dumps(p.evidence, sort_keys=True)) for p in packs]
    now = tm.datetime(2026, 11, 29, tzinfo=tm.UTC)
    labelled = tm.compute(packs, [], None, None, now=now,
                          fidelity_labels=dict.fromkeys(("a", "b"), "unrelated"))
    unlabelled = tm.compute(packs, [], None, None, now=now)
    assert [(p.id, p.status, json.dumps(p.evidence, sort_keys=True)) for p in packs] == before
    assert labelled["repro_fidelity"]["labels"]["unrelated"] == 2
    def strip(r: dict) -> dict:
        return {k: v for k, v in r.items() if k != "repro_fidelity"}

    assert strip(labelled) == strip(unlabelled)  # headline and every metric the gates read are unchanged
    assert "repro_fidelity" not in labelled["headline"]
    assert "repro_fidelity" not in inspect.getsource(tm.headline)


def test_nothing_that_resolves_closes_or_measures_packs_reads_the_labels() -> None:
    root = Path(rf.__file__).resolve().parent
    for mod in ("evidence", "validator", "class_packs", "pack_gc", "revalidate", "agent_pack", "trust_eval",
                "autonomy", "extraction", "structure_packs", "outcome_causes", "harness_changes", "pack_classes"):
        src = (root / f"{mod}.py").read_text(encoding="utf-8")
        assert "repro_fidelity" not in src, f"{mod}.py reads repro-fidelity labels: they are a report, never evidence"
    # trust_metrics only writes the report next to the others and builds the queue
    tm_src = (root / "trust_metrics.py").read_text(encoding="utf-8")
    used = set(re.findall(r"repro_fidelity\.(\w+)", tm_src))
    assert used <= {"report", "load_labels", "queue_items", "fix_commits", "write_queue"}, used


# ── the queue ────────────────────────────────────────────────────────────────

def test_source_of_a_test_follows_its_class_and_drops_parameters() -> None:
    text = "class TestF:\n    def test_a(self):\n        assert 1\n\n\ndef test_b():\n    assert 2\n"
    assert rf.source_of_test(text, "t.py::TestF::test_a[x-1]") == "def test_a(self):\n        assert 1"
    assert rf.source_of_test(text, "t.py::test_b") == "def test_b():\n    assert 2"
    assert rf.source_of_test(text, "t.py::test_gone") is None
    assert rf.source_of_test("def (:", "t.py::test_b") is None


def test_the_first_fix_is_the_earliest_in_time_whatever_repo_or_offset_it_has() -> None:
    def c(sha: str, date: str) -> dict[str, str]:
        return {"sha": sha, "date": date, "message": "fix\n\nPack: pack-p1"}

    later, first = c("b" * 40, "2026-12-02T09:00:00+00:00"), c("a" * 40, "2026-12-02T10:00:00+08:00")
    undated = c("c" * 40, "")
    want = {"pack-p1": {"repo": "y", "sha": "a" * 40}}
    assert rf.fix_commits({"x": [later, undated], "y": [first]}) == want
    assert rf.fix_commits({"y": [undated, later, first]}) == want


def test_the_queue_reads_tests_from_the_fix_commit_and_never_writes_the_mirror(tmp_path: Path) -> None:
    m, sha = _mirror(tmp_path)
    head, status = _git(m, "rev-parse", "HEAD"), _git(m, "status", "--porcelain")
    commits = rf.fix_commits({"x": tm.MirrorCommits(m).commits("2000-01-01")})
    assert commits == {"pack-p1": {"repo": "x", "sha": sha}}
    items = rf.queue_items([view("pack-p1", tests=["tests/test_app.py::TestF::test_p1[1]", "tests/test_app.py::test_other"])],
                           mirrors={"x": m}, commits=commits)
    [it] = items
    assert it["fix_sha"] == sha and it["note"] == ""
    assert [t["id"] for t in it["tests"]] == ["tests/test_app.py::TestF::test_p1[1]", "tests/test_app.py::test_other"]
    assert "def test_p1(self, v):" in it["tests"][0]["source"]
    assert it["description"] == "f mishandles pack-p1" and it["path"] == "app.py" and it["repro_count"] == 2
    assert _git(m, "rev-parse", "HEAD") == head and _git(m, "status", "--porcelain") == status


def test_without_a_trailer_or_mirror_the_item_says_what_it_shows(tmp_path: Path) -> None:
    m, _ = _mirror(tmp_path)
    [no_trailer] = rf.queue_items([view("p9", tests=["tests/test_app.py::test_other"])], mirrors={"x": m}, commits={})
    assert no_trailer["fix_sha"] == "" and "as on dev now" in no_trailer["note"]
    [no_mirror] = rf.queue_items([view("p1")], mirrors={}, commits={})
    assert no_mirror["tests"] == [] and "test ids only" in no_mirror["note"]
    assert no_mirror["repro_tests"] == ["tests/test_app.py::test_p1"]


def test_git_show_refuses_paths_and_refs_that_could_be_options(tmp_path: Path) -> None:
    m, sha = _mirror(tmp_path)
    assert rf._git_show(m, sha, "tests/test_app.py") is not None
    assert rf._git_show(m, "--output=/tmp/x", "app.py") is None
    assert rf._git_show(m, sha, "-p") is None
    assert rf._git_show(m, sha, "../etc/passwd") is None


def test_the_queue_takes_the_newest_and_repos_in_turn() -> None:
    packs = [view(f"a{i}", repo="a", at=f"2026-11-{10 + i:02d}") for i in range(4)] + [view("b0", repo="b")]
    items = rf.queue_items(packs, mirrors={}, commits={}, limit=4)
    assert len(items) == 4 and "a0" not in {it["pack_id"] for it in items}  # the oldest falls out
    assert [it["repo"] for it in items[:2]] == ["a", "b"]
    assert items == rf.queue_items(packs, mirrors={}, commits={}, limit=4)  # a fixed order


def test_the_trust_refresh_writes_the_queue(tmp_path: Path, monkeypatch) -> None:
    def build(out, *, fidelity_items, **kw):
        fidelity_items += rf.queue_items([view("a")], mirrors={}, commits={})
        return tm.compute([view("a")], [], None, None)

    monkeypatch.setattr(tm, "build", build)
    tm.refresh(tmp_path)
    assert [it["pack_id"] for it in json.loads((tmp_path / rf.QUEUE_NAME).read_text())["items"]] == ["a"]
    assert json.loads((tmp_path / tm.REPORT_NAME).read_text())["repro_fidelity"]["repro_resolved"] == 1


def _queue(tmp_path: Path) -> None:
    rf.write_queue(tmp_path, rf.queue_items([view("a"), view("b")], mirrors={}, commits={}), at="2026-11-29T00:00:00")


def test_save_label_records_clears_and_refuses_what_it_cannot_place(tmp_path: Path) -> None:
    _queue(tmp_path)
    path = tmp_path / "eval" / "labels.json"
    assert rf.save_label("a", "adjacent", output_dir=tmp_path, path=path)["labelled"] == 1
    assert rf.save_label("b", "unclear", output_dir=tmp_path, path=path)["labelled"] == 1
    rf.save_label("a", "", output_dir=tmp_path, path=path)
    assert rf.load_labels(path) == {"b": "unclear"}
    with pytest.raises(ValueError):
        rf.save_label("a", "made_up", output_dir=tmp_path, path=path)
    with pytest.raises(KeyError):
        rf.save_label("nope", "adjacent", output_dir=tmp_path, path=path)
    path.write_text("{half written")
    with pytest.raises(ValueError):
        rf.save_label("a", "adjacent", output_dir=tmp_path, path=path)
    assert path.read_text() == "{half written"


def test_save_label_rejects_falsy_non_dict_labels(tmp_path: Path) -> None:
    _queue(tmp_path)
    path = tmp_path / "eval" / "labels.json"
    path.parent.mkdir()
    for invalid in ([], "", 0, False):
        path.write_text(json.dumps({"labels": invalid}))
        with pytest.raises(ValueError):
            rf.save_label("a", "adjacent", output_dir=tmp_path, path=path)
        assert json.loads(path.read_text()) == {"labels": invalid}


# ── the API ──────────────────────────────────────────────────────────────────

def test_label_endpoints(client, tmp_path: Path) -> None:
    assert client.get("/audit/repro-labels.json").status_code == 404
    _queue(tmp_path)
    q = client.get("/audit/repro-labels.json").json()
    assert q["labelled"] == 0 and q["min_sample"] == rf.MIN_LABELS and len(q["choices"]) == len(rf.LABEL_CHOICES)
    r = client.post("/audit/repro-labels", json={"pack_id": "a", "label": "exercises_the_bug"})
    assert r.status_code == 200 and r.json()["labelled"] == 1
    assert rf.load_labels() == {"a": "exercises_the_bug"}  # in AI_AUDIT_EVAL_DIR (a temp dir under test)
    assert client.post("/audit/repro-labels", json={"pack_id": "a", "label": "bogus"}).status_code == 422
    assert client.post("/audit/repro-labels", json={"pack_id": "nope", "label": "adjacent"}).status_code == 404


def test_saving_a_label_needs_the_token(client, tmp_path: Path, monkeypatch) -> None:
    _queue(tmp_path)
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "s3cret-token-value")
    assert client.post("/audit/repro-labels", json={"pack_id": "a", "label": "adjacent"}).status_code == 401
    ok = client.post("/audit/repro-labels", json={"pack_id": "a", "label": "adjacent"},
                     headers={"X-API-Token": "s3cret-token-value"})
    assert ok.status_code == 200


def test_the_queue_endpoint_never_reads_packs(client, tmp_path: Path, monkeypatch) -> None:
    _queue(tmp_path)

    def boom(*a, **k):
        raise AssertionError("the labelling queue must be served from its file, not by loading packs")

    monkeypatch.setattr(tm, "load_packs", boom)
    assert client.get("/audit/repro-labels.json").status_code == 200


def test_a_redefined_test_resolves_to_the_definition_pytest_runs() -> None:
    """pack-ai-code-auditor-054fff8a17: the first, shadowed definition was returned."""
    text = "def test_a():\n    assert 'old'\n\n\ndef test_a():\n    assert 'new'\n"
    assert rf.source_of_test(text, "t.py::test_a") == "def test_a():\n    assert 'new'"


def test_save_label_refuses_symlinked_lock_outside_labels_dir(tmp_path: Path) -> None:
    """pack-ai-code-auditor-1f2cc10504: save_label must guard its lock file path with safe_join."""
    from argus_cortex.fs import PathRefused

    _queue(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    labels_dir = tmp_path / "labels"
    labels_dir.mkdir()
    (labels_dir / ".labels.json.lock").symlink_to(outside)
    with pytest.raises(PathRefused):
        rf.save_label("a", "adjacent", output_dir=tmp_path, path=labels_dir / "labels.json")
    assert outside.read_text(encoding="utf-8") == "keep"
