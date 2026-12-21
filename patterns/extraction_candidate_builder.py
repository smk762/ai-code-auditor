from __future__ import annotations

import ast
from collections import defaultdict
import hashlib
from pathlib import Path
import re
import subprocess
import textwrap
from typing import Iterable

from auditor import limits
from auditor.contracts import CodeUnit


# ast.parse raises ValueError for NUL bytes before Python 3.12, and RecursionError/MemoryError
# on pathologically nested input; any of these must skip one unit, not abort the whole pass
_PARSE_ERRORS = (SyntaxError, ValueError, RecursionError, MemoryError)


def detect_duplicate_clusters(units: list[CodeUnit]) -> list[dict]:
    ast_min = limits.number("dedupe.ast_min")
    embed_min = limits.number("dedupe.embed_min")
    sig_min = limits.number("dedupe.sig_min")
    lsh_bands = limits.count("dedupe.lsh_bands")
    lsh_rows = limits.count("dedupe.lsh_rows")

    min_statements = limits.count("dedupe.min_statements")
    candidates = [u for u in units if u.kind in {"function", "class"} and u.raw_text.strip()
                  and not _is_trivial_wrapper(u, min_statements)]
    if len(candidates) < 2:
        return []

    # Stage 1: LSH prefilter over token shingles.
    signatures = {u.id: _minhash_signature(_shingles(_tokenize(u.raw_text), 3)) for u in candidates}
    buckets = _lsh_buckets(signatures, bands=max(1, lsh_bands), rows=max(1, lsh_rows))
    by_id = {u.id: u for u in candidates}
    # Same-repo pairs are discarded in stage 2. If they are the only LSH hits, the
    # cross-repo fallback must still run, or a duplicate LSH never bucketed is missed.
    pair_ids = [(a, b) for a, b in _candidate_pairs_from_buckets(buckets)
                if (left := by_id.get(a)) and (right := by_id.get(b)) and left.repo != right.repo]
    if not pair_ids:
        # No cross-repo LSH hit. Only a small corpus is worth an exhaustive check,
        # since Stage 2 on all pairs is quadratic in the expensive part.
        if len(candidates) > limits.count("dedupe.fallback_max"):
            return []
        pair_ids = _all_cross_repo_pairs(candidates)

    # Stage 2: AST + embedding + signature compatibility filtering.
    adjacency: dict[str, set[str]] = defaultdict(set)
    for left_id, right_id in pair_ids:
        left = by_id.get(left_id)
        right = by_id.get(right_id)
        if left is None or right is None or left.repo == right.repo:
            continue
        ast_sim = _ast_similarity(left, right)
        embed_sim = _embedding_similarity(left, right)
        sig_sim = _signature_compatibility(left, right)
        if ast_sim >= ast_min and embed_sim >= embed_min and sig_sim >= sig_min:
            adjacency[left_id].add(right_id)
            adjacency[right_id].add(left_id)

    components = _connected_components(adjacency)
    clusters: list[dict] = []
    for comp in components:
        grouped = [by_id[node_id] for node_id in comp if node_id in by_id]
        repos = sorted({u.repo for u in grouped})
        if len(repos) < 2 or len(grouped) < 2:
            continue
        symbol = _dominant_symbol(grouped)
        signals = _cluster_similarity_signals(grouped)
        clusters.append(
            {
                "cluster_id": f"cluster-{symbol}-{hashlib.sha1(''.join(sorted(comp)).encode('utf-8')).hexdigest()[:8]}",
                "domain": _infer_domain(symbol),
                "symbol": symbol,
                "units": grouped,
                "repos": repos,
                "signals": signals,
            }
        )
    return clusters


def _is_trivial_wrapper(unit: CodeUnit, min_statements: int) -> bool:
    """A Python function whose body (after its docstring) is fewer than *min_statements* statements on at most two
    lines:
    a one-line CLI command or accessor such as ``def version(): print(__version__)``. Every repo has its
    own, each bound to its own package, so there is no logic to share, and extracting one would make the
    shared library take on the wrappers' framework (#346: ext-shar-033). Classes and unparseable text are
    never trivial."""
    if unit.language != "python" or unit.kind != "function":
        return False
    try:
        tree = ast.parse(textwrap.dedent(unit.raw_text))
    except (SyntaxError, ValueError):
        return False
    fn = next((n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))), None)
    if fn is None:
        return False
    body = fn.body
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]
    if len(body) >= min_statements:
        return False
    # one long statement (a big comprehension, a multi-line call) can still be real logic
    span = max((getattr(n, "end_lineno", n.lineno) or n.lineno) for n in body) - body[0].lineno + 1 if body else 0
    return span <= 2


def _dominant_symbol(grouped: list[CodeUnit]) -> str:
    by_symbol: dict[str, int] = defaultdict(int)
    for unit in grouped:
        by_symbol[unit.symbol.lower()] += 1
    ranked = sorted(by_symbol.items(), key=lambda item: item[1], reverse=True)
    return ranked[0][0] if ranked else "shared-logic"


def collect_git_metrics(cluster: dict, repo_roots: dict[str, str]) -> dict:
    units = cluster.get("units", [])
    if not units:
        return {"churn_30d": 0, "churn_90d": 0, "contributors": 0}

    changes_30 = 0
    changes_90 = 0
    contributors: set[str] = set()
    # a file's commits count once, however many of the cluster's units it holds
    files: dict[tuple[str, str], None] = {}
    for unit in units[:20]:
        repo_root = repo_roots.get(unit.repo)
        if not repo_root:
            continue
        rel_path = _relative_to_repo(unit.file_path, repo_root)
        if rel_path:
            files[(repo_root, rel_path)] = None
    for repo_root, rel_path in files:
        changes_30 += _count_git_changes(repo_root, rel_path, "30 days")
        changes_90 += _count_git_changes(repo_root, rel_path, "90 days")
        contributors |= _git_contributors(repo_root, rel_path, "90 days")

    return {
        "churn_30d": changes_30,
        "churn_90d": changes_90,
        "contributors": len(contributors),
    }


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[A-Za-z_]\w+|\d+|==|!=|<=|>=|[-+*/%(){}\[\].,:]", text.lower())


def _shingles(tokens: list[str], size: int) -> set[str]:
    if len(tokens) < size:
        return {" ".join(tokens)} if tokens else set()
    return {" ".join(tokens[i : i + size]) for i in range(0, len(tokens) - size + 1)}


def _stable_hash(seed: int, token: str) -> int:
    digest = hashlib.sha1(f"{seed}:{token}".encode("utf-8")).hexdigest()
    return int(digest[:16], 16)


def _minhash_signature(shingles: set[str], num_hashes: int = 64) -> list[int]:
    if not shingles:
        return [0] * num_hashes
    sig = []
    for seed in range(num_hashes):
        sig.append(min(_stable_hash(seed, sh) for sh in shingles))
    return sig


def _lsh_buckets(
    signatures: dict[str, list[int]], bands: int = 8, rows: int = 8
) -> dict[tuple[int, tuple[int, ...]], list[str]]:
    buckets: dict[tuple[int, tuple[int, ...]], list[str]] = defaultdict(list)
    for unit_id, sig in signatures.items():
        for band in range(bands):
            start = band * rows
            end = start + rows
            chunk = tuple(sig[start:end])
            buckets[(band, chunk)].append(unit_id)
    return buckets


def _candidate_pairs_from_buckets(
    buckets: dict[tuple[int, tuple[int, ...]], list[str]],
) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for unit_ids in buckets.values():
        if len(unit_ids) < 2:
            continue
        unique = sorted(set(unit_ids))
        for i in range(len(unique)):
            for j in range(i + 1, len(unique)):
                pairs.add((unique[i], unique[j]))
    return pairs


def _all_cross_repo_pairs(units: list[CodeUnit]) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    ordered = sorted(units, key=lambda u: u.id)
    for i in range(len(ordered)):
        for j in range(i + 1, len(ordered)):
            if ordered[i].repo == ordered[j].repo:
                continue
            pairs.add((ordered[i].id, ordered[j].id))
    return pairs


def _connected_components(adjacency: dict[str, set[str]]) -> list[list[str]]:
    seen: set[str] = set()
    components: list[list[str]] = []
    for start in adjacency:
        if start in seen:
            continue
        stack = [start]
        comp: list[str] = []
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            comp.append(node)
            stack.extend(adjacency.get(node, set()) - seen)
        if comp:
            components.append(comp)
    return components


def _ast_similarity(left: CodeUnit, right: CodeUnit) -> float:
    left_repr = _normalized_ast_repr(left)
    right_repr = _normalized_ast_repr(right)
    if not left_repr or not right_repr:
        return _token_jaccard(left.raw_text, right.raw_text)
    return _token_jaccard(left_repr, right_repr)


def _normalized_ast_repr(unit: CodeUnit) -> str:
    if unit.language != "python":
        return ""
    try:
        # Methods and nested functions keep their indentation; dedent so they parse.
        tree = ast.parse(textwrap.dedent(unit.raw_text), filename=unit.file_path)
    except _PARSE_ERRORS:
        return ""

    class Canonicalizer(ast.NodeTransformer):
        def visit_Name(self, node: ast.Name):
            return ast.copy_location(ast.Name(id="VAR", ctx=node.ctx), node)

        def visit_Constant(self, node: ast.Constant):
            return ast.copy_location(ast.Constant(value="CONST"), node)

        def visit_arg(self, node: ast.arg):
            return ast.copy_location(ast.arg(arg="ARG", annotation=None), node)

    try:
        normalized = Canonicalizer().visit(tree)
        ast.fix_missing_locations(normalized)
        return ast.dump(normalized, include_attributes=False)
    except (RecursionError, MemoryError):  # pathologically nested: no fingerprint for this unit
        return ""


def _embedding_similarity(left: CodeUnit, right: CodeUnit) -> float:
    left_vec = _hash_embedding_vec(left.raw_text, 64)
    right_vec = _hash_embedding_vec(right.raw_text, 64)
    dot = sum(a * b for a, b in zip(left_vec, right_vec, strict=True))  # both 64-dim
    left_norm = sum(a * a for a in left_vec) ** 0.5 or 1.0
    right_norm = sum(b * b for b in right_vec) ** 0.5 or 1.0
    return max(0.0, min(1.0, dot / (left_norm * right_norm)))


def _hash_embedding_vec(text: str, dim: int) -> list[float]:
    vec = [0.0] * dim
    tokens = _tokenize(text)
    if not tokens:
        return vec
    for token in tokens:
        idx = int(hashlib.sha1(token.encode("utf-8")).hexdigest()[:8], 16) % dim
        vec[idx] += 1.0
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]


def _signature_compatibility(left: CodeUnit, right: CodeUnit) -> float:
    left_sig = _extract_signature(left.raw_text, left.language)
    right_sig = _extract_signature(right.raw_text, right.language)
    if left_sig["kind"] != right_sig["kind"]:
        return 0.0
    args_sim = 1.0 - min(1.0, abs(left_sig["args"] - right_sig["args"]) / 6.0)
    raises_sim = 1.0 - min(1.0, abs(left_sig["raises"] - right_sig["raises"]) / 4.0)
    return max(0.0, min(1.0, 0.7 * args_sim + 0.3 * raises_sim))


def _extract_signature(text: str, language: str) -> dict:
    if language == "python":
        try:
            tree = ast.parse(textwrap.dedent(text), filename="<extract-signature>")
            node = tree.body[0] if tree.body else None
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                a = node.args
                arg_count = len(a.posonlyargs) + len(a.args) + len(a.kwonlyargs)
                raise_count = sum(1 for n in ast.walk(node) if isinstance(n, ast.Raise))
                return {"kind": "function", "args": arg_count, "raises": raise_count}
            if isinstance(node, ast.ClassDef):
                methods = [n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
                return {"kind": "class", "args": len(methods), "raises": 0}
        except _PARSE_ERRORS:  # malformed input falls through to the heuristic
            pass
    # fallback heuristic
    args = text.count(",")
    raises = len(re.findall(r"\braise\b|\bthrow\b", text))
    kind = "class" if "class " in text else "function"
    return {"kind": kind, "args": min(args, 20), "raises": min(raises, 10)}


def _token_jaccard(left: str, right: str) -> float:
    left_tokens = set(_tokenize(left))
    right_tokens = set(_tokenize(right))
    if not left_tokens or not right_tokens:
        return 0.0
    inter = len(left_tokens & right_tokens)
    union = len(left_tokens | right_tokens)
    return inter / union if union else 0.0


def _cluster_similarity_signals(units: list[CodeUnit]) -> dict[str, float]:
    ast_scores: list[float] = []
    embed_scores: list[float] = []
    sig_scores: list[float] = []
    for i in range(len(units)):
        for j in range(i + 1, len(units)):
            if units[i].repo == units[j].repo:
                continue
            ast_scores.append(_ast_similarity(units[i], units[j]))
            embed_scores.append(_embedding_similarity(units[i], units[j]))
            sig_scores.append(_signature_compatibility(units[i], units[j]))

    return {
        "ast_similarity_score": _avg(ast_scores),
        "embedding_similarity_score": _avg(embed_scores),
        "signature_compatibility_score": _avg(sig_scores),
        "similarity_score": _avg(ast_scores + embed_scores + sig_scores),
    }


def _avg(values: Iterable[float]) -> float:
    vals = list(values)
    if not vals:
        return 0.0
    return sum(vals) / len(vals)


_GIT_TIMEOUT_S = 30


def _count_git_changes(repo_root: str, file_path: str, since: str, *, timeout: float = _GIT_TIMEOUT_S) -> int:
    cmd = ["git", "-C", repo_root, "log", f"--since={since}", "--pretty=format:%H", "--", file_path]
    try:
        result = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", check=False,
                                timeout=timeout)
    except subprocess.TimeoutExpired:
        return 0
    if result.returncode != 0:
        return 0
    return len([line for line in result.stdout.splitlines() if line.strip()])


def _git_contributors(repo_root: str, file_path: str, since: str, *, timeout: float = _GIT_TIMEOUT_S) -> set[str]:
    cmd = ["git", "-C", repo_root, "log", f"--since={since}", "--pretty=format:%an", "--", file_path]
    try:
        result = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", check=False,
                                timeout=timeout)
    except subprocess.TimeoutExpired:
        return set()
    if result.returncode != 0:
        return set()
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def _relative_to_repo(file_path: str, repo_root: str) -> str:
    try:
        return str(Path(file_path).resolve().relative_to(Path(repo_root).resolve()))
    except ValueError:
        return ""


# Domains are matched on whole tokens of the symbol (split on "_", ".", "-" and camelCase), so "log"
# no longer matches "catalog" or "login", "auth" no longer matches "author", and "token" alone
# (count_tokens, tokenizer) is not authentication. Phrases (consecutive tokens) are checked first.
_DOMAIN_PHRASES = (
    # authentication / access control
    ("verify key", "authentication"), ("check key", "authentication"), ("api key", "authentication"),
    ("access token", "authentication"), ("refresh token", "authentication"), ("verify token", "authentication"),
    ("auth token", "authentication"), ("bearer token", "authentication"),
    # rate limiting
    ("rate limit", "rate_limiting"), ("rate limiter", "rate_limiting"), ("rate limiting", "rate_limiting"),
    # orchestration / job lifecycle
    ("run status", "orchestration"), ("job status", "orchestration"), ("observe job", "orchestration"),
    ("task status", "orchestration"),
    # model / adapter management
    ("hf kind", "model_management"), ("hf checkpoint", "model_management"),
)
_DOMAIN_WORDS = (  # any one of these tokens
    ("auth authn authz authenticate authenticated authentication authorize authorized authorization oauth "
     "jwt login logout password credentials", "authentication"),
    ("ratelimit ratelimiter throttle throttled throttles throttling", "rate_limiting"),
    ("runstatus taskstatus jobstatus orchestrate orchestrates orchestrated orchestrator orchestration",
     "orchestration"),
    ("adapter adapters lora loras civitai checkpoint checkpoints sidecar sidecars", "model_management"),
    ("retry retries retrying retried backoff", "resilience"),
    ("log logs logger loggers logging logged metric metrics observe observer observability telemetry",
     "observability"),
    ("cache caches cached caching", "caching"),
    ("http https httpx", "networking"),
)
_DOMAIN_RULES: list[tuple[tuple[frozenset[str], ...], str]] = (
    [(tuple(frozenset({w}) for w in phrase.split()), domain) for phrase, domain in _DOMAIN_PHRASES]
    + [((frozenset(forms.split()),), domain) for forms, domain in _DOMAIN_WORDS]
)


def _symbol_tokens(symbol: str) -> list[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", symbol)
    return [t for t in re.split(r"[^a-z0-9]+", spaced.lower()) if t]


def _infer_domain(symbol: str) -> str:
    tokens = _symbol_tokens(symbol)
    for seq, domain in _DOMAIN_RULES:
        n = len(seq)
        if any(all(tokens[i + k] in seq[k] for k in range(n)) for i in range(len(tokens) - n + 1)):
            return domain
    return "shared-logic"
