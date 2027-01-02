"""gitleaks reads a vendoring manifest's ``"dh-tokens.css": "<sha256>"`` as an API key. Only a proved checksum is dropped."""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path

import pytest

import conductor.scanners as sc
from auditor import vendored

CSS = b":root { --ink: #111; }\n"
OTHER = hashlib.sha256(b"not any file here").hexdigest()


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
                          check=True, capture_output=True, text=True, timeout=30).stdout.strip()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _commit(root: Path, files: dict[str, bytes | str]) -> str:
    for rel, body in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(body if isinstance(body, bytes) else body.encode())
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "x")
    return _git(root, "rev-parse", "HEAD")


def _manifest(value: str, *, dest: str | None = "web/vendor/dh", name: str = "dh-tokens.css") -> str:
    head = {"dest": dest} if dest is not None else {"name": "dh-shared"}
    return json.dumps({**head, "files": {name: value}}, indent=2) + "\n"  # the entry is line 4


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    return root


def _hit(file: str, commit: str, line: int = 4, **region: int) -> dict:
    """A result as gitleaks 8.30.1 writes it; column 88 is where its match on the entry ends, past the checksum."""
    return {"ruleId": "generic-api-key", "message": {"text": f"generic-api-key in {file} at {commit}"},
            "locations": [{"physicalLocation": {"artifactLocation": {"uri": file},
                                                "region": {"startLine": line, "endLine": line, "endColumn": 88, **region}}}],
            "partialFingerprints": {"commitSha": commit}}


def _kept(repo: Path, tmp_path: Path, hits: list[dict], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What a scan whose gitleaks reported *hits* passes on, through the real ``run_scanners``."""
    def script(args, *, env, stdout, timeout):
        out = Path(env["SECURITY_OUT"])
        for t in sc.SCANNER_TOOLS:
            results = hits if t == "gitleaks" else []
            (out / f"{t}.sarif").write_text(json.dumps({"version": "2.1.0", "runs": [{"results": results}]}))
        (out / "exit-codes.txt").write_text("semgrep=0\ngitleaks=1\nosv=0\n")
        return 0

    monkeypatch.setattr(sc, "_run_in_group", script)
    res = sc.run_scanners(repo, tmp_path / "out")
    assert res.error == ""
    assert res.counts["gitleaks"] == len(res.findings)
    return [f.file_path for f in res.findings]


def test_a_proved_checksum_is_left_out_and_a_real_hit_is_kept(repo: Path, tmp_path: Path, monkeypatch) -> None:
    commit = _commit(repo, {"web/vendor/dh/dh-tokens.css": CSS, ".dh-shared.json": _manifest(_sha(CSS)),
                            "web/vendor/dh/manifest.json": _manifest(_sha(CSS), dest=None),
                            "src/app.py": f'\n\n\nAPI_KEY = "{OTHER}"\n'})
    hits = [_hit(f, commit) for f in (".dh-shared.json", "web/vendor/dh/manifest.json", "src/app.py")]
    assert _kept(repo, tmp_path, hits, monkeypatch) == ["src/app.py"]


@pytest.mark.parametrize("case", ["another value", "no such file", "other manifest", "second value on the line",
                                  "several lines", "the name alone", "no column", "line past the end", "no commit",
                                  "unknown commit", "option as commit", "not json", "nested too deep", "no dest", "dest outside the repo"])
def test_a_hit_without_the_whole_proof_stands(case: str, repo: Path, tmp_path: Path, monkeypatch) -> None:
    good, file = _manifest(_sha(CSS)), ".dh-shared.json"
    body = {"another value": _manifest(OTHER), "no such file": _manifest(_sha(CSS), name="gone.css"),
            "second value on the line": good.replace(f'"{_sha(CSS)}"', f'"{_sha(CSS)}", "token": "{OTHER}"'),
            "not json": good + "}", "nested too deep": good.rstrip()[:-1] + ', "x": ' + "[" * 200_000,
            "no dest": _manifest(_sha(CSS), dest=None),
            "dest outside the repo": _manifest(_sha(CSS), dest="../repo/web/vendor/dh")}.get(case, good)
    if case == "other manifest":
        file = "web/vendor/dh/keys.json"
    commit = _commit(repo, {"web/vendor/dh/dh-tokens.css": CSS, file: body})
    hit = _hit(file, commit)
    if case == "several lines":
        hit = _hit(file, commit, endLine=5)
    elif case in ("the name alone", "no column"):
        hit = _hit(file, commit, endColumn=21 if case == "the name alone" else 0)
    elif case == "line past the end":
        hit = _hit(file, commit, line=99)
    elif case == "no commit":
        del hit["partialFingerprints"]
    elif case in ("unknown commit", "option as commit"):
        hit["partialFingerprints"]["commitSha"] = "0" * 40 if case == "unknown commit" else "--batch"
    assert _kept(repo, tmp_path, [hit], monkeypatch) == [file]


def test_the_proof_is_read_at_the_hits_own_commit(repo: Path, tmp_path: Path, monkeypatch) -> None:
    """History is scanned: an old pin is proved by the old file, and today's file proves nothing about an old commit."""
    old = _commit(repo, {"web/vendor/dh/dh-tokens.css": CSS, ".dh-shared.json": _manifest(_sha(CSS))})
    bad = _commit(repo, {".dh-shared.json": _manifest(OTHER)})
    _commit(repo, {"web/vendor/dh/dh-tokens.css": CSS + b"/* new */", ".dh-shared.json": _manifest(_sha(CSS + b"/* new */"))})
    assert _kept(repo, tmp_path, [_hit(".dh-shared.json", old)], monkeypatch) == []
    assert _kept(repo, tmp_path, [_hit(".dh-shared.json", bad)], monkeypatch) == [".dh-shared.json"]


def test_a_line_padded_with_spaces_is_refused_without_backtracking() -> None:
    line = f'"dh-tokens.css": "{_sha(CSS)}"' + " " * 200_000 + "x"  # over a minute when the two space runs overlap
    files = {"manifest.json": line.encode(), "dh-tokens.css": CSS}
    start = time.monotonic()
    assert not vendored.is_file_checksum("manifest.json", 1, 84, files.get)
    assert time.monotonic() - start < 5
