"""scripts/overflow_eval.py: what is written beside a public prompt is as clean as the prompt (no model calls)."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from auditor.contracts import CodeUnit
from auditor.outside_models import PublicScope

ROOT = Path(__file__).resolve().parents[1]


def _load(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("overflow_eval_script", ROOT / "scripts" / "overflow_eval.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def test_the_returned_unit_is_scrubbed_and_gated_like_the_prompt(tmp_path: Path, monkeypatch) -> None:
    oe = _load(monkeypatch)
    root = Path("/home/builder/svc")  # nothing is read from it: the scanner and chunker are faked
    body = ("def call_backend(x):\n    # talks to hidden-repo on secret-host, built in /home/builder/svc/app.py\n"
            + "    x = run(x)\n" * 40)
    unit = CodeUnit(id="u1", repo="svc", file_path=f"{root}/app.py", symbol="call_backend", kind="function",
                    language="python", start_line=1, end_line=42, raw_text=body, raw_text_hash="h",
                    ast_features={"imports": ["hidden-repo.client"]})
    monkeypatch.setattr(oe, "ECOSYSTEM_DOC", tmp_path / "missing.md")
    monkeypatch.setattr(oe, "load_ecosystem_config",
                        lambda: SimpleNamespace(repos=[SimpleNamespace(name="svc", enabled=True)]))
    monkeypatch.setattr(oe, "resolve_scan_root", lambda repo: root)
    monkeypatch.setattr(oe, "scan_repo", lambda repo: ["app.py"])
    monkeypatch.setattr(oe, "build_repo_briefing", lambda name, root: "briefing")
    monkeypatch.setattr(oe, "extract_code_units", lambda name, f: [unit])

    class FakeLLM:  # the production prompt quotes the unit's source
        def __init__(self, **kw):
            pass

        def build_prompt(self, u, repo_path):
            return f"review {u.file_path}\n{u.raw_text}"

    monkeypatch.setattr(oe, "LLMClient", FakeLLM)
    scope = PublicScope(visibility=lambda r: "public" if r == "svc" else "private", denylist=["secret-host"],
                        repos=["svc", "hidden-repo"])
    picked, skipped, pool = oe.public_prompts(1, seed=1, risky_share=0.0, scope=scope)
    assert pool == 1 and list(picked) == ["u1"], skipped
    written = json.dumps(picked)
    for leak in ("hidden-repo", "secret-host", "/home/builder"):
        assert leak not in written, f"{leak!r} reached the output"
    u = picked["u1"]["unit"]
    assert u["file_path"] == "app.py" and u["raw_text_hash"] == "h" and u["start_line"] == 1
    assert "talks to an external service on an internal host" in u["raw_text"]
    assert oe._unit(u).raw_text == u["raw_text"]  # still a CodeUnit the parser can read


def test_a_unit_whose_own_text_fails_the_gate_is_skipped(tmp_path: Path, monkeypatch) -> None:
    oe = _load(monkeypatch)
    unit = CodeUnit(id="u1", repo="svc", file_path="app.py", symbol="owner_ops@corp.example", kind="function",
                    language="python", start_line=1, end_line=2, raw_text="def f():\n    pass\n" * 30)
    monkeypatch.setattr(oe, "ECOSYSTEM_DOC", tmp_path / "missing.md")
    monkeypatch.setattr(oe, "load_ecosystem_config",
                        lambda: SimpleNamespace(repos=[SimpleNamespace(name="svc", enabled=True)]))
    monkeypatch.setattr(oe, "resolve_scan_root", lambda repo: tmp_path)
    monkeypatch.setattr(oe, "scan_repo", lambda repo: ["app.py"])
    monkeypatch.setattr(oe, "build_repo_briefing", lambda name, root: "briefing")
    monkeypatch.setattr(oe, "extract_code_units", lambda name, f: [unit])

    class FakeLLM:  # this prompt leaves the symbol out, so only the unit carries it
        def __init__(self, **kw):
            pass

        def build_prompt(self, u, repo_path):
            return f"review {u.file_path}\n{u.raw_text}"

    monkeypatch.setattr(oe, "LLMClient", FakeLLM)
    scope = PublicScope(visibility=lambda r: "public", denylist=["secret-host"], repos=["svc"])
    picked, skipped, _ = oe.public_prompts(1, seed=1, risky_share=0.0, scope=scope)
    assert picked == {} and sum(n for why, n in skipped.items() if why.startswith("opsec gate")) >= 1
