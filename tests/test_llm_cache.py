from __future__ import annotations

import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import auditor.batch_review as br
from auditor.config import ModelProviderConfig, RepoConfig
from auditor.contracts import CodeUnit
from auditor.llm_cache import ReviewCache
from auditor.llm_client import LLMClient
from tests.fake_sdk import FakeSDK


def _unit(text: str = "def f():\n    return 1\n", uid: str = "u1") -> CodeUnit:
    return CodeUnit(id=uid, repo="r", file_path="r/a.py", symbol=uid, kind="function",
                    language="python", start_line=1, end_line=2, raw_text=text)


@pytest.fixture
def cache_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "cache.db"
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE", "1")
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE_PATH", str(path))
    return path


def _client(model: str = "claude-haiku-5-5") -> LLMClient:
    return LLMClient(provider_config=ModelProviderConfig(provider="anthropic", model=model, endpoint=""))


def test_cache_roundtrip_and_ttl(tmp_path: Path) -> None:
    c = ReviewCache(tmp_path / "c.db", ttl_days=1)
    c.put("k", "m", "[]")
    assert c.get("k") == "[]"
    c._conn.execute("UPDATE reviews SET created_at = ?", (time.time() - 2 * 86400,))
    assert c.get("k") is None


def test_unchanged_unit_is_not_re_reviewed(cache_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client()
    calls: list[str] = []
    monkeypatch.setattr(c, "generate", lambda p, **kw: calls.append(p) or '[{"title": "t"}]')
    first = c.analyze_code(_unit())
    second = c.analyze_code(_unit())
    assert len(calls) == 1 and c.cache_hits == 1
    assert [f.title for f in first] == [f.title for f in second] == ["t"]
    # Changed code → new review.
    c.analyze_code(_unit("def f():\n    return 2\n"))
    assert len(calls) == 2


def test_unparseable_response_is_not_cached(cache_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client()
    calls: list[str] = []
    monkeypatch.setattr(c, "generate", lambda p, **kw: calls.append(p) or "sorry, no json")
    c.analyze_code(_unit())
    c.analyze_code(_unit())
    assert len(calls) == 2


def test_key_depends_on_model_and_effort(cache_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    u = _unit()
    k_haiku = _client("claude-haiku-5-5").cache_key(u)
    assert _client("claude-sonnet-5-5").cache_key(u) != k_haiku
    monkeypatch.setenv("AI_AUDIT_LLM_EFFORT", "medium")
    assert _client("claude-haiku-5-5").cache_key(u) != k_haiku


class _FakeBatches:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.created: list[list[dict[str, Any]]] = []

    def create(self, requests: list[dict[str, Any]]) -> Any:
        self.created.append(requests)
        return SimpleNamespace(id=f"batch_{len(self.created)}")

    def retrieve(self, batch_id: str) -> Any:
        return SimpleNamespace(processing_status="ended", request_counts=SimpleNamespace(processing=0))

    def results(self, batch_id: str) -> Any:
        reqs = self.created[int(batch_id.split("_")[1]) - 1]
        for r in reqs:
            msg = SimpleNamespace(
                content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text=self.reply)],
                usage=SimpleNamespace(input_tokens=1000, output_tokens=100),
            )
            yield SimpleNamespace(custom_id=r["custom_id"],
                                  result=SimpleNamespace(type="succeeded", message=msg))


def test_batch_prefetch_fills_cache_then_skips(cache_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_AUDIT_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_AUDIT_LLM_MODEL", "claude-haiku-5-5")
    units = [_unit(uid="a"), _unit("def g():\n    pass\n", uid="b")]
    monkeypatch.setattr(br, "resolve_scan_root", lambda repo: Path("/tmp"))
    monkeypatch.setattr(br, "scan_repo", lambda repo: ["/tmp/a.py"])
    monkeypatch.setattr(br, "extract_code_units", lambda name, f: units)
    monkeypatch.setattr(br, "build_repo_briefing", lambda name, root: "")
    fake = _FakeBatches('[{"title": "batched"}]')
    import anthropic

    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: FakeSDK(SimpleNamespace(batches=fake)))
    repos = [RepoConfig(name="r", path="/tmp")]

    stats = br.prefetch_reviews(repos, poll_s=0)
    assert stats.submitted == 2 and stats.cached_new == 2
    req = fake.created[0][0]
    assert req["params"]["output_config"] == {"effort": "low"}
    assert len(req["custom_id"]) <= 64
    assert stats.cost_usd == pytest.approx(2 * (1000 * 0.10 + 100 * 0.50) / 1e6 * 0.5)

    # Second run: everything cached, nothing submitted; normal pass reads the cache.
    stats2 = br.prefetch_reviews(repos, poll_s=0)
    assert stats2.submitted == 0 and stats2.already_cached == 2
    c = _client()
    monkeypatch.setattr(c, "generate", lambda p, **kw: pytest.fail("should be a cache hit"))
    assert [f.title for f in c.analyze_code(units[0])] == ["batched"]


# ── TTL jitter and format-only changes (#cost) ─────────────────────────────────

def test_ttl_jitter_spreads_expiry_but_is_fixed_per_key(tmp_path: Path) -> None:
    c = ReviewCache(tmp_path / "c.db", ttl_days=60, ttl_jitter=0.25)
    ttls = [c.ttl_for(f"k{i}") for i in range(400)]
    days = [t / 86400 for t in ttls]
    assert 45 <= min(days) < 48 and 72 < max(days) <= 75
    assert c.ttl_for("k1") == c.ttl_for("k1")
    # A night's worth of entries written together expires over weeks, not on one night.
    assert len({int(d) for d in days}) >= 25
    # Expiry honours the key's own TTL.
    short = min(range(400), key=lambda i: ttls[i])
    key = f"k{short}"
    c.put(key, "m", "[]")
    c._conn.execute("UPDATE reviews SET created_at = ?", (time.time() - ttls[short] - 60,))
    assert c.get(key) is None
    c._conn.execute("UPDATE reviews SET created_at = ?", (time.time() - ttls[short] + 3600,))
    assert c.get(key) == "[]"


def test_no_jitter_keeps_the_plain_ttl(tmp_path: Path) -> None:
    c = ReviewCache(tmp_path / "c.db", ttl_days=1)
    assert c.ttl_for("anything") == 86400
    assert ReviewCache(tmp_path / "d.db", ttl_days=0).ttl_for("k") is None


PY = 'def f(a, b):\n    if a:\n        return call(a, b)  # why\n    return "x  y"\n'


@pytest.mark.parametrize("variant", [
    PY.replace("    ", "  "),                                            # re-indent
    PY.replace("\n", "\r\n"),                                            # line endings
    PY.replace("\n", "   \n"),                                           # trailing whitespace
    PY.replace("    return \"", "\n    return \""),                     # blank line
    PY.replace("call(a, b)", "call(\n            a,\n            b\n        )"),  # re-wrapped
    PY.replace("call(a, b)", "call( a ,b )"),                            # spacing
    textwrap.indent(PY, "    "),                                         # nested one level
])
def test_format_only_python_change_keeps_the_key(variant: str) -> None:
    c = _client()
    assert c.cache_key(_unit(variant)) == c.cache_key(_unit(PY))


@pytest.mark.parametrize("variant", [
    PY.replace("return call(a, b)", "return call(b, a)"),
    PY.replace('"x  y"', '"x y"'),                                       # string contents
    PY.replace("# why", "# TODO: unsafe"),                               # comments count
    PY.replace("        return call", "    return call"),                # dedent changes meaning
])
def test_real_python_change_gets_a_new_key(variant: str) -> None:
    c = _client()
    assert c.cache_key(_unit(variant)) != c.cache_key(_unit(PY))


def test_python_normalisation_is_pinned() -> None:
    """Cached reviews are keyed on this exact text: changing it re-reviews every unit."""
    from auditor.llm_cache import normalise_code

    assert normalise_code(PY, "python") == (
        'def f ( a , b ) : <nl> <indent> if a : <nl> <indent> return call ( a , b ) # why <nl> '
        '<dedent> return "x  y" <nl> <dedent>'
    )


def test_other_languages_ignore_whitespace_only() -> None:
    def ts(text: str) -> CodeUnit:
        return CodeUnit(id="t", repo="r", file_path="r/a.ts", symbol="a.ts", kind="file",
                        language="ts", start_line=1, end_line=3, raw_text=text)
    c = _client()
    js = "export function f(a) {\n  return a + 1;\n}\n"
    assert c.cache_key(ts(js)) == c.cache_key(ts("export function f(a)  {\n\n\treturn a + 1;  \n}"))
    assert c.cache_key(ts(js)) != c.cache_key(ts(js.replace("+ 1", "+ 2")))


def test_unparseable_python_falls_back_to_line_normalising() -> None:
    c = _client()
    broken = 'def f(:\n    x = """unterminated\n'
    assert c.cache_key(_unit(broken)) == c.cache_key(_unit(broken.replace("\n", "  \n")))


def test_reviews_under_the_old_key_are_reused_without_a_rescan(
        cache_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor.llm_cache import legacy_review_key

    c = _client()
    u = _unit()
    old = legacy_review_key(provider=c.provider, model=c.model, effort=c.effort,
                            instructions=c.instructions, unit=u)
    assert old != c.cache_key(u)
    written = time.time() - 10 * 86400
    c.cache.put(old, c.model, '[{"title": "old"}]')
    c.cache._conn.execute("UPDATE reviews SET created_at = ?", (written,))
    monkeypatch.setattr(c, "generate", lambda p, **kw: pytest.fail("should reuse the legacy review"))
    assert [f.title for f in c.analyze_code(u)] == ["old"]
    # Copied under the new key so it still expires when the legacy entry would have (each
    # key's TTL is jittered differently, so created_at is shifted by the difference).
    row = c.cache._conn.execute("SELECT created_at FROM reviews WHERE key = ?",
                                (c.cache_key(u),)).fetchone()
    assert row and row[0] + c.cache.ttl_for(c.cache_key(u)) == pytest.approx(
        written + c.cache.ttl_for(old))
    # The batch prefetch sees it as cached too.
    assert c.cache.has(c.cache_key(u), *c.legacy_cache_keys(u))


def test_a_legacy_copy_never_overwrites_a_fresh_put(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # pack-ai-code-auditor-a22b323a30: the copy kept the row with the later created_at, but the copy's is shifted by
    # old_ttl - new_ttl and can lie in the future, so a review put() stored meanwhile was replaced by the old one.
    c = ReviewCache(tmp_path / "c.db", ttl_days=60, ttl_jitter=0.5)
    key, old = next((f"k{i}", f"o{i}") for i in range(1000)
                    if c.ttl_for(f"o{i}") - c.ttl_for(f"k{i}") > 86400)  # the copy is shifted a day ahead
    c.put(old, "m", "legacy review")
    c._conn.execute("UPDATE reviews SET created_at = ? WHERE key = ?", (time.time() - 60, old))
    real_fresh = c._fresh

    def fresh(k: str):
        hit = real_fresh(k)
        if k == key and hit is None:
            c.put(key, "m", "new review")  # put() lands between the miss on key and the copy
        return hit

    monkeypatch.setattr(c, "_fresh", fresh)
    assert c.get(key, old) == "legacy review"
    monkeypatch.setattr(c, "_fresh", real_fresh)
    assert c.get(key) == "new review"


def test_the_nights_of_a_deal_are_kept_90_days_and_only_for_dealt_units(tmp_path, monkeypatch) -> None:
    import sqlite3
    import time

    cache = ReviewCache(tmp_path / "c.db")
    cache.add_deals([{"key": "k", "unit": "u", "repo": "r", "mix": "m", "model": "a", "effort": "low", "first": "a",
                      "reason": "", "opted_in": 1, "risky": 0, "chars": 9}])
    now = time.time()
    for days in (91, 89, 0):
        monkeypatch.setattr(time, "time", lambda d=days: now - d * 86400)
        cache.add_deal_nights({"k": ("reviewed", ""), "a review from before the mix": ("reviewed", "")})
    with sqlite3.connect(cache.path) as conn:
        rows = conn.execute("SELECT key, at FROM deal_nights ORDER BY at").fetchall()
    assert rows == [("k", now - 89 * 86400), ("k", now)]
    with pytest.raises(ValueError, match="unknown deal state"):
        cache.add_deal_nights({"k": ("lost", "")})


def test_unit_key_anchors_relative_file_path_to_root_regardless_of_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from auditor.llm_cache import unit_key

    root = tmp_path / "checkout"
    cwd_a = tmp_path / "cwd_a"
    cwd_b = tmp_path / "cwd_b"
    root.mkdir()
    cwd_a.mkdir()
    cwd_b.mkdir()

    rel_unit = CodeUnit(
        id="u1", repo="demo", file_path="pkg/mod.py", symbol="fn",
        kind="function", language="python", start_line=1, end_line=2, raw_text="def fn():\n    return 1\n",
    )
    abs_unit = CodeUnit(
        id="u1", repo="demo", file_path=str(root / "pkg" / "mod.py"), symbol="fn",
        kind="function", language="python", start_line=1, end_line=2, raw_text="def fn():\n    return 1\n",
    )
    prefixed_rel_unit = CodeUnit(
        id="u1", repo="demo", file_path="checkout/pkg/mod.py", symbol="fn",
        kind="function", language="python", start_line=1, end_line=2, raw_text="def fn():\n    return 1\n",
    )

    monkeypatch.chdir(cwd_a)
    key_a = unit_key(rel_unit, root)
    rel_root_a = unit_key(rel_unit, Path("checkout"))
    prefixed_a = unit_key(prefixed_rel_unit, Path("checkout"))

    monkeypatch.chdir(cwd_b)
    key_b = unit_key(rel_unit, root)
    rel_root_b = unit_key(rel_unit, Path("checkout"))
    prefixed_b = unit_key(prefixed_rel_unit, Path("checkout"))

    expected = unit_key(abs_unit, root)
    assert key_a == key_b == expected
    assert rel_root_a == rel_root_b == expected
    assert prefixed_a == prefixed_b == expected


def test_unit_key_absolute_file_path_is_independent_of_checkout_and_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An absolute file_path must not put the checkout or the process cwd into the deal id.

    scan_repo records absolute paths (resolve_scan_root). unit_key is what a mix deals on.
    A path from another checkout, or a relative root, used to go through os.path.relpath and
    embed a '../' chain of this host — a different key per checkout, and per cwd when root
    is relative. The relative-path branch already counts from the repo; the absolute branch
    has to agree.
    """
    from auditor.llm_cache import unit_key

    text = "def fn():\n    return 1\n"

    def make(path: str) -> CodeUnit:
        return CodeUnit(
            id="u1", repo="demo", file_path=path, symbol="fn",
            kind="function", language="python", start_line=1, end_line=2, raw_text=text,
        )

    here = tmp_path / "demo"
    rel = make("pkg/mod.py")
    stable = unit_key(rel, here)
    recorded = "/old/mirrors/demo/pkg/mod.py"

    assert unit_key(make(str(here / "pkg" / "mod.py")), here) == stable
    assert unit_key(make(recorded), here) == stable
    assert unit_key(make(recorded), "/new/mirrors/demo") == stable
    # '..' under the root still counts from the root, not from the host.
    assert unit_key(make(str(here / "x" / ".." / "pkg" / "mod.py")), here) == stable

    shallow, deep = tmp_path / "cwd", tmp_path / "cwd" / "deep" / "down"
    shallow.mkdir()
    deep.mkdir(parents=True)
    monkeypatch.chdir(shallow)
    from_shallow = unit_key(make(recorded), Path("demo"))
    other_root = unit_key(make(recorded), Path("not-a-checkout"))
    monkeypatch.chdir(deep)
    from_deep = unit_key(make(recorded), Path("demo"))
    other_root_deep = unit_key(make(recorded), Path("not-a-checkout"))
    assert from_shallow == from_deep == stable
    assert other_root == other_root_deep == stable

    # Relative root names the checkout directory, not the repo: strip that prefix, same as the
    # relative-path branch, rather than a cwd-resolved '../' chain.
    checkout_abs = make(str(tmp_path / "checkout" / "pkg" / "mod.py"))
    monkeypatch.chdir(shallow)
    assert unit_key(checkout_abs, Path("checkout")) == unit_key(rel, Path("checkout")) == stable
    monkeypatch.chdir(deep)
    assert unit_key(checkout_abs, Path("checkout")) == stable

