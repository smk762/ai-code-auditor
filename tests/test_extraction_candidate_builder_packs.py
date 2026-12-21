from __future__ import annotations

import sys

import pytest

from auditor.contracts import CodeUnit
from patterns import extraction_candidate_builder as ecb


def _unit(uid: str, repo: str, text: str) -> CodeUnit:
    return CodeUnit(id=uid, repo=repo, file_path=f"{repo}/m.py", symbol=uid, kind="function",
                    language="python", start_line=1, end_line=3, raw_text=text)


def test_indented_method_gets_a_fingerprint() -> None:
    method = "    def fetch(self, url):\n        return self.session.get(url)\n"
    assert ecb._normalized_ast_repr(_unit("a", "r1", method)) != ""
    assert ecb._extract_signature(method, "python") == {"kind": "function", "args": 2, "raises": 0}


def test_lsh_miss_on_a_large_corpus_skips_the_all_pairs_fallback(monkeypatch: pytest.MonkeyPatch, set_limits) -> None:
    units = [
        _unit("a", "r1", "def alpha(x):\n    return x + 1\n"),
        _unit("b", "r2", "def beta(items, key):\n    return sorted(items, key=key)\n"),
        _unit("c", "r3", "def gamma():\n    raise RuntimeError('nope')\n"),
    ]
    monkeypatch.setattr(ecb, "_candidate_pairs_from_buckets", lambda buckets: set())
    set_limits({"dedupe.min_statements": 1})  # these one-line fixtures aren't about wrappers
    calls: list[int] = []
    real = ecb._all_cross_repo_pairs
    monkeypatch.setattr(ecb, "_all_cross_repo_pairs", lambda us: calls.append(len(us)) or real(us))

    set_limits({"dedupe.fallback_max": 2})
    assert ecb.detect_duplicate_clusters(units) == []
    assert calls == []

    set_limits({"dedupe.fallback_max": 50})  # small corpus: exhaustive check is cheap
    ecb.detect_duplicate_clusters(units)
    assert calls == [3]


def test_same_repo_lsh_pairs_still_fall_back_to_cross_repo_pairs(monkeypatch: pytest.MonkeyPatch, set_limits) -> None:
    """LSH hits that are all inside one repo must not skip the cross-repo fallback."""
    src = "def fetch(url, timeout):\n    return session.get(url, timeout=timeout)\n"
    units = [_unit("a", "r1", src), _unit("a2", "r1", src), _unit("b", "r2", src)]
    monkeypatch.setattr(ecb, "_candidate_pairs_from_buckets", lambda buckets: {("a", "a2")})
    set_limits({"dedupe.min_statements": 1, "dedupe.fallback_max": 50})
    clusters = ecb.detect_duplicate_clusters(units)
    assert clusters and set(clusters[0]["repos"]) == {"r1", "r2"}


# ── parse failures, signatures, churn and domains ───────────────────────────

# built at runtime, so pytest parsing this file to report a failure never trips the patched parser
DEEP = "_".join(["too", "deep", "marker"])


def _parse_raising(monkeypatch: pytest.MonkeyPatch, marker: str, exc: Exception) -> None:
    """ast.parse raises *exc* for sources containing *marker* (others, e.g. pytest's own, parse normally)."""
    real = ecb.ast.parse

    def parse(source, *a, **k):
        if isinstance(source, str) and marker in source:
            raise exc
        return real(source, *a, **k)
    monkeypatch.setattr(ecb.ast, "parse", parse)


def test_parse_value_error_skips_the_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Python < 3.12 raises ValueError (not SyntaxError) for NUL bytes in source
    _parse_raising(monkeypatch, "\x00", ValueError("source code string cannot contain null bytes"))
    assert ecb._normalized_ast_repr(_unit("a", "r1", "def f(a, b):\n    return a\x00\n")) == ""
    sig = ecb._extract_signature("def f(a, b):\n    return a\x00\n", "python")
    assert sig == {"kind": "function", "args": 1, "raises": 0}  # the heuristic fallback


def test_deeply_nested_unit_has_no_fingerprint_instead_of_crashing(monkeypatch: pytest.MonkeyPatch) -> None:
    _parse_raising(monkeypatch, DEEP, RecursionError("maximum recursion depth exceeded"))
    src = "def " + DEEP + "():\n    return a.b.c\n"
    assert ecb._normalized_ast_repr(_unit("a", "r1", src)) == ""
    assert ecb._extract_signature(src, "python")["kind"] == "function"


def test_recursion_in_the_canonicaliser_skips_the_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    real = ecb.ast.dump

    def dump(node, *a, **k):
        if any(isinstance(n, ecb.ast.FunctionDef) and n.name == DEEP for n in ecb.ast.walk(node)):
            raise RecursionError("maximum recursion depth exceeded")
        return real(node, *a, **k)
    monkeypatch.setattr(ecb.ast, "dump", dump)
    assert ecb._normalized_ast_repr(_unit("a", "r1", "def " + DEEP + "():\n    return 1\n")) == ""


def test_positional_only_parameters_are_counted() -> None:
    assert ecb._extract_signature("def f(a, b, /, c, *, d):\n    pass\n", "python")["args"] == 4


def test_async_methods_are_counted() -> None:
    cls = "class C:\n    def a(self): pass\n    async def b(self): pass\n    async def c(self): pass\n"
    assert ecb._extract_signature(cls, "python") == {"kind": "class", "args": 3, "raises": 0}


def test_churn_counts_each_file_once(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "r1"
    root.mkdir()
    for name in ("a.py", "b.py"):
        (root / name).write_text("x = 1\n")
    units = [CodeUnit(id=f"u{i}", repo="r1", file_path=str(root / f), symbol=f"s{i}", kind="function",
                      language="python", start_line=1, end_line=2, raw_text="pass")
             for i, f in enumerate(["a.py", "a.py", "a.py", "b.py"])]
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(ecb, "_count_git_changes", lambda root_, rel, since: calls.append((rel, since)) or 5)
    monkeypatch.setattr(ecb, "_git_contributors", lambda root_, rel, since: {"alice"})
    out = ecb.collect_git_metrics({"units": units}, {"r1": str(root)})
    assert out == {"churn_30d": 10, "churn_90d": 10, "contributors": 1}
    assert sorted(calls) == [("a.py", "30 days"), ("a.py", "90 days"), ("b.py", "30 days"), ("b.py", "90 days")]


@pytest.mark.parametrize("symbol,domain", [
    ("tokenizer", "shared-logic"), ("count_tokens", "shared-logic"), ("author", "shared-logic"),
    ("catalog", "shared-logic"), ("dialog", "shared-logic"), ("topology", "shared-logic"),
    ("exploratory", "shared-logic"), ("fetch_url", "shared-logic"),
    ("login", "authentication"), ("verify_key", "authentication"), ("access_token", "authentication"),
    ("auth_middleware", "authentication"), ("rate_limit", "rate_limiting"), ("RateLimiter", "rate_limiting"),
    ("run_status", "orchestration"), ("observe_job", "orchestration"), ("lora_loader", "model_management"),
    ("with_retry", "resilience"), ("get_logger", "observability"), ("cache_get", "caching"),
    ("http_get", "networking"),
])
def test_domain_is_inferred_from_whole_tokens(symbol: str, domain: str) -> None:
    assert ecb._infer_domain(symbol) == domain


def test_a_one_line_wrapper_is_never_an_extraction_candidate() -> None:
    """#346 (ext-shar-033): each repo's `version` command prints its own package's version; nothing to share."""
    wrappers = [_unit(f"v{i}", f"r{i}", f'@app.command()\ndef version():\n    """Print the version."""\n'
                                       f'    typer.echo(pkg{i}.__version__)\n') for i in range(3)]
    assert all(ecb._is_trivial_wrapper(u, 2) for u in wrappers)
    assert ecb.detect_duplicate_clusters(wrappers) == []
    # a single long statement is still logic, and so is anything with two statements
    long_one = _unit("l", "r1", "def pick(rows):\n    return [r for r in rows\n            if r.ok\n            and r.score > 3]\n")
    two = _unit("t", "r2", "def norm(x):\n    x = x.strip()\n    return x.lower()\n")
    assert not ecb._is_trivial_wrapper(long_one, 2) and not ecb._is_trivial_wrapper(two, 2)
    assert not ecb._is_trivial_wrapper(_unit("k", "r3", "class A:\n    pass\n"), 2)


def test_lsh_buckets_keyed_by_band_and_chunk_do_not_collide_on_hash() -> None:
    m = sys.hash_info.modulus
    chunk_a = (1, 2)
    chunk_b = (1 + m, 2)
    assert chunk_a != chunk_b
    assert hash(chunk_a) == hash(chunk_b)

    signatures = {
        "u1": [1, 2, 3, 4],
        "u2": [1 + m, 2, 5, 6],
        "u3": [1, 2, 7, 8],
        "u4": [9, 10, 1, 2],
    }
    buckets = ecb._lsh_buckets(signatures, bands=2, rows=2)

    assert buckets[(0, chunk_a)] == ["u1", "u3"]
    assert buckets[(0, chunk_b)] == ["u2"]
    assert buckets[(1, chunk_a)] == ["u4"]
    assert ecb._candidate_pairs_from_buckets(buckets) == {("u1", "u3")}


def test_git_metric_helpers_pass_a_subprocess_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-4bc832bea5: _count_git_changes and _git_contributors must bound git calls."""
    import subprocess

    seen: list[float | None] = []

    def fake_run(cmd, **kw):
        seen.append(kw.get("timeout"))
        if kw.get("timeout") is None:
            raise AssertionError("subprocess.run called without timeout")
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(ecb.subprocess, "run", fake_run)
    assert ecb._count_git_changes(".", "a.py", "30 days") == 0
    assert ecb._git_contributors(".", "a.py", "90 days") == set()
    assert len(seen) == 2 and all(t is not None and t > 0 for t in seen)
