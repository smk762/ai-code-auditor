"""#759 task 2: a committed credential in the files the scan sends becomes a ``secret_exposure`` finding of its own,
citing its kind, file and line, and never quoting the value (not in the finding, its pack or a log line)."""
from __future__ import annotations

import base64
import dataclasses
import json
import logging
from pathlib import Path

import pytest
import yaml

from auditor import agent_pack, finding_class, secret_screen, static_tools
from tests.test_secret_screen import DECOYS, ORDINARY, SECRETS_FILE

ROOT = Path(__file__).resolve().parents[1]


def _leaks(value: object) -> list[str]:
    blob = json.dumps(value, default=repr)
    return [d for d in DECOYS if d in blob or json.dumps(d)[1:-1] in blob]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "demo"
    (root / "app").mkdir(parents=True)
    (root / "app" / "settings.py").write_text(SECRETS_FILE, encoding="utf-8")
    (root / "app" / "plain.py").write_text(ORDINARY, encoding="utf-8")
    for skipped in ("tests/test_settings.py", "web/src/api.test.ts", "web/__tests__/api.js", "pkg/keys_test.go",
                    "node_modules/pkg/index.js", "app/settings.yaml"):
        (root / skipped).parent.mkdir(parents=True, exist_ok=True)
        (root / skipped).write_text(SECRETS_FILE, encoding="utf-8")
    return root


def test_each_credential_is_one_secret_exposure_finding_that_never_quotes_it(
        repo: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    found = secret_screen.scan("demo", str(repo))
    hits = {(h.kind, h.line) for h in secret_screen.find(SECRETS_FILE)}
    # one per (kind, line) the screen replaces in settings.py; the test file, node_modules and a non-source file are
    # not sent by the scan, and ordinary code yields nothing
    assert sorted((f.id.split(":")[1], f.line) for f in found) == sorted(hits)
    assert {Path(f.file_path).name for f in found} == {"settings.py"}
    assert all(f.id == f"secrets:{f.id.split(':')[1]}:app/settings.py:{f.line}" for f in found)
    assert _leaks([dataclasses.asdict(f) for f in found]) == []
    assert _leaks(caplog.text) == []
    for f in found:
        rule = finding_class.static_rule_id(f.id, f.source)
        assert finding_class.classify(f.title, source=f.source, rule_id=rule).cls == "secret_exposure"


def test_explicit_paths_are_scanned_the_same_way_and_never_outside_the_tree(repo: Path, tmp_path: Path) -> None:
    whole = secret_screen.scan("demo", str(repo))
    (tmp_path / "outside.py").write_text(SECRETS_FILE, encoding="utf-8")
    named = secret_screen.scan("demo", str(repo), ["app/settings.py", "tests/test_settings.py", "../outside.py"])
    assert [f.id for f in named] == [f.id for f in whole]
    # under a symlinked root (the argus-core alias) a named path keeps the id and file_path a walk gives it
    alias = tmp_path / "alias"
    alias.symlink_to(repo)
    walked = secret_screen.scan("demo", str(alias))
    named = secret_screen.scan("demo", str(alias), ["app/settings.py"])
    assert [(f.id, f.file_path) for f in named] == [(f.id, f.file_path) for f in walked]
    assert [f.id for f in walked] == [f.id for f in whole]


def test_the_static_pass_reports_them_and_a_missing_detector_is_a_failed_run(
        repo: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    monkeypatch.setattr(static_tools, "_run_bandit", lambda *a, **kw: [])
    monkeypatch.setattr(static_tools, "_run_semgrep", lambda *a, **kw: [])
    files = [str(repo / "app" / "settings.py")]
    found = static_tools.run_static_checks_on_files("demo", files, root=str(repo))
    assert {f.source for f in found if f.source == "secrets"} == {"secrets"}

    request.getfixturevalue("no_detector")  # the real scan, with detect-secrets gone
    with static_tools.recording_failures() as failures:
        found = static_tools.run_static_checks_on_files("demo", files, root=str(repo))
    assert not [f for f in found if f.source == "secrets"]
    assert any(x.startswith("secrets: detector unavailable") for x in failures)


def test_a_pack_on_one_quotes_the_code_around_it_with_the_value_screened(repo: Path) -> None:
    finding = next(f for f in secret_screen.scan("demo", str(repo)) if f.id.startswith("secrets:stripe-key:"))
    pack = agent_pack.build_pack_from_finding(finding, repo_path=str(repo), run_id="r1")
    assert "<secret:stripe-key>" in pack.location["code_snippet"]
    assert _leaks(dataclasses.asdict(pack)) == []


def test_a_key_above_the_snippet_window_is_never_quoted_in_part(tmp_path: Path) -> None:
    body = base64.b64encode(bytes(range(256)) * 4).decode()
    rows = [body[i:i + 64] for i in range(0, len(body), 64)]
    pem = ["-----BEGIN RSA PRIVATE KEY-----", *rows, "-----END RSA PRIVATE KEY-----"]
    root = tmp_path / "demo"
    (root / "app").mkdir(parents=True)
    (root / "app" / "keys.py").write_text("K = '''\n" + "\n".join(pem + pem) + "\n'''\n", encoding="utf-8")
    second = secret_screen.scan("demo", str(root))[-1]
    pack = agent_pack.build_pack_from_finding(second, repo_path=str(root), run_id="r1")
    snippet = pack.location["code_snippet"]
    assert "<secret:private-key>" in snippet
    assert not [r for r in rows if r in snippet]  # the first key's body, cut from its header by the window
    assert not any(body[i:i + 20] in snippet for i in range(len(body) - 19))  # no fragment of it either


def test_every_kind_is_mapped_to_secret_exposure() -> None:
    rules = yaml.safe_load((ROOT / "config" / "finding_classes.yaml").read_text())["static_rules"]["secrets"]
    assert rules == {k: "secret_exposure" for k in secret_screen.kinds()}
