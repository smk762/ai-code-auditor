"""Regression tests for auditor/validate_node.py audit packs (batch 5)."""
from __future__ import annotations

import json

import pytest

from auditor import validate_node

_OK = {"version": "1.0.0", "resolved": "https://registry.npmjs.org/x/-/x-1.0.0.tgz"}


def _refusal(key: str) -> str:
    lock = {"name": "web", "lockfileVersion": 3, "packages": {"": {"name": "web"}, key: _OK}}
    return validate_node.install_refusal(json.dumps({"name": "web"}).encode(), json.dumps(lock).encode())


@pytest.mark.parametrize("key", [
    "node_modules/../../outside", "../sibling/node_modules/x", "/abs/node_modules/x",
    "node_modules/x/node_modules/../../../y", "node_modules/@s/..", "node_modules/..\\..\\x",
    "node_modules/.", "node_modules", "node_modules/", "node_modules/@scope", "web/node_modules/x",
], ids=[f"key{i}" for i in range(11)])
def test_a_lockfile_key_outside_node_modules_is_refused(monkeypatch, key) -> None:  # c39d4bca85
    monkeypatch.delenv("AI_AUDIT_NPM_REGISTRIES", raising=False)
    monkeypatch.delenv("npm_config_registry", raising=False)
    assert "local path" in _refusal(key)


@pytest.mark.parametrize("key", ["node_modules/x", "node_modules/@s/y", "node_modules/x/node_modules/@s/y",
                                 "node_modules/a/node_modules/b"], ids=["plain", "scoped", "nested_scoped", "nested"])
def test_ordinary_lockfile_keys_pass(monkeypatch, key) -> None:
    monkeypatch.delenv("AI_AUDIT_NPM_REGISTRIES", raising=False)
    monkeypatch.delenv("npm_config_registry", raising=False)
    assert _refusal(key) == ""


_ALIAS_ESCAPES = ["npm:x@github:user/repo", "npm:x@https://evil.example/x.tgz", "npm:x@file:../../secret",
                  "npm:x@git+ssh://git@evil.example/r.git", "npm:@s/x@link:../y", "npm:x@npm:y@file:/z",
                  "npm:@s/x/y@1.0.0", "npm:@/x@1.0.0", "npm:@s@1.0.0"]
_ALIAS_IDS = [f"alias{i}" for i in range(len(_ALIAS_ESCAPES))]


@pytest.mark.parametrize("spec", _ALIAS_ESCAPES, ids=_ALIAS_IDS)
def test_an_npm_alias_to_a_non_registry_target_is_refused_in_package_json(monkeypatch, spec) -> None:  # 3534d43ee8
    monkeypatch.delenv("AI_AUDIT_NPM_REGISTRIES", raising=False)
    monkeypatch.delenv("npm_config_registry", raising=False)
    lock = {"name": "web", "lockfileVersion": 3, "packages": {"": {"name": "web"}}}
    refusal = validate_node.install_refusal(json.dumps({"dependencies": {"y": spec}}).encode(),
                                            json.dumps(lock).encode())
    assert "not a registry version" in refusal


@pytest.mark.parametrize("version", _ALIAS_ESCAPES, ids=_ALIAS_IDS)
def test_an_npm_alias_to_a_non_registry_target_is_refused_in_the_lockfile(monkeypatch, version) -> None:  # ea2dbb1f82
    monkeypatch.delenv("AI_AUDIT_NPM_REGISTRIES", raising=False)
    monkeypatch.delenv("npm_config_registry", raising=False)
    lock = {"lockfileVersion": 1, "dependencies": {"y": {"version": version}}}
    refusal = validate_node.install_refusal(json.dumps({"name": "web"}).encode(), json.dumps(lock).encode())
    assert "not a registry version" in refusal


@pytest.mark.parametrize("spec", ["npm:z@^2", "npm:z", "npm:@s/z@2.0.0", "npm:@s/z", "npm:z@>=1 <3 || 4.x",
                                  "npm:z@latest"])
def test_an_npm_alias_to_a_registry_package_still_passes(monkeypatch, spec) -> None:
    monkeypatch.delenv("AI_AUDIT_NPM_REGISTRIES", raising=False)
    monkeypatch.delenv("npm_config_registry", raising=False)
    lock = {"lockfileVersion": 1, "dependencies": {"y": {"version": spec}}}
    assert validate_node.install_refusal(json.dumps({"dependencies": {"y": spec}}).encode(),
                                         json.dumps(lock).encode()) == ""


def test_no_npm_ci_when_the_checks_could_not_run_isolated(tmp_path, monkeypatch) -> None:  # dc2fa9046d
    root = tmp_path / "web"
    root.mkdir()
    (root / "package.json").write_text(json.dumps({"name": "web", "scripts": {"test": "vitest run"}}))
    (root / "package-lock.json").write_text(json.dumps({"name": "web", "lockfileVersion": 3, "packages": {}}))
    (root / "a.ts").write_text("export const a = 1;\n")
    monkeypatch.setattr(validate_node.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(validate_node.netns, "plan_for",
                        lambda r: validate_node.netns.Plan(isolate=True, skip="isolation unavailable here"))
    installs: list = []
    monkeypatch.setattr(validate_node, "ensure_node_modules",
                        lambda r, c: installs.append(r) or (None, "should not have been called"))
    out = validate_node.validate_node_projects(tmp_path, ["web/a.ts"], cache_dir=tmp_path / "cache")
    assert installs == []
    assert any("isolation unavailable here" in u for u in out.unvalidated), out.unvalidated
