"""Regression tests for auditor/llm_client.py fallback heuristics and line parsing."""
from __future__ import annotations

import pytest

from auditor.contracts import CodeUnit
from auditor.llm_client import _heuristic_findings, _parse_findings_json, finding_line


def _unit(text: str, start: int = 10) -> CodeUnit:
    return CodeUnit(id="u", repo="r", file_path="r/a.py", symbol="f", kind="function",
                    language="python", start_line=start, end_line=start + text.count("\n"),
                    raw_text=text)


def _kinds(text: str) -> dict[str, int]:
    return {f.title: f.line for f in _heuristic_findings(_unit(text))}


@pytest.mark.parametrize("value", [float("inf"), float("-inf")])
def test_an_infinite_line_falls_back(value):
    assert finding_line(value, _unit("x", start=7)) == 7


def test_overflowing_line_in_llm_json_does_not_abort_parsing():
    findings = _parse_findings_json('[{"title": "a", "line": 1e999}, {"title": "b", "line": 3}]', _unit("x\ny\nz"))
    assert [(f.title, f.line) for f in findings] == [("a", 10), ("b", 12)]


_CODE = "def f(p):\n    x = load(p)\n    save(x,  p)\n    save(x,  p)\n    return JSONResponse(status_code=503)"


@pytest.mark.parametrize("value,line", [
    (2, 11), (2.0, 11), ("2", 11), ("L2", 11), ("lines 2-4", 11), ("2-3, 5", 11),  # counted from the unit's top
    ("return JSONResponse(status_code=503)", 14), ("`x  = load(p)`", 11),  # quoted code
    ("x = load(p) ... save", 11), ("x = load(p); save(x, p)", 11), ("x = load(p)\nsave(x, p)", 11),
    ("x = load(p) ... never(there)", 10), ("x = load(p); drop(p)", 10),  # the rest of the quote isn't in the code
    ("save(x, p) ... x = load(p)", 10), ("return JSONResponse(...)", 14), ("x = load(p)...", 11),
    ("x = load(p); save(x, p);", 11), ("x = load(p) ... save(x, p).", 11),  # closed with the quote's own punctuation
    ("save(x, p)", 10), ("return Missing(status_code=503)", 10), ("return", 10),  # twice, absent, too short
    (0, 10), (-1, 10), (6, 10), (9999, 10), (None, 10), ([], 10), ("", 10),  # outside the unit, or no line
])
def test_a_models_line_is_placed_in_the_file(value, line):
    assert finding_line(value, _unit(_CODE)) == line


def test_a_line_of_stitched_module_code_is_placed_in_its_own_run():
    unit = _unit("A = 1\nB = 2\nC = 3", start=4)
    unit.ast_features["segments"] = [[4, 5], [40, 40]]
    assert [finding_line(n, unit) for n in (1, 2, 3)] == [4, 5, 40]


def test_a_cached_reply_follows_a_unit_that_moved(tmp_path, monkeypatch):
    # The review key hashes the unit's text, not its place, so a move is a cache hit. The stored
    # reply still counts lines from the top of that text; analyze_code must place them in the file
    # the unit now occupies, not where it sat when the reply was cached.
    from auditor.llm_cache import ReviewCache

    reply = '[{"title": "a", "line": 2}]'
    calls = []
    client = _ollama("http://packs-cache/api/generate")
    client.cache = ReviewCache(tmp_path / "cache.db", ttl_days=1)
    monkeypatch.setattr(client, "generate", lambda prompt, **kw: calls.append(prompt) or reply)
    placed = [client.analyze_code(_unit(_CODE, start=s))[0].line for s in (10, 500)]
    assert len(calls) == 1 and client.cache_hits == 1
    assert placed == [11, 501]


@pytest.mark.parametrize("text", [
    "def hash_password(pw):\n    return bcrypt(pw)\n",
    "key = os.environ['SECRET_KEY']\n",
    "pw = os.getenv('DB_PASSWORD', '')\n",
    '"""Rotate the secret."""\n',
    "form = {'password': field}\n",
    "if password == 'abcd':\n    pass\n",
])
def test_secret_rule_ignores_mentions(text):
    assert "Potential hardcoded secret" not in _kinds(text)


@pytest.mark.parametrize("text,line", [
    ("x = 1\nAPI_KEY = 'sk-live-abcdef'\n", 11),
    ("cfg = {\n  'password': \"hunter22\",\n}\n", 11),
    ("token: str = 'ghp_abcdef'\n", 10),
])
def test_secret_rule_flags_literals_with_their_line(text, line):
    findings = [f for f in _heuristic_findings(_unit(text)) if f.title == "Potential hardcoded secret"]
    assert len(findings) == 1
    assert findings[0].line == line and findings[0].severity == "HIGH"
    # Evidence is the cited line with the secret literal masked, never the secret itself.
    cited = text.split("\n")[line - 10].strip()
    head, _, tail = findings[0].evidence.partition("***")
    assert _ and cited.startswith(head) and cited.endswith(tail)


@pytest.mark.parametrize("text", [
    "pprint(x)\n", "fp = fingerprint(x)\n", "bp = blueprint(app)\n", "doc.print(x)\n",
    "todos = []\n", "todo_list.append(x)\n",
])
def test_quality_rules_ignore_substrings(text):
    assert _kinds(text) == {}


def test_quality_rules_report_matching_lines():
    kinds = _kinds("a = 1\n# TODO: fix\nb = 2\nprint(b)\n")
    assert kinds == {"TODO marker found": 11, "Debug print statement present": 13}


def _ollama(endpoint: str, num_gpu_layers: int = -1):
    from auditor.config import ModelProviderConfig
    from auditor.llm_client import LLMClient

    cfg = ModelProviderConfig(provider="ollama", model="m", endpoint=endpoint, temperature=0.1)
    return LLMClient(provider_config=cfg, num_gpu_layers=num_gpu_layers)


@pytest.mark.parametrize("gpu", [-1, 12])
def test_ollama_temperature_goes_in_options(monkeypatch, gpu):
    c = _ollama(f"http://packs-temp-{gpu}/api/generate", num_gpu_layers=gpu)
    seen: dict = {}
    monkeypatch.setattr(c, "_do_generate", lambda payload, headers: seen.update(payload) or "[]")
    assert c.generate("hi") == "[]"
    assert "temperature" not in seen
    assert seen["options"]["temperature"] == 0.1
    assert seen["options"].get("num_gpu") == (gpu if gpu >= 0 else None)


@pytest.mark.parametrize("body", [ValueError("not json"), {"models": ["qwen3:8b"]}, ["x"]])
def test_ollama_health_check_malformed_tags_is_unhealthy(monkeypatch, body):
    import auditor.llm_client as llm_mod

    class Resp:
        def raise_for_status(self) -> None: ...

        def json(self):
            if isinstance(body, Exception):
                raise body
            return body

    monkeypatch.setattr(llm_mod.requests, "get", lambda url, timeout: Resp())
    ok, msg = _ollama("http://packs-health/api/generate").health_check()
    assert ok is False and msg


def test_file_briefing_is_relative_to_the_repo_root(tmp_path):
    root = tmp_path / "mirrors" / "repo"
    unit = CodeUnit(id="u", repo="repo", file_path=str(root / "pkg" / "a.py"), symbol="f",
                    kind="function", language="python", start_line=1, end_line=2, raw_text="x")
    prompt = _ollama("http://packs-brief/api/generate").build_prompt(unit, repo_path=str(root))
    assert "Auditing: pkg/a.py" in prompt
