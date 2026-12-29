"""Evidence for ``cortex_dedupe`` packs: resolved only when the shared-helper copy is really gone, and reopened when a
later scan of ``dev`` still finds it."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import agent_pack, evidence, shared_helper_packs as shp, shared_helpers, suite_rules, validator
from auditor.audit_api import app
from tests.toy_env import toy_python

RULE = "cortex-util-copy"
PATH = "app/util.py"
# Stands in for argus-ci's check.py: like the real rule it needs the name and the body, and skips test dirs.
CHECK = """
import ast, json, pathlib, sys
root = pathlib.Path(sys.argv[sys.argv.index('--root') + 1])
hits = [{'rule': 'cortex-util-copy', 'path': p.relative_to(root).as_posix(), 'line': n.lineno}
        for p in root.rglob('*.py') if 'tests' not in p.parts
        for n in ast.walk(ast.parse(p.read_text()))
        if isinstance(n, ast.FunctionDef) and n.name in ('utc_now', '_utc_now') and 'datetime' in ast.unparse(n)]
print(json.dumps({'rules': {'cortex-util-copy': {}}, 'hits': hits}))
"""
COPY = '''from datetime import UTC, datetime


def utc_now():
    """The time."""
    return datetime.now(UTC)
'''
KEEP = "\n\ndef year():\n    return utc_now().year\n"
BASE = {PATH: COPY + KEEP, "app/__init__.py": "", "app/other.py": "x = 1\n",
        "tests/test_util.py": "from app.util import year\n\n\ndef test_year():\n    assert year() > 2000\n"}
FIXED = "from app.shared import utc_now\n" + KEEP
# The canonical helper, as the toy repo can import it: the rule leaves another package's name alone.
SHARED = "import datetime as dt\n\n\ndef current():\n    return dt.datetime.now(dt.timezone.utc)\n\n\nutc_now = current\n"
EXEMPT = COPY.replace("def utc_now():", f"def utc_now():  # nosemgrep: {RULE} standalone script") + KEEP
PACK = {"kind": shp.KIND, "governance": {"shared_helper": {"rule": RULE, "file_path": PATH}}}


@pytest.fixture
def catalogue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cdir = tmp_path / "suite-rules"
    cdir.mkdir()
    (cdir / "catalogue.toml").write_text("version = 1\n")
    (cdir / "check.py").write_text(CHECK)
    monkeypatch.setenv("AI_AUDIT_SUITE_RULES_DIR", str(cdir))
    return cdir


def _write(root: Path, files: dict[str, str]) -> Path:
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    return root


def _judge(tmp_path: Path, patch: dict[str, str | None], base: dict[str, str] | None = None) -> dict:
    base = base or BASE
    patched = {k: v for k, v in {**base, **patch}.items() if v is not None}
    return shared_helpers.judge(PACK, _write(tmp_path / "base", base), _write(tmp_path / "patched", patched))


@pytest.mark.parametrize("patch", [
    {PATH: FIXED},
    {PATH: None},
    {PATH: COPY.replace("return datetime.now(UTC)", "return shared.utc_now()") + KEEP},
    {PATH: FIXED, "tests/test_same.py": COPY},  # the old code kept as a test's oracle: the scan reads no tests
], ids=["imported", "file_deleted", "delegates", "oracle_in_tests"])
def test_a_removed_copy_is_gone(patch, tmp_path: Path, catalogue: Path) -> None:
    verdict = _judge(tmp_path, patch)
    assert verdict["gone"] is True, verdict


@pytest.mark.parametrize("patch,why", [
    ({"app/other.py": "x = 2\n"}, "doesn't change app/util.py"),
    ({PATH: "import os\n\n" + BASE[PATH]}, "still finds a copy: app/util.py:6"),
    ({PATH: BASE[PATH].replace("utc_now", "_utc_now")}, "still finds a copy"),
    ({PATH: BASE[PATH].replace("utc_now", "stamp")}, "only renamed or moved: app/util.py:4"),
    ({PATH: BASE[PATH].replace("utc_now", "stamp").replace("The time.", "A stamp.")}, "only renamed or moved"),
    ({PATH: FIXED, "app/clock.py": COPY}, "adds or moves a cortex-util-copy copy: app/clock.py:4"),
    ({PATH: FIXED, "app/clock.py": COPY.replace("utc_now", "stamp")}, "only renamed or moved: app/clock.py:4"),
    ({PATH: None, "app/clock.py": BASE[PATH]}, "adds or moves"),
    ({PATH: EXEMPT}, "exempts a cortex-util-copy copy"),
    ({PATH: EXEMPT.replace(" standalone script", "")}, "still finds a copy"),
], ids=["untouched", "shifted", "renamed_in_rule", "renamed", "renamed_redocumented", "moved", "moved_and_renamed",
        "file_moved", "exempted", "silenced"])
def test_a_copy_that_stays_is_not_gone(patch, why: str, tmp_path: Path, catalogue: Path) -> None:
    verdict = _judge(tmp_path, patch)
    assert verdict["gone"] is False and why in verdict["reason"], verdict


def test_an_exempt_copy_beside_the_cited_one_may_stay(tmp_path: Path, catalogue: Path) -> None:
    kept = EXEMPT.replace("def utc_now", "def _utc_now").replace(KEEP, "")
    base = {**BASE, PATH: kept + "\n\ndef utc_now():\n    return datetime.now(UTC)\n"}
    assert _judge(tmp_path, {PATH: kept}, base)["gone"] is True


@pytest.mark.parametrize("check", [
    "raise SystemExit(2)\n",
    CHECK + "print('Timeout: the rule did not check app/util.py', file=sys.stderr)\n",
    "print('{}')\n",
    CHECK.replace("n.lineno}", "0}"),
], ids=["crash", "partly_checked", "no_answer", "unplaced_hit"])
def test_a_scan_that_failed_is_never_gone(check: str, tmp_path: Path, catalogue: Path) -> None:
    (catalogue / "check.py").write_text(check)
    verdict = _judge(tmp_path, {PATH: FIXED})
    assert verdict["gone"] is False and "couldn't check for the copy" in verdict["reason"]


def test_what_cannot_be_read_is_never_gone(tmp_path: Path, catalogue: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _judge(tmp_path / "a", {PATH: "def (:\n"})["gone"] is False
    assert _judge(tmp_path / "b", {PATH: FIXED}, {**BASE, PATH: FIXED + "\ny = 1\n"})["gone"] is False  # dev has no copy
    _judge(tmp_path / "c", {PATH: FIXED})
    (tmp_path / "c/patched" / PATH).unlink()
    (tmp_path / "c/patched" / PATH).symlink_to(tmp_path / "c/base" / PATH)
    assert "symlink" in shared_helpers.judge(PACK, tmp_path / "c/base", tmp_path / "c/patched")["reason"]
    assert shared_helpers.judge({"kind": shp.KIND}, tmp_path / "c/base", tmp_path / "c/patched")["gone"] is False
    monkeypatch.setenv("AI_AUDIT_SUITE_RULES_DIR", str(tmp_path / "none"))
    assert _judge(tmp_path / "d", {PATH: FIXED})["gone"] is False


def test_several_sources_are_scanned_at_once_and_answered_by_path(catalogue: Path) -> None:
    got = suite_rules.sources_hits({"a.py": COPY, "b/c.py": "x = 1\n"}, [RULE])
    assert got == {"a.py": [(RULE, 4)], "b/c.py": []}
    assert suite_rules.sources_hits({"a.py": COPY, "b/c.py": "def (:\n"}, [RULE]) is None


WAIVER = "no test can exercise this without the real GPU"


@pytest.mark.parametrize("verdict,tool,changed,waiver,status,kind", [
    ({"gone": True, "reason": "r"}, "pytest", [PATH], "", "resolved", "structure"),
    ({"gone": True, "reason": "r"}, "lint_only", [PATH], "", "unverified", "none"),
    ({"gone": True, "reason": "r"}, "lint_only", [PATH], WAIVER, "resolved", "waiver"),
    ({"gone": False, "reason": "r"}, "pytest", [PATH], WAIVER, "unverified", "none"),
    ({"gone": False, "reason": "r"}, "pytest", ["README.md"], "", "unverified", "none"),
    (None, "pytest", [PATH], WAIVER, "unverified", "none"),
])
def test_no_shortcut_or_waiver_resolves_a_copy_that_stays(verdict, tool, changed, waiver, status, kind) -> None:
    d = evidence.decide(PACK, tool=tool, changed=changed, repro=None, waiver=waiver, structure=verdict)
    assert (d.status, d.kind) == (status, kind), d.reason


# ── the endpoint ─────────────────────────────────────────────────────────────

def _git(cwd: Path, *a: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


def _report(dev_sha: str = "") -> dict:
    return {"rules": {RULE: {"repos": [{"repo": "mono", "pin": "v1", "reaches": True, "copies": [f"{PATH}:4"],
                                        "exempt": [], "scanned": True, "dev_sha": dev_sha}]}}}


@pytest.mark.parametrize("patch,status,why", [
    ({"app/other.py": "x = 2\n"}, "unverified", "doesn't change app/util.py"),
    ({PATH: BASE[PATH].replace("utc_now", "stamp")}, "unverified", "only renamed or moved"),
    ({PATH: FIXED, "app/shared.py": SHARED}, "resolved", "none was added, moved or renamed"),
], ids=["untouched", "renamed", "replaced"])
def test_endpoint_resolves_only_a_patch_that_replaces_the_copy(patch, status: str, why: str, tmp_path: Path,
                                                               catalogue: Path, monkeypatch) -> None:
    monkeypatch.setattr(validator, "ensure_test_venv", lambda root, cache_dir, extra=None: (toy_python(), ""))
    repo = _write(tmp_path / "mono", {**BASE, "pyproject.toml": "[project]\nname='m'\nversion='0'\n"})
    for cmd in (("init", "-q"), ("add", "."), ("commit", "-qm", "init")):
        _git(repo, *cmd)

    class _RepoCfg:
        name = "mono"
        path = str(repo)

    class _Cfg:
        output_dir = str(tmp_path / "reports")
        auth_mode = False
        auth_code_env = "AI_AUDIT_AUTH_CODE"
        repos = [_RepoCfg()]

    monkeypatch.setattr("auditor.audit_api.load_ecosystem_config", lambda: _Cfg())
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", _Cfg.output_dir)
    monkeypatch.setattr("auditor.repo_resolver.resolve_repo_path", lambda r: Path(r.path))
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    monkeypatch.delenv("AI_AUDIT_API_TOKEN", raising=False)
    monkeypatch.delenv("AI_AUDIT_EVIDENCE_BAR", raising=False)
    [pid] = shp.emit_packs(_report(), _Cfg.output_dir)["pack_ids"]  # what the emitter stores is what is judged
    _write(repo, patch)
    _git(repo, "add", "-AN", ".")
    diff = _git(repo, "diff")
    _git(repo, "reset", "-q", "--hard")
    _git(repo, "clean", "-qfd")
    r = TestClient(app).post("/audit/validate_patch", json={"repo": "mono", "patch": diff, "pack_id": pid})
    assert r.status_code == 200 and r.json()["passed"], r.text
    assert (r.json()["pack"]["status"], why in r.json()["pack"]["reason"]) == (status, True), r.json()["pack"]


# ── reopening ────────────────────────────────────────────────────────────────

LATER, EARLIER = "2099-01-01T00:00:00Z", "2020-01-01T00:00:00Z"  # than the resolution
URL = "https://github.com/o/mono/pull/7"


@pytest.fixture
def mirror(tmp_path: Path) -> tuple[Path, str, str]:
    """A repo whose dev moved on from the first commit to the second."""
    repo = _write(tmp_path / "mirror", BASE)
    _git(repo, "init", "-q")
    shas = []
    for name in ("one", "two"):
        _write(repo, {"app/other.py": f"x = {name!r}\n"})
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", name)
        shas.append(_git(repo, "rev-parse", "HEAD").strip())
    return repo, shas[0], shas[1]


def _closed(out: Path, status: str, note: str = "closed for a reason of its own") -> str:
    [pid] = shp.emit_packs(_report(), out)["pack_ids"]
    pack = agent_pack.AgentCodingPack.from_dict(agent_pack.load_pack(out, pid) or {})
    pack.apply_status(status, note)
    agent_pack.write_pack(pack, out, preserve_status=False)
    return pid


def _prs(out: Path, pid: str, *, loop: tuple[str, str] | None = None, merged: tuple[str, str] | None = None) -> None:
    """The records: the pack loop's PR as ``(state, checked_at)``, the cache's merged one as ``(sha, merged_at)``."""
    if loop:
        _write(out, {"pack_loop/prs.json": json.dumps(
            {URL: {"pack_id": pid, "repo": "mono", "state": loop[0], "checked_at": loop[1]}})})
    if merged:
        _write(out, {"trust_prs.json": json.dumps({"prs": [
            {"repo": "mono", "url": URL, "merge_sha": merged[0], "merged_at": merged[1], "pack_ids": [pid]}]})})


def _emit(out: Path, mirror: tuple[Path, str, str], dev_sha: str = "") -> dict:
    return shp.emit_packs(_report(dev_sha or mirror[2]), out, repo_paths={"mono": mirror[0]})


def _reopened(out: Path, mirror: tuple[Path, str, str], pid: str) -> dict:
    res = _emit(out, mirror)
    pack = agent_pack.load_pack(out, pid) or {}
    assert (res["reopened"], res["still_reported"], pack["status"]) == (1, {}, "open"), res
    assert "still reports cortex-util-copy copies in app/util.py" in pack["status_note"]
    assert [h["status"] for h in pack["status_history"]][-2:] == ["resolved", "open"]
    assert _emit(out, mirror)["reopened"] == 0
    return pack


def _stays(out: Path, mirror: tuple[Path, str, str], pid: str, why: str, caplog, dev_sha: str = "") -> None:
    caplog.clear()
    res = _emit(out, mirror, dev_sha)
    assert res["reopened"] == 0 and why in res["still_reported"][pid], res
    assert pid in caplog.text and why in caplog.text
    assert (agent_pack.load_pack(out, pid) or {})["status"] == "resolved"


def test_a_merged_fix_that_left_the_copy_on_dev_reopens_the_pack(tmp_path: Path, mirror) -> None:
    pid = _closed(tmp_path, "resolved")
    _prs(tmp_path, pid, loop=("merged", LATER), merged=(mirror[1], LATER))
    assert "its PR merged" in _reopened(tmp_path, mirror, pid)["status_note"]


@pytest.mark.parametrize("state", ["red", "conflict"])
def test_a_merge_counts_though_the_loop_stopped_reading_the_pr(state: str, tmp_path: Path, mirror, caplog) -> None:
    """The loop never reads a PR again once a person has it, so its record keeps the last state after the merge."""
    pid = _closed(tmp_path, "resolved")
    entry = {"pack_id": pid, "repo": "mono", "state": state, "checked_at": LATER, "needs_human": True}
    _write(tmp_path, {"pack_loop/prs.json": json.dumps({URL: entry})})
    _stays(tmp_path, mirror, pid, "still open", caplog)
    _prs(tmp_path, pid, merged=(mirror[1], LATER))
    assert "its PR merged" in _reopened(tmp_path, mirror, pid)["status_note"]


def test_a_fix_whose_pr_was_closed_unmerged_reopens_the_pack(tmp_path: Path, mirror) -> None:
    pid = _closed(tmp_path, "resolved")
    _prs(tmp_path, pid, loop=("closed", LATER))
    assert "closed unmerged" in _reopened(tmp_path, mirror, pid)["status_note"]


@pytest.mark.parametrize("elsewhere", [{"repo": "other", "base": "dev"}, {"repo": "mono", "base": "fix/the-copy"}],
                         ids=["another_repo", "onto_the_fix_branch"])
def test_a_merge_that_never_reaches_dev_does_not_hide_the_closed_pr(elsewhere, tmp_path: Path, mirror) -> None:
    """A PR in another repo that names the pack, or a review fix merged onto the PR's own branch."""
    pid = _closed(tmp_path, "resolved")
    _prs(tmp_path, pid, loop=("closed", LATER))
    _write(tmp_path, {"trust_prs.json": json.dumps({"prs": [
        {**elsewhere, "url": f"{URL}0", "merge_sha": "a" * 40, "merged_at": LATER, "pack_ids": [pid]}]})})
    assert "closed unmerged" in _reopened(tmp_path, mirror, pid)["status_note"]


@pytest.mark.parametrize("state", ["", "red", "green", "conflict", "review"])
def test_a_pack_whose_pr_is_open_stays_resolved_while_dev_moves(state: str, tmp_path: Path, mirror, caplog) -> None:
    pid = _closed(tmp_path, "resolved")
    _prs(tmp_path, pid, loop=(state, LATER))
    earlier = {"repo": "mono", "url": f"{URL}0", "merge_sha": mirror[1], "merged_at": EARLIER, "pack_ids": [pid]}
    _write(tmp_path, {"trust_prs.json": json.dumps({"prs": [earlier]})})
    _stays(tmp_path, mirror, pid, f"still open: {URL}", caplog)


def test_an_earlier_trys_merged_pr_is_not_open_though_the_loop_stopped_reading_it(tmp_path: Path, mirror) -> None:
    """Its record still says red after a person merged it: that must not hide the merge of this try's PR."""
    pid = _closed(tmp_path, "resolved")
    _prs(tmp_path, pid, loop=("red", EARLIER))
    _write(tmp_path, {"trust_prs.json": json.dumps({"prs": [
        {"repo": "mono", "url": url, "merge_sha": sha, "merged_at": at, "pack_ids": [pid]}
        for url, sha, at in ((URL, mirror[1], EARLIER), (f"{URL}0", mirror[2], LATER))]})})
    assert f"holds it: {URL}0" in _reopened(tmp_path, mirror, pid)["status_note"]


def test_a_pack_whose_pr_nothing_knows_stays_resolved_and_is_named(tmp_path: Path, mirror, caplog) -> None:
    pid = _closed(tmp_path, "resolved")
    _stays(tmp_path, mirror, pid, "no record says what became of its PR", caplog)
    # an earlier try's PRs, ended before this resolution, say nothing of this one's
    _prs(tmp_path, pid, loop=("closed", EARLIER), merged=(mirror[1], EARLIER))
    _stays(tmp_path, mirror, pid, "no record says what became of its PR", caplog)


def test_a_scan_that_did_not_read_the_merge_reopens_nothing(tmp_path: Path, mirror, caplog) -> None:
    pid = _closed(tmp_path, "resolved")
    _prs(tmp_path, pid, loop=("merged", LATER))
    _stays(tmp_path, mirror, pid, "isn't in the merged-PR cache yet", caplog)
    _prs(tmp_path, pid, merged=(mirror[2], LATER))
    _stays(tmp_path, mirror, pid, "isn't known to hold it", caplog, dev_sha=mirror[1])


@pytest.mark.parametrize("status,note", [
    ("wontfix", "standalone script, kept on purpose"),
    ("resolved", agent_pack.OVERRIDE_PREFIX + "checked by hand"),
])
def test_a_wontfix_or_a_persons_override_stays_closed(status: str, note: str, tmp_path: Path, mirror) -> None:
    pid = _closed(tmp_path, status, note)
    _prs(tmp_path, pid, loop=("closed", LATER))
    assert _emit(tmp_path, mirror)["reopened"] == 0
    assert (agent_pack.load_pack(tmp_path, pid) or {})["status"] == status
