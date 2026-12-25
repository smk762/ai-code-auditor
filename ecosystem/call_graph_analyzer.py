"""
Inter-service call graph analyzer.

Scans Python source files for outbound HTTP client calls (httpx, requests,
aiohttp) and infers which target service is being called by looking for
service URL env-var fragments in:
  - the URL argument passed directly to the HTTP call
  - variables assigned from those env vars and then used as the URL

Detected edges are validated against ``call_graph_rules.allowed_calls`` from
``config/architecture_rules.yaml``.  Any edge not in the allowed list is
returned as a HIGH-severity ``RuleViolation``.

Edges are deduplicated: one violation per (from_repo, to_service) pair, with
all evidence files listed.
"""
from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path

from auditor.contracts import ObservedCallEdge, RuleViolation

HTTP_CLIENT_MODULES = frozenset({"httpx", "requests", "aiohttp", "urllib"})
HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "request", "send", "head", "options"})


def analyze_call_graph(
    repo_files: dict[str, list[Path]],
    call_graph_rules: dict,
    service_roles: list[dict] | None = None,
) -> list[ObservedCallEdge]:
    """
    Return every inter-service HTTP edge detected in source, classified against
    ``call_graph_rules.allowed_calls``.

    Each ``(from_repo, to_service)`` pair appears once with merged evidence.
    Edges from wildcard senders (``to: "*"``), explicit allowed pairs, and calls to an open target
    (``from: "*"``: any repo may call it, except a ``library`` in *service_roles*, which calls nothing)
    are flagged ``allowed=True``; all others are ``allowed=False``.
    """
    env_to_service: dict[str, str] = {
        item["env_fragment"].upper(): item["service"]
        for item in call_graph_rules.get("service_url_env_vars", [])
        if "env_fragment" in item and "service" in item
    }
    allowed_calls_raw = call_graph_rules.get("allowed_calls", [])
    allowed_set: set[tuple[str, str]] = {
        (item["from"], item["to"])
        for item in allowed_calls_raw
        if "from" in item and "to" in item and item["to"] != "*"
    }
    wildcard_senders: set[str] = {
        item["from"] for item in allowed_calls_raw if "from" in item and item.get("to") == "*"
    }
    open_targets: dict[str, str | None] = {
        item["to"]: item.get("exclude-role") for item in allowed_calls_raw if item.get("from") == "*" and item.get("to") not in (None, "*")
    }
    libraries = {str(r.get("name")) for r in service_roles or [] if r.get("role") == "library"}
    service_role_map = {str(r.get("name")): str(r.get("role")) for r in service_roles or [] if r.get("name") and r.get("role")}

    if not env_to_service:
        return []

    evidence_map: dict[tuple[str, str], list[str]] = defaultdict(list)

    for repo_name, files in repo_files.items():
        for file_path in files:
            if file_path.suffix != ".py":
                continue
            try:
                source = file_path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue

            edges = _find_service_calls(source, file_path, repo_name, env_to_service)
            for edge in edges:
                key = (repo_name, edge["to_service"])
                evidence_map[key].append(
                    f"{file_path.name}:{edge['line']} ({edge['evidence']})"
                )

    observed: list[ObservedCallEdge] = []
    for (from_repo, to_service), evidence_items in sorted(evidence_map.items()):
        exclude_role = open_targets.get(to_service) if to_service in open_targets else None
        sender_role = service_role_map.get(from_repo)
        is_open_allowed = (
            to_service in open_targets
            and from_repo not in libraries
            and (not exclude_role or sender_role != exclude_role)
        )
        is_allowed = (from_repo in wildcard_senders or (from_repo, to_service) in allowed_set
                      or is_open_allowed)
        observed.append(
            ObservedCallEdge(
                from_repo=from_repo,
                to_service=to_service,
                allowed=is_allowed,
                evidence=evidence_items,
            )
        )
    return observed


def violations_from_edges(edges: list[ObservedCallEdge]) -> list[RuleViolation]:
    """Convert disallowed observed edges to ``RuleViolation`` records."""
    violations: list[RuleViolation] = []
    for edge in edges:
        if edge.allowed:
            continue
        violations.append(
            RuleViolation(
                rule_name="call_graph_violation",
                violating_path=f"{edge.from_repo} → {edge.to_service}",
                entities=[edge.from_repo, edge.to_service],
                evidence=(
                    f"Unauthorised direct call from '{edge.from_repo}' to '{edge.to_service}'. "
                    f"Locations: {'; '.join(edge.evidence[:5])}"
                    + (" (and more)" if len(edge.evidence) > 5 else "")
                ),
                severity="HIGH",
            )
        )
    return violations


def detect_call_graph_violations(
    repo_files: dict[str, list[Path]],
    call_graph_rules: dict,
) -> list[RuleViolation]:
    """
    Return violations for inter-service HTTP calls not in the allowed list.

    Args:
        repo_files: mapping of repo_name → list of source file paths
        call_graph_rules: the ``call_graph_rules`` block from architecture_rules.yaml
    """
    return violations_from_edges(analyze_call_graph(repo_files, call_graph_rules))


# ---------------------------------------------------------------------------
# Internal AST scanning helpers
# ---------------------------------------------------------------------------


def _find_service_calls(
    source: str,
    file_path: Path,
    repo_name: str,
    env_to_service: dict[str, str],
) -> list[dict]:
    """
    Return call-edge dicts for any HTTP client call whose URL references a
    recognised service URL env var fragment.
    """
    try:
        tree = ast.parse(source, filename=str(file_path))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        # NUL bytes (ValueError before 3.12) or pathologically nested generated
        # code (RecursionError, or MemoryError "parser stack overflowed") skip
        # this file like a syntax error instead of aborting the whole scan.
        return []

    # Pass 1: collect variable names that were assigned from a service env var.
    # e.g. gothmog_url = os.getenv("GOTHMOG_URL")  →  {"GOTHMOG_URL": "gothmog", ...}
    service_var_names: dict[str, str] = {}  # upper(var_name) → service
    # Annotated assignments (gothmog_url: str = os.getenv(...)) count too.
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        try:
            rhs = ast.unparse(node.value).upper()
        except Exception:  # noqa: BLE001, S112 — an expression unparse can't render names no env var to match
            continue
        for frag, svc in env_to_service.items():
            if frag in rhs:
                for target in targets:
                    if isinstance(target, ast.Name):
                        service_var_names[target.id.upper()] = svc
                break

    # Pass 2: find HTTP client method calls and check URL argument.
    results: list[dict] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue

        func = node.func
        if not isinstance(func, ast.Attribute):
            continue

        method = func.attr.lower()
        if method not in HTTP_METHODS:
            continue

        # Only interested in direct httpx.post / requests.get style calls.
        # (Not self.client.get — that requires flow analysis.)
        caller = func.value
        if not isinstance(caller, ast.Name):
            continue
        if caller.id.lower() not in HTTP_CLIENT_MODULES:
            continue

        url_node = _url_arg(node, method)
        if url_node is None:
            continue

        svc = _service_from_url_node(url_node, env_to_service, service_var_names)
        if svc:
            results.append(
                {
                    "to_service": svc,
                    "line": node.lineno,
                    "evidence": f"{caller.id}.{method}()",
                }
            )

    return results


def _url_arg(call: ast.Call, method: str = "") -> ast.expr | None:
    """The URL argument of an HTTP client call node: the first positional argument, or the second for
    ``request(method, url)``, else the ``url`` keyword. None when that position is ``*args`` (not a URL)."""
    pos = 1 if method == "request" else 0  # requests/httpx.request take the verb first
    if len(call.args) > pos:
        if any(isinstance(a, ast.Starred) for a in call.args[: pos + 1]):
            return None  # *args: no telling which value is the URL
        return call.args[pos]
    for kw in call.keywords:
        if kw.arg == "url":
            return kw.value
    return None


def _service_from_url_node(
    url_node: ast.expr,
    env_to_service: dict[str, str],
    service_var_names: dict[str, str],
) -> str | None:
    """
    Return the target service name if the URL node references a known service,
    or None if it can't be determined.
    """
    # Case 1: URL is a variable name previously assigned from a service env var.
    if isinstance(url_node, ast.Name):
        return service_var_names.get(url_node.id.upper())

    # Case 2: URL is an expression we can unparse and search for fragments.
    try:
        url_repr = ast.unparse(url_node).upper()
    except Exception:  # noqa: BLE001, S110 — an expression unparse can't render names no service
        return None

    for frag, svc in env_to_service.items():
        if frag in url_repr:
            return svc

    return None
