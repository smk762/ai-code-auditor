"""scripts/check_pinned_refs.py: actions pinned to a commit sha, images to a digest (#240)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_pinned_refs", ROOT / "scripts" / "check_pinned_refs.py")
cpr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cpr)

SHA = "11d5960a326750d5838078e36cf38b85af677262"
DIGEST = "sha256:" + "a" * 64


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_a_tag_pinned_action_is_flagged(tmp_path: Path) -> None:
    _write(tmp_path, ".github/workflows/ci.yml",
           f"jobs:\n  a:\n    steps:\n      - uses: actions/checkout@v4\n      - uses: actions/setup-python@{SHA[:7]}\n")
    _write(tmp_path, "sub/action.yml", "runs:\n  steps:\n    - uses: owner/repo/path@main\n")
    problems = cpr.check(tmp_path)
    assert len(problems) == 3
    assert problems[0].startswith(".github/workflows/ci.yml:4:") and "actions/checkout@v4" in problems[0]
    assert problems[2].startswith("sub/action.yml:3:")


def test_pin_exempt_never_excuses_an_action(tmp_path: Path) -> None:
    _write(tmp_path, ".github/workflows/ci.yml", "steps:\n  # pin-exempt: trust me\n  - uses: actions/checkout@v4\n")
    assert len(cpr.check(tmp_path)) == 1


def test_sha_pinned_local_and_docker_digest_actions_pass(tmp_path: Path) -> None:
    _write(tmp_path, ".github/workflows/ci.yaml",
           f"steps:\n  - uses: actions/checkout@{SHA} # v4.4.0\n  - uses: 'owner/repo/sub/dir@{SHA}'\n"
           f"  - uses: ./.github/actions/local\n  - uses: docker://alpine:3@{DIGEST}\n")
    assert cpr.check(tmp_path) == []
    _write(tmp_path, ".github/workflows/ci.yaml", "steps:\n  - uses: docker://alpine:3\n")
    assert len(cpr.check(tmp_path)) == 1


def test_an_unpinned_from_and_copy_from_are_flagged(tmp_path: Path) -> None:
    _write(tmp_path, "Dockerfile", "FROM python:3.11-slim\nCOPY --from=node:22 /a /b\n")
    problems = cpr.check(tmp_path)
    assert [p.split(":")[1] for p in problems] == ["1", "2"]


def test_a_var_from_without_a_digest_is_flagged(tmp_path: Path) -> None:
    _write(tmp_path, "Dockerfile", "ARG V=3.11\nFROM python:${V}-slim\nFROM --platform=$P python:$V\n")
    assert [p.split(":")[1] for p in cpr.check(tmp_path)] == ["2", "3"]
    _write(tmp_path, "Dockerfile", f"ARG V=3.11\nFROM python:${{V}}-slim@{DIGEST}\n")
    assert cpr.check(tmp_path) == []


def test_digest_images_and_build_stages_pass(tmp_path: Path) -> None:
    _write(tmp_path, "docker/app.Dockerfile",
           f"ARG BASE=builder\nFROM node:22@{DIGEST} AS builder\nFROM scratch AS empty\n"
           f"FROM ${{BASE}}\nCOPY --from=builder /a /b\nCOPY --from=0 /a /b\n"
           f"COPY --from=node:22@{DIGEST} /a /b\nFROM \\\n  python:3@{DIGEST}\n")
    assert cpr.check(tmp_path) == []


def test_a_stage_cannot_name_itself_as_its_base(tmp_path: Path) -> None:
    _write(tmp_path, "Dockerfile", "FROM python AS python\n")
    assert len(cpr.check(tmp_path)) == 1


def test_an_unpinned_compose_image_is_flagged(tmp_path: Path) -> None:
    _write(tmp_path, "docker-compose.yml",
           f"services:\n  db:\n    image: postgres:16\n  ok:\n    image: \"redis:7@{DIGEST}\"\n  app:\n    build: .\n")
    _write(tmp_path, ".github/workflows/ci.yml", "jobs:\n  a:\n    services:\n      pg:\n        image: postgres:16\n")
    assert sorted(cpr.check(tmp_path)) == [
        ".github/workflows/ci.yml:5: image 'postgres:16' is not pinned to @sha256:<digest>",
        "docker-compose.yml:3: image 'postgres:16' is not pinned to @sha256:<digest>"]


def test_flow_style_uses_and_image_are_checked(tmp_path: Path) -> None:
    # pack-ai-code-auditor-caf023cf6f: a key inside a flow mapping evaded the line-start regexes
    _write(tmp_path, ".github/workflows/ci.yml",
           f"jobs:\n  a:\n    steps: [{{uses: actions/checkout@v4}}, {{ uses: 'actions/cache@{SHA}' }}]\n"
           f"    container: {{image: python:3.12, options: --cpus 1}}\n")
    _write(tmp_path, "compose.yaml", f"services: {{db: {{image: postgres:16}}, ok: {{image: 'redis@{DIGEST}'}}}}\n")
    assert sorted(cpr.check(tmp_path)) == [
        ".github/workflows/ci.yml:3: action 'actions/checkout@v4' is not pinned to a 40-hex commit sha",
        ".github/workflows/ci.yml:4: image 'python:3.12' is not pinned to @sha256:<digest>",
        "compose.yaml:1: image 'postgres:16' is not pinned to @sha256:<digest>"]


def test_pin_exempt_allows_a_locally_built_image(tmp_path: Path) -> None:
    _write(tmp_path, "compose.dev.yaml",
           "services:\n  app:\n    # pin-exempt: built by the app service above\n\n    image: local/app:dev\n")
    _write(tmp_path, "Dockerfile", "# pin-exempt: our own base image, built locally\nFROM local/base\n")
    assert cpr.check(tmp_path) == []
    _write(tmp_path, "Dockerfile", "# pin-exempt:\nFROM local/base\n")  # a reason is required
    assert len(cpr.check(tmp_path)) == 1


def test_vendored_and_hidden_dirs_are_skipped(tmp_path: Path) -> None:
    for d in ("node_modules/x", ".venv/x", ".base/x"):
        _write(tmp_path, f"{d}/Dockerfile", "FROM python\n")
    assert cpr.check(tmp_path) == []


def test_main_exits_1_and_lists_problems(tmp_path: Path, capsys) -> None:
    _write(tmp_path, "Dockerfile", "FROM python\n")
    assert cpr.main(["x", str(tmp_path)]) == 1
    assert "Dockerfile:1:" in capsys.readouterr().out
    (tmp_path / "Dockerfile").unlink()
    assert cpr.main(["x", str(tmp_path)]) == 0


def test_a_comment_inside_a_continuation_does_not_end_the_instruction(tmp_path: Path) -> None:
    # pack-ai-code-auditor-33bcda7e11: Docker skips comment and blank lines inside a `\` continuation; the
    # check closed the instruction there, so the `--from=` after the comment escaped it
    _write(tmp_path, "Dockerfile", "COPY \\\n  # from upstream\n\n  --from=node:22 /a /b\n")
    assert cpr.check(tmp_path) == ["Dockerfile:1: image 'node:22' is not pinned to @sha256:<digest>"]


def test_a_comment_ending_in_backslash_does_not_swallow_the_next_instruction(tmp_path: Path) -> None:
    # pack-ai-code-auditor-613697d067: a comment is not a continuation, even when it ends in `\`. Joining the
    # next instruction onto a line that starts with `#` hid an unpinned FROM from the check.
    _write(tmp_path, "Dockerfile", "# pin later \\\nFROM python:3.11-slim\n")
    assert cpr.check(tmp_path) == ["Dockerfile:2: image 'python:3.11-slim' is not pinned to @sha256:<digest>"]


def test_a_tracked_file_deleted_from_the_tree_is_not_read(tmp_path: Path) -> None:
    # pack-ai-code-auditor-ee9fbcfdcc, -8e72c9eec5: the index lists an unstaged deletion, and reading it raised
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _write(tmp_path, "Dockerfile", "FROM python\n")
    _write(tmp_path, "app/Dockerfile", f"FROM python@{DIGEST}\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    (tmp_path / "app" / "Dockerfile").unlink()
    assert cpr.check(tmp_path) == ["Dockerfile:1: image 'python' is not pinned to @sha256:<digest>"]


def test_this_repo_is_pinned() -> None:
    assert cpr.check(ROOT) == []


def _run_check_step(tree: Path, event: str) -> int:
    """The workflow's own check step, run in *tree* as a job for *event* runs it."""
    import subprocess

    import yaml

    job = yaml.safe_load((ROOT / ".github/workflows/pinned-refs.yml").read_text(encoding="utf-8"))["jobs"]["check"]
    [step] = [s["run"] for s in job["steps"] if s.get("name") == "Check pinned refs"]
    script = step.replace("${{ github.event_name }}", event)
    return subprocess.run(["bash", "-eo", "pipefail", "-c", script], cwd=tree, capture_output=True, check=False,
                          timeout=60).returncode


def test_a_pr_is_never_judged_by_its_own_checker(tmp_path: Path) -> None:
    # pack-ai-code-auditor-2bc16206e2: with none on the base branch, the PR's own (permissive) copy ran and passed it
    _write(tmp_path, "scripts/check_pinned_refs.py", "raise SystemExit(0)\n")
    assert _run_check_step(tmp_path, "pull_request") == 1
    assert _run_check_step(tmp_path, "push") == 0  # a branch's own push runs the branch's checker
    _write(tmp_path, ".base/scripts/check_pinned_refs.py", "raise SystemExit(3)\n")
    assert _run_check_step(tmp_path, "pull_request") == 3  # the base's copy decides
