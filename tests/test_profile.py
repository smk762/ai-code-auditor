"""Audit profiles (auditor/profile.py): a repo set audited apart from the default one, sharing nothing with it."""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from auditor import profile
from auditor.fsutil import host_path
from auditor.profile import ProfileError, ProfileRefused
from tests.repo_files import repo_files

ROOT = Path(__file__).resolve().parents[1]


def make_profile(root: Path, name: str = "acme", repos: tuple[str, ...] = ("acme-app",), *,
                 profile_yaml: dict | None = None, eco_path: str | None = None, files: dict | None = None) -> Path:
    d = root / "profiles" / name
    d.mkdir(parents=True)
    (d / "profile.yaml").write_text(yaml.safe_dump({"budget_usd": 5, **(profile_yaml or {})}), encoding="utf-8")
    (d / "ecosystem.yaml").write_text(yaml.safe_dump({"repos": [
        {"name": r, "path": eco_path or f"~/mirrors/{r}", "branch": "dev", "enabled": True} for r in repos]}))
    (d / "repo_mirrors.yaml").write_text(yaml.safe_dump({"mirror_root": "~/mirrors", "default_branch": "dev", "mirrors": [
        {"name": r, "url": f"https://github.com/example-org/{r}.git", "path": f"~/mirrors/{r}"} for r in repos]}))
    for rel, text in (files or {}).items():
        (d / rel).write_text(text, encoding="utf-8")
    return d


def activate(monkeypatch: pytest.MonkeyPatch, d: Path) -> profile.Profile:
    monkeypatch.setenv(profile.PROFILE_ENV, str(d))
    p = profile.apply_from_env()
    assert p is not None
    return p


# ── the default profile is untouched ─────────────────────────────────────────

def test_without_a_profile_nothing_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import autonomy
    from auditor.config import load_ecosystem_config
    from auditor.ecosystem_briefing import build_ecosystem_overview
    from auditor.locks import lock_key
    from auditor.spend_ledger import SpendLedger

    monkeypatch.delenv(profile.PROFILE_ENV, raising=False)
    before = dict(os.environ)
    assert profile.apply_from_env() is None
    assert dict(os.environ) == before
    for f in ("ecosystem.yaml", "repo_mirrors.yaml", "architecture_rules.yaml", "autonomy.yaml", "generator.yaml"):
        assert profile.config_path(f) == Path("config") / f
    monkeypatch.chdir(ROOT)
    suite = [r["name"] for r in yaml.safe_load((ROOT / "config/ecosystem.yaml").read_text())["repos"]
             if r.get("enabled", True)]
    assert [r.name for r in load_ecosystem_config().repos] == suite
    assert profile.ecosystem_doc() == ROOT / "ecosystem" / "ecosystem.md"
    assert autonomy.load_config().default == "pr"
    assert "Argus suite" in build_ecosystem_overview()
    assert lock_key("repo-audit") == "ai_audit_lock:repo-audit"
    assert SpendLedger.scope() == "" and profile.name() == ""


def test_no_profile_check_ignores_an_ambient_profile_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A shell or runner that already exports AI_AUDIT_PROFILE_DIR must not change the no-profile check.
    monkeypatch.setenv(profile.PROFILE_ENV, str(make_profile(tmp_path)))
    test_without_a_profile_nothing_changes(monkeypatch)


# ── every reader goes through the profile ────────────────────────────────────

# Files that name a repo-set file by path on purpose, and why.
_READS_THE_SUITE_ON_PURPOSE = {
    "auditor/profile.py": "the resolver itself",
    "auditor/autonomy.py": "CONFIG_PATH is the default's path, passed to config_path; and the suite's irreversible floor",
    "auditor/git_ops.py": "scan_source_paths protects the suite's mirrors and the profile's",
    "scripts/build_example_reports.py": "writes a throwaway workspace's own config",
    "auditor/protected_paths.py": "globs on the paths a PR or a pack touches, in any repo; it reads nothing",
}


def _constants_outside_config_path(tree: ast.AST) -> list[ast.Constant]:
    inside: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) in {
                "config_path", "_config_path"}:
            inside |= {id(n) for n in ast.walk(node)}
    docs = {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
            and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    return [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and id(n) not in inside and id(n) not in docs]


def test_every_repo_set_file_resolves_through_the_profile() -> None:
    """A path to a repo-set file anywhere but an argument of ``config_path`` would read the suite's file in a
    profile run (its repos, rules or autonomy)."""
    names = {f for f in profile.REPO_SET_FILES if f.endswith(".yaml")}
    bad = []
    for path in repo_files("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith((".venv/", "tests/", "build/")) or rel in _READS_THE_SUITE_ON_PURPOSE:
            continue
        for node in _constants_outside_config_path(ast.parse(path.read_text(encoding="utf-8"))):
            if Path(node.value).name in names and len(node.value) < 80:
                bad.append(f"{rel}:{node.lineno}: {node.value!r}")
    assert not bad, "read these through auditor.profile.config_path:\n" + "\n".join(bad)


def test_activation_moves_every_state_path_and_blanks_every_outbound_target(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor.config import load_ecosystem_config

    suite = {
        "DATABASE_URL": "postgresql://audit:pw@db.example.invalid:5432/ai_audit",
        "AI_AUDIT_OUTPUT_DIR": "/srv/suite/reports",
        "AI_AUDIT_LLM_CACHE_PATH": "/srv/suite/cache.db", "AI_AUDIT_EVAL_DIR": "/srv/suite/eval",
        "AI_AUDIT_AUTONOMY_CONFIG": "config/autonomy.yaml",
        "AI_AUDIT_PUBLIC_BASE_URL": "http://suite.example.invalid:8765",
        "AI_AUDIT_MITHRANDIR_WEBHOOK_URL": "http://suite.example.invalid/hook",
        "AI_AUDIT_STATUS_WEBHOOKS": json.dumps([{"name": "x", "url": "http://suite.example.invalid/x"}]),
        "AI_AUDIT_RAG_INGEST_URL": "http://suite.example.invalid:9050/ingest", "RAG_INGEST_URL": "http://s/ingest",
        "AI_AUDIT_RAG_COLLECTION": "audit_docs", "AI_AUDIT_PACK_RAG_INGEST": "1", "AI_AUDIT_WIKI_RAG_INGEST": "1",
        "AI_AUDIT_LINCHPIN_LABELS": "1", "AI_AUDIT_SUITE_RULES_DIR": "/srv/suite/rules",
        "AI_AUDIT_VALIDATE_VENV_DIR": "/srv/suite/venvs", "AI_AUDIT_RESUME_RUN_ID": "suite-run",
        "RAG_CHAT_URL": "http://suite.example.invalid:9150",
    }
    for k, v in suite.items():
        monkeypatch.setenv(k, v)
    p = activate(monkeypatch, make_profile(tmp_path))
    for var in profile._STATE_FILES:
        assert Path(os.environ[var]).is_relative_to(p.state_dir), var
    assert os.environ["DATABASE_URL"] == f"sqlite:///{p.state_dir / 'audit.db'}"
    assert os.environ["AI_AUDIT_AUTONOMY_CONFIG"] == str(p.dir / "autonomy.yaml")
    for var in ("AI_AUDIT_PUBLIC_BASE_URL", "AI_AUDIT_MITHRANDIR_WEBHOOK_URL", "AI_AUDIT_STATUS_WEBHOOKS",
                "AI_AUDIT_RAG_INGEST_URL", "RAG_INGEST_URL", "AI_AUDIT_RAG_COLLECTION"):
        assert os.environ[var] == "", var
    for var in ("AI_AUDIT_PACK_RAG_INGEST", "AI_AUDIT_WIKI_RAG_INGEST", "AI_AUDIT_LINCHPIN_LABELS"):
        assert os.environ[var] == "0", var
    for var in profile._CLEARED:
        assert var not in os.environ, var
    leaked = {k: v for k, v in os.environ.items() if any(s in v for s in ("/srv/suite", "suite.example"))}
    assert not leaked
    cfg = load_ecosystem_config()
    assert [r.name for r in cfg.repos] == ["acme-app"]
    for loc in (cfg.output_dir, cfg.embedding_index_path, cfg.architecture_memory_path):
        assert Path(loc).is_relative_to(p.state_dir)


def test_a_profile_run_writes_only_under_its_state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                      local_semgrep_rules) -> None:
    """The whole nightly repo audit in a profile: findings in the profile's DB, every file under its state dir,
    nothing in the working directory (where the default profile's relative paths point), none of the suite's
    overview in a prompt."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import auditor.db as db
    import auditor.finding_class_llm as finding_class_llm
    import auditor.llm_client as llm_mod
    import auditor.pack_classes as pack_classes
    import auditor.trust_metrics as trust_metrics
    from pipelines.nightly_repo_audit import run as repo_run

    mirror = Path(host_path("~/mirrors/acme-app"))
    mirror.mkdir(parents=True)
    (mirror / "app.py").write_text("def handler(x):\n    return eval(x)\n", encoding="utf-8")
    for args in (("init", "-q", "-b", "dev"), ("add", "."), ("-c", "user.email=t@t", "-c", "user.name=t",
                                                            "commit", "-qm", "init")):
        subprocess.run(["git", *args], cwd=mirror, check=True, capture_output=True)
    p = activate(monkeypatch, make_profile(tmp_path))

    suite_runs = _runs(db.SessionLocal)
    engine = create_engine(db.normalize_database_url(p.database_url), future=True)
    db.Base.metadata.create_all(engine)
    own = sessionmaker(bind=engine, future=True)
    monkeypatch.setattr(db, "SessionLocal", own)
    monkeypatch.setattr(db, "normalized_database_url", db.normalize_database_url(p.database_url))
    prompts: list[str] = []
    classified = {"n": 0}

    def classify(*_a, **_k):
        classified["n"] += 1
        return {"skipped": "profile test"}

    def no_model(*_a, **_k):
        raise AssertionError("profile nightly run must not call finding_class_llm.classify_rows")

    monkeypatch.setattr(llm_mod.LLMClient, "health_check", lambda self: (True, "ok"))
    monkeypatch.setattr(llm_mod.LLMClient, "generate", lambda self, prompt, **kw: prompts.append(str(prompt)) or "[]")
    # Same seam as the pipeline smoke test: a frozen class prompt would otherwise
    # poll the Anthropic batch API from pack_classes.run_quietly.
    monkeypatch.setattr(pack_classes, "run_quietly", classify)
    monkeypatch.setattr(finding_class_llm, "classify_rows", no_model)
    # Revalidation's agent-PR refresh calls the GitHub API: fail it so revalidate uses the cache.
    def no_github(*_a, **_k):
        raise RuntimeError("profile nightly run stays off the GitHub API")

    monkeypatch.setattr(trust_metrics, "refresh_prs", no_github)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    suite_dirs = [ROOT / d for d in ("reports", "index", "rules", "memory", "config")]
    before = _tree(suite_dirs)

    repo_run()

    assert classified["n"] == 1
    assert list(cwd.iterdir()) == []
    assert _tree(suite_dirs) == before  # nothing written where the default profile keeps its state
    assert (p.state_dir / "reports" / "nightly_repo_report.md").is_file()
    assert _runs(own) == 1 and _runs(db.SessionLocal) == 1  # SessionLocal is the profile's now
    monkeypatch.undo()
    assert _runs(db.SessionLocal) == suite_runs
    assert prompts and not any("Argus" in x or "argus-" in x for x in prompts)


def _tree(dirs: list[Path]) -> dict[str, float]:
    return {str(f): f.stat().st_mtime for d in dirs if d.is_dir() for f in d.rglob("*") if f.is_file()}


def _runs(factory) -> int:
    from sqlalchemy import func, select

    from auditor.db import AuditRun

    with factory() as s:
        return int(s.execute(select(func.count()).select_from(AuditRun)).scalar_one())


def test_a_db_bound_before_the_profile_stops_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import auditor.db as db
    from pipelines.nightly_repo_audit import run as repo_run

    p = activate(monkeypatch, make_profile(tmp_path))
    with pytest.raises(ProfileError, match="bound to another database"):
        profile.check_db_bound(db.normalized_database_url)  # the test DB: bound before the profile was selected
    with pytest.raises(ProfileError):
        repo_run()
    profile.check_db_bound(p.database_url)


# ── a bad profile is an error, never the default ─────────────────────────────

def _bad_profiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SUITE_DB_AGAIN", os.environ["DATABASE_URL"])
    yield "missing dir", tmp_path / "profiles" / "nope"
    d = make_profile(tmp_path, "noeco")
    (d / "ecosystem.yaml").unlink()
    yield "no ecosystem.yaml", d
    d = make_profile(tmp_path, "nocap")
    (d / "profile.yaml").write_text("state_dir: ~/x\n")
    yield "no budget_usd", d
    yield "unknown key", make_profile(tmp_path, "typo", profile_yaml={"budget": 3})
    yield "a suite repo", make_profile(tmp_path, "suite", repos=("argus-cortex",))
    yield "a working checkout", make_profile(tmp_path, "checkout", eco_path="~/acme-app")
    yield "state inside the repo", make_profile(tmp_path, "state", profile_yaml={"state_dir": str(ROOT / "reports")})
    yield "the suite's DB", make_profile(tmp_path, "samedb", profile_yaml={"database_url_env": "SUITE_DB_AGAIN"})
    yield "the suite's RAG collection", make_profile(
        tmp_path, "samerag", profile_yaml={"rag": {"collection": "audit_docs", "ingest_url_env": "X"}})
    yield "not a profile name", make_profile(tmp_path, "Not_A_Name")
    yield "the checked-in example, in place", ROOT / "contrib" / "profiles" / "example"


def test_sqlite_tilde_path_is_checked_as_sqlite_relative_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = make_profile(tmp_path, profile_yaml={"database_url_env": "PROFILE_DB"})
    monkeypatch.chdir(ROOT)
    monkeypatch.setenv("PROFILE_DB", "sqlite:///~/data/app.db")
    with pytest.raises(ProfileError, match="database .* inside this repo"):
        profile.load(d)


def test_sqlite_database_inside_repo_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = make_profile(tmp_path, profile_yaml={"database_url_env": "PROFILE_DB"})
    monkeypatch.setenv("PROFILE_DB", f"sqlite:///{ROOT / 'reports' / 'audit.db'}")
    with pytest.raises(ProfileError, match="database .* inside this repo"):
        profile.load(d)


def test_a_bad_profile_is_an_error_never_the_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor.config import load_ecosystem_config

    cases = list(_bad_profiles(tmp_path, monkeypatch))
    assert len(cases) == 11
    for why, d in cases:
        monkeypatch.setenv(profile.PROFILE_ENV, str(d))
        profile._APPLIED = None
        with pytest.raises(ProfileError):
            profile.apply_from_env()
        with pytest.raises(ProfileError):  # every reader fails closed too: never the suite's repos
            load_ecosystem_config()
        assert why


def test_the_api_never_falls_back_to_the_suites_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import audit_api

    p = activate(monkeypatch, make_profile(tmp_path))
    assert Path(audit_api._output_dir()).is_relative_to(p.state_dir)
    (p.dir / "ecosystem.yaml").write_text("repos: []\n")  # broken after activation
    with pytest.raises(ValueError):
        audit_api._output_dir()


def test_the_example_profile_validates_once_copied_out(tmp_path: Path) -> None:
    d = tmp_path / "profiles" / "example"
    shutil.copytree(ROOT / "contrib" / "profiles" / "example", d)
    p = profile.load(d)
    assert p.repos == ("example-app",) and p.budget_usd > 0 and not p.rag_enabled and not p.api_base_url


def test_the_cli_selects_the_profile_before_the_db_binds(tmp_path: Path) -> None:
    """``--profile`` in a fresh process: the DB check in ``main`` passes only if the profile was in the env before
    ``auditor.db`` bound its engine."""
    d = make_profile(tmp_path)
    env = {**os.environ, "AI_AUDIT_HOST_HOME": os.environ["AI_AUDIT_HOST_HOME"]}
    env.pop(profile.PROFILE_ENV, None)
    out = subprocess.run([sys.executable, "cli.py", "--profile", str(d), "budget", "--json"], cwd=ROOT, env=env,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-800:]
    summary = json.loads(out.stdout)
    assert summary["profile"] == "acme" and summary["profile_cap"]["cap"] == 5
    late = subprocess.run([sys.executable, "cli.py", "budget", "--profile", str(d)], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=120)
    assert late.returncode != 0


def test_select_from_argv_takes_the_flag_only_before_the_command(tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(profile.PROFILE_ENV, raising=False)
    assert profile.select_from_argv(["repo-run", "--profile", "x"]) == ""
    assert profile.PROFILE_ENV not in os.environ
    monkeypatch.setenv(profile.PROFILES_ROOT_ENV, str(tmp_path))
    assert profile.select_from_argv(["--profile=acme", "repo-run"]) == str((tmp_path / "acme").resolve())
    with pytest.raises(ProfileError):
        profile.select_from_argv(["--profile", "default", "repo-run"])


# ── nothing public, nothing suite-facing ─────────────────────────────────────

def _demo_build():
    spec = importlib.util.spec_from_file_location("demo_build", ROOT / "demo" / "build.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.build


def _ingest_ecosystem_script():
    spec = importlib.util.spec_from_file_location("ingest_eco", ROOT / "scripts" / "ingest_ecosystem_to_rag.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.main


def _awareness_check():
    # Register the module before exec: a dataclass looks itself up in sys.modules.
    name = "check_pack_awareness"
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "check_pack_awareness.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod.main


def _suite_only_actions(out: Path):
    from auditor import linchpin, pack_awareness, rag_client, topology_public
    from pipelines import ecosystem_audit
    from wiki import build, public, publish, rag, refresh

    return {
        "ecosystem run": lambda: ecosystem_audit.run(),
        "wiki build": lambda: build.build(None, out),
        "wiki refresh": lambda: refresh.refresh(out),
        "wiki export": lambda: public.export(out),
        "docs bundle publish": lambda: publish.publish(out),
        "wiki RAG ingest": lambda: rag.ingest(out),
        "public topology": lambda: topology_public.export(out / "topology.json"),
        "P0 labels": lambda: linchpin.apply_labels({}),
        "demo tape": lambda: _demo_build()(out, {}),
        "pack-awareness install": lambda: pack_awareness.install_all(),
        "pack-awareness drift check": lambda: _awareness_check()([]),
        "RAG search": lambda: rag_client.search("where"),
        "suite docs into RAG": lambda: _ingest_ecosystem_script()(),
    }


def test_suite_only_actions_are_refused_in_a_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    import urllib.request

    def no_network(*a, **k):
        raise AssertionError("a refused action reached the network")

    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    monkeypatch.setattr(subprocess, "run", no_network)
    activate(monkeypatch, make_profile(tmp_path))
    actions = _suite_only_actions(tmp_path / "out")
    for what, call in actions.items():
        with pytest.raises(ProfileRefused):
            call()
        assert what
    assert not (tmp_path / "out").exists()


def test_the_cli_refuses_suite_only_commands_in_a_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import cli

    activate(monkeypatch, make_profile(tmp_path))
    monkeypatch.setattr(profile, "check_db_bound", lambda url: None)
    for argv in (["ecosystem-run"], ["wiki", "export"], ["wiki", "build", "--dry-run"]):
        monkeypatch.setattr(sys, "argv", ["ai-audit", *argv])
        with pytest.raises(ProfileRefused):
            cli.main()


def test_status_goes_only_to_the_profiles_own_webhooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conductor import webhook

    sent: list[str] = []
    monkeypatch.setattr(webhook, "_post", lambda url, *a, **k: sent.append(url) or {"sent": True})
    monkeypatch.setenv("AI_AUDIT_MITHRANDIR_WEBHOOK_URL", "http://suite.example.invalid/hook")
    monkeypatch.setenv("AI_AUDIT_STATUS_WEBHOOKS", json.dumps([{"name": "s", "url": "http://suite.example.invalid/s"}]))
    activate(monkeypatch, make_profile(tmp_path))
    assert webhook.notify_mithrandir(status={})["skipped"]
    assert webhook.notify_mithrandir(status={}, webhook_url="http://suite.example.invalid/hook")["skipped"]
    assert webhook.notify_extra_targets(status={}) == []
    assert sent == []

    own = make_profile(tmp_path / "b", "hooks", profile_yaml={"status_webhooks": [
        {"name": "mine", "url": "https://inbox.example.invalid/mine", "token_env": ""}]})
    activate(monkeypatch, own)
    webhook.notify_extra_targets(status={})
    assert sent == ["https://inbox.example.invalid/mine"]


def test_rag_sends_only_to_the_profiles_own_collection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import rag_client

    class Session:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        def post(self, url, data, headers, timeout):
            self.calls.append((url, json.loads(data)))
            return type("R", (), {"status_code": 200, "text": "", "json": lambda self: {"deleted": 1}})()

    monkeypatch.setenv("INGEST_SHARED_SECRET", "s")
    monkeypatch.setenv("AI_AUDIT_RAG_INGEST_URL", "http://suite.example.invalid:9050/ingest")
    activate(monkeypatch, make_profile(tmp_path))
    s = Session()
    res = rag_client.post_documents([{"id": "a"}], session=s)
    assert not res["ingested"] and "no RAG target" in res["error"]
    assert not rag_client.delete_documents(["a"], session=s)["deleted"]
    assert s.calls == []

    monkeypatch.setenv("ACME_RAG_URL", "http://rag.example.invalid:9050/ingest")
    activate(monkeypatch, make_profile(tmp_path / "b", "ragged", profile_yaml={
        "rag": {"collection": "acme_docs", "ingest_url_env": "ACME_RAG_URL"}}))
    assert rag_client.post_documents([{"id": "a"}], session=s)["ingested"]
    assert rag_client.delete_documents(["a"], session=s)["deleted"]
    assert [(u, b["collection"]) for u, b in s.calls] == [("http://rag.example.invalid:9050/ingest", "acme_docs"),
                                                          ("http://rag.example.invalid:9050/delete", "acme_docs")]
    blocked = rag_client.post_documents([{"id": "a"}], session=s, url="http://suite.example.invalid:9050/ingest")
    assert not blocked["ingested"] and len(s.calls) == 2


def test_a_suite_ingest_url_set_after_activation_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pack 2e72f499b7: the ingest URL is checked against the profile's own variable, not only for being set."""
    from auditor import rag_client

    monkeypatch.setenv("ACME_RAG_URL", "http://rag.example.invalid:9050/ingest")
    activate(monkeypatch, make_profile(tmp_path, profile_yaml={
        "rag": {"collection": "acme_docs", "ingest_url_env": "ACME_RAG_URL"}}))
    assert rag_client.profile_block() == ""
    monkeypatch.setenv("AI_AUDIT_RAG_INGEST_URL", "http://rag.example.invalid:9050/ingest/")  # same URL
    assert rag_client.profile_block() == ""
    monkeypatch.setenv("AI_AUDIT_RAG_INGEST_URL", "http://suite.example.invalid:9050/ingest")
    assert "not the profile's own" in rag_client.profile_block()
    monkeypatch.setenv("AI_AUDIT_RAG_INGEST_URL", "http://rag.example.invalid:9050/ingest")
    monkeypatch.delenv("ACME_RAG_URL")
    assert "ACME_RAG_URL" in rag_client.profile_block()


def test_no_suite_rules_or_suite_overview_in_a_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import suite_rules
    from auditor.ecosystem_briefing import build_ecosystem_overview

    cat = tmp_path / "catalogue"
    cat.mkdir()
    (cat / "check.py").write_text("")
    (cat / "catalogue.toml").write_text("")
    monkeypatch.setenv("AI_AUDIT_SUITE_RULES_DIR", str(cat))
    assert suite_rules.catalogue_dir() == cat  # the default profile runs it
    activate(monkeypatch, make_profile(tmp_path))
    assert suite_rules.catalogue_dir() is None
    monkeypatch.setenv("AI_AUDIT_SUITE_RULES_DIR", str(cat))  # even set again after activation
    assert suite_rules.catalogue_dir() is None
    assert build_ecosystem_overview() == ""
    roles = "## Repos\n\n| Area | Repo | Role |\n|---|---|---|\n| App | [acme-app](u) | the web app |\n"
    activate(monkeypatch, make_profile(tmp_path / "b", "roles", files={"ecosystem.md": roles}))
    overview = build_ecosystem_overview()
    assert "acme-app" in overview and "Argus" not in overview and "argus-" not in overview


def test_world_model_packs_leave_out_the_suite_pack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor.agent_pack import emit_world_model_packs

    p = activate(monkeypatch, make_profile(tmp_path))
    packs = emit_world_model_packs(output_dir=p.state_dir / "reports", include_repos=False)
    assert "pack-world-ecosystem" not in [x.work_item_id for x in packs]


# ── autonomy ─────────────────────────────────────────────────────────────────

def test_autonomy_is_report_only_unless_the_profile_raises_it(tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import autonomy

    monkeypatch.setenv("AI_AUDIT_AUTONOMY_CONFIG", str(ROOT / "config" / "autonomy.yaml"))  # the suite's, in .env
    p = activate(monkeypatch, make_profile(tmp_path))
    cfg = autonomy.load_config()
    assert (cfg.default, cfg.floor, cfg.ceiling) == ("report", "report", "report")
    d = autonomy.decide("acme-app", "bug", agent="claude-code:claude-opus-5.5", paths=["app.py"], title="fix",
                        output_dir=p.state_dir / "reports")
    assert d.level == "report" and not d.may_open_pr

    (p.dir / "autonomy.yaml").write_text("mature_days: 10\n")  # says nothing about ranks: still report
    assert autonomy.load_config().default == "report"
    (p.dir / "autonomy.yaml").write_text("default: pr\nceiling: pr\n")
    raised = autonomy.load_config()
    assert raised.default == "pr" and raised.floor == "report"
    assert "secret_exposure" in raised.sensitive_classes  # the suite's sensitive floor still holds
    assert autonomy.decide("acme-app", "bug", agent="claude-code:claude-opus-5.5", paths=["app.py"], title="fix",
                           output_dir=p.state_dir / "reports").may_open_pr


def test_a_profile_can_add_to_the_sensitive_floor_but_never_drop_it(tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import autonomy

    monkeypatch.setenv("AI_AUDIT_AUTONOMY_CONFIG", str(ROOT / "config" / "autonomy.yaml"))
    p = activate(monkeypatch, make_profile(tmp_path))
    suite = autonomy.load_config(ROOT / "config" / "autonomy.yaml")
    assert suite.sensitive_classes and suite.sensitive_paths
    for text in ("sensitive: {}\n", "sensitive:\n", "sensitive:\n  classes: []\n  paths: []\n",
                 "irreversible: {}\n"):
        (p.dir / "autonomy.yaml").write_text(text)
        cfg = autonomy.load_config()
        assert cfg.sensitive_classes == suite.sensitive_classes, text
        assert cfg.sensitive_paths == suite.sensitive_paths, text
        assert [t.pattern for t in cfg.sensitive_titles] == [t.pattern for t in suite.sensitive_titles], text
    (p.dir / "autonomy.yaml").write_text("sensitive:\n  classes: [billing]\n  paths: ['**/refunds/**']\n")
    cfg = autonomy.load_config()
    assert cfg.sensitive_classes == suite.sensitive_classes | {"billing"}
    assert cfg.sensitive_paths == (*suite.sensitive_paths, "**/refunds/**")


# ── spend ────────────────────────────────────────────────────────────────────

def test_profile_spend_is_tagged_and_capped_and_leaves_the_suite_lanes_alone(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor.spend_ledger import BudgetExceeded, SpendLedger

    led = SpendLedger(tmp_path / "spend.db")
    led.record_manual("audit_batch", 1.0, "suite")
    activate(monkeypatch, make_profile(tmp_path))  # budget_usd: 5
    led.record_manual("audit_batch", 3.0, "profile")
    assert led.remaining("audit_batch") == pytest.approx(2.0)
    led.record_manual("classes", 2.0, "profile")
    with pytest.raises(BudgetExceeded, match="profile acme"):
        led.check("audit_batch")
    summary = led.summary()
    assert summary["profile"] == "acme" and summary["profile_cap"]["spent"] == pytest.approx(5.0)
    assert summary["lanes"]["audit_batch"]["spent"] == pytest.approx(3.0)
    assert summary["by_profile"] == {"default": 1.0, "acme": 5.0}

    monkeypatch.delenv(profile.PROFILE_ENV)
    assert led.scope() == ""
    assert led.spent("audit_batch", profile="") == pytest.approx(1.0)  # the suite's lane: its own rows
    assert led.summary()["lanes"]["audit_batch"]["spent"] == pytest.approx(1.0)
    assert led.spent_toward_total() == pytest.approx(6.0)  # one bill: the total cap counts everyone
    led.check("audit_batch")
    rows = sqlite_rows(tmp_path / "spend.db")
    assert sorted(rows) == [("", 1.0), ("acme", 2.0), ("acme", 3.0)]


def sqlite_rows(path: Path) -> list[tuple[str, float]]:
    import sqlite3

    with sqlite3.connect(path) as c:
        return c.execute("SELECT profile, cost_usd FROM spend").fetchall()


def test_an_old_ledger_gains_the_profile_column(tmp_path: Path) -> None:
    import sqlite3

    from auditor.spend_ledger import SpendLedger

    path = tmp_path / "old.db"
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE spend (ts REAL NOT NULL, lane TEXT NOT NULL, model TEXT NOT NULL, input_tokens "
                  "INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cache_write INTEGER NOT NULL DEFAULT 0, "
                  "cache_read INTEGER NOT NULL DEFAULT 0, batch INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL, "
                  "note TEXT DEFAULT '')")
        c.execute("INSERT INTO spend VALUES (strftime('%s','now'), 'audit', 'manual', 0, 0, 0, 0, 0, 2.5, '')")
    led = SpendLedger(path)
    assert led.spent("audit", profile="") == pytest.approx(2.5)


def test_a_profile_takes_its_own_pipeline_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor.locks import lock_key

    activate(monkeypatch, make_profile(tmp_path))
    assert lock_key("repo-audit") == "ai_audit_lock:profile:acme:repo-audit"


# ── outside git ──────────────────────────────────────────────────────────────

def _real_profiles_root() -> Path | None:
    """Where this machine's profiles live, or None when it has none to look in: the uid has no passwd entry (the
    validation container runs as a bare uid) and no profiles root is set, so there is no real home to read."""
    if root := os.environ.get(profile.PROFILES_ROOT_ENV):
        return Path(root)
    try:
        home = Path(pwd.getpwuid(os.getuid()).pw_dir)  # the real home: conftest points AI_AUDIT_HOST_HOME elsewhere
    except KeyError:
        return None
    return home / ".config" / "ai-code-auditor" / "profiles"


def _profile_terms(root: Path | None) -> set[str]:
    terms: set[str] = set()
    for d in sorted(p for p in root.glob("*") if p.is_dir()) if root is not None and root.is_dir() else []:
        terms.add(d.name)
        for f, key in (("ecosystem.yaml", "repos"), ("repo_mirrors.yaml", "mirrors")):
            try:
                items = (yaml.safe_load((d / f).read_text(encoding="utf-8")) or {}).get(key) or []
            except (OSError, yaml.YAMLError, AttributeError):
                continue
            for item in items:
                if isinstance(item, dict):
                    terms.add(str(item.get("name") or ""))
                    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$", str(item.get("url") or ""))
                    if m:
                        terms.add(m.group(1).split("/", 1)[1])
    return {t for t in terms if len(t) >= 3}


def test_the_checked_in_tree_names_no_profile_repo() -> None:
    """A profile's repos are private to it: no checked-in file names one, nor a profile on this machine.
    Only the generic example (example-*) is in git."""
    files = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout.split(b"\0")
    terms = _profile_terms(_real_profiles_root()) - {"example", "example-app"}
    example = _profile_terms(ROOT / "contrib" / "profiles")
    assert example == {"example", "example-app"}
    if not terms:
        return
    pattern = re.compile("|".join(rf"(?<![\w-]){re.escape(t)}(?![\w-])" for t in sorted(terms)), re.IGNORECASE)
    hits = []
    for name in filter(None, files):
        path = ROOT / name.decode()
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        hits += [f"{name.decode()}: {m.group(0)}" for m in pattern.finditer(text)]
    assert not hits, "a profile's repo or name is checked in:\n" + "\n".join(hits[:20])


def test_compose_never_selects_or_mounts_a_profile() -> None:
    """Profiles run on the host venv; the suite's containers must never pick one up (it would also fail closed:
    the profile dir isn't mounted)."""
    for f in ("docker-compose.yml", ".env.example", "Dockerfile"):
        text = (ROOT / f).read_text(encoding="utf-8")
        assert profile.PROFILE_ENV not in text and "ai-code-auditor/profiles" not in text, f


# ── the timer ────────────────────────────────────────────────────────────────

def test_a_profile_timer_never_overlaps_a_busy_window() -> None:
    for at in ("00:30", "00:45", "01:30", "02:00", "04:30", "05:59", "23:45"):
        assert profile.schedule_conflicts(at), at
    for at in ("06:30", "07:00", "12:00", "23:00"):
        assert profile.schedule_conflicts(at) == [], at
    assert any("on Sun" in c for c in profile.schedule_conflicts("04:00"))  # the weekly wiki refresh


def test_every_overnight_timer_and_gpu_window_is_read(tmp_path: Path) -> None:
    shutil.copytree(ROOT / "config", tmp_path / "config")
    shutil.copytree(ROOT / "contrib" / "systemd", tmp_path / "contrib" / "systemd")
    (tmp_path / "contrib/systemd/user/ai-audit-new.timer").write_text("[Timer]\nOnCalendar=*-*-* 11:00:00\n")
    gpu = yaml.safe_load((tmp_path / "config/gpu_lease.yaml").read_text())
    gpu["windows"] = [{"name": "forge", "start": "14:00", "duration": "2h", "days": ["Sat"]}]
    (tmp_path / "config/gpu_lease.yaml").write_text(yaml.safe_dump(gpu))
    assert profile.schedule_conflicts("11:15", tmp_path) == ["ai-audit-new 11:00-12:00"]
    assert profile.schedule_conflicts("13:30", tmp_path) == ["GPU lease window forge 14:00-16:00 on Sat"]
    names = {b.name for b in profile.busy_windows(tmp_path)}
    assert not any("profile" in n for n in names)  # its own template is not a busy window
    timers = {t.stem for t in (ROOT / "contrib/systemd/user").glob("*.timer")} - {"ai-audit-profile@",
                                                                                 "ai-audit-merge-poll",
                                                                                 "ai-audit-watchdog",
                                                                                 "ai-audit-provider-usage",
                                                                                 "ai-audit-pr-state",
                                                                                 "ai-audit-conflict-resolution-bot",
                                                                                 "ai-audit-red-ci-bot",
                                                                                 "ai-audit-review-bot",
                                                                                 "ai-audit-merge-bot",
                                                                                 "ai-audit-landing-queue",
                                                                                 "ai-audit-dependency-sweeper"}
    assert timers <= {b.name for b in profile.busy_windows()}  # these run all day, a pass at a time


@pytest.mark.parametrize("budget", [".nan", ".inf", "-.inf"])
def test_a_non_finite_budget_is_refused(tmp_path: Path, budget: str) -> None:
    # pack-ai-code-auditor-5f1bd2ff87: .nan and .inf are YAML floats and neither is < 0, so they passed, and no
    # spend is ever >= either: the profile ran with no spend cap at all.
    d = make_profile(tmp_path)
    (d / "profile.yaml").write_text(f"budget_usd: {budget}\n", encoding="utf-8")
    with pytest.raises(ProfileError, match="budget_usd"):
        profile.load(d)


def test_a_gpu_window_in_minutes_is_read(tmp_path: Path) -> None:
    # pack-ai-code-auditor-42fcdef14a: float("90m".rstrip("h")) raised, losing every busy window, not just this one.
    (tmp_path / "config").mkdir()
    (tmp_path / "config/gpu_lease.yaml").write_text(yaml.safe_dump({"windows": [
        {"name": "a", "start": "14:00", "duration": "90m"}, {"name": "b", "start": "01:00", "duration": "1h30m"},
        {"name": "c", "start": "03:00", "duration": "1.5h"}, {"name": "d", "start": "05:00", "duration": "2h"}]}))
    assert [(b.name, b.end - b.start) for b in profile.busy_windows(tmp_path)] == [
        ("GPU lease window a", 90), ("GPU lease window b", 90), ("GPU lease window c", 90), ("GPU lease window d", 120)]
    (tmp_path / "config/gpu_lease.yaml").write_text(yaml.safe_dump({"windows": [
        {"name": "x", "start": "14:00", "duration": "soon"}]}))
    with pytest.raises(ProfileError, match="duration"):
        profile.busy_windows(tmp_path)


def test_empty_yaml_configs_are_treated_as_absent(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/rest_windows.yaml").write_text("")
    (tmp_path / "config/gpu_lease.yaml").write_text("")
    assert profile.busy_windows(tmp_path) == []


def test_a_uid_with_no_passwd_entry_still_runs_the_check(monkeypatch) -> None:
    # validate_patch's container runs as a bare uid with no passwd entry: getpwuid raised KeyError there, so this
    # check failed on every dev commit and each ai-code-auditor validation reran the whole suite on the base (#545).
    def no_entry(uid: int):
        raise KeyError(f"getpwuid(): uid not found: {uid}")

    monkeypatch.setattr(pwd, "getpwuid", no_entry)
    monkeypatch.delenv(profile.PROFILES_ROOT_ENV, raising=False)
    assert _real_profiles_root() is None and _profile_terms(None) == set()
    test_the_checked_in_tree_names_no_profile_repo()
    monkeypatch.setenv(profile.PROFILES_ROOT_ENV, "/somewhere/profiles")
    assert _real_profiles_root() == Path("/somewhere/profiles")  # a set root is still read


def test_config_path_refuses_traversal_and_escaping_symlinks_in_active_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from argus_cortex.fs import PathRefused

    outside = tmp_path / "outside.yaml"
    outside.write_text("x: 1\n", encoding="utf-8")
    pdir = make_profile(tmp_path)
    (pdir / "escaped.yaml").symlink_to(outside)
    activate(monkeypatch, pdir)
    with pytest.raises(PathRefused):
        profile.config_path("../outside.yaml")
    with pytest.raises(PathRefused):
        profile.config_path("escaped.yaml")


@pytest.mark.parametrize(("duration", "expected"), [("2.05h", 123), ("4.1h", 246), ("1.5h", 90)])
def test_busy_windows_rounds_fractional_hours_without_float_truncation(
    tmp_path: Path, duration: str, expected: int
) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "gpu_lease.yaml").write_text(
        f'windows:\n  - name: w\n    start: "02:00"\n    duration: "{duration}"\n',
        encoding="utf-8",
    )
    windows = [w for w in profile.busy_windows(tmp_path) if w.name == "GPU lease window w"]
    assert len(windows) == 1
    assert windows[0].end - windows[0].start == expected
