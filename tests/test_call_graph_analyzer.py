"""Tests for the inter-service call-graph analyzer."""
from __future__ import annotations

from pathlib import Path

from ecosystem.call_graph_analyzer import (
    analyze_call_graph,
    detect_call_graph_violations,
    violations_from_edges,
)


_RULES = {
    "service_url_env_vars": [
        {"env_fragment": "GOTHMOG", "service": "gothmog"},
        {"env_fragment": "KIMINI", "service": "kimini-api"},
        {"env_fragment": "IMOGEN", "service": "imogen"},
    ],
    "allowed_calls": [
        {"from": "kimini-api", "to": "gothmog"},
        {"from": "kimini-api", "to": "imogen"},
        {"from": "sauron", "to": "*"},
    ],
}


def _write(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


def test_analyze_returns_allowed_and_violation_edges(tmp_path: Path) -> None:
    # kimini-api → gothmog (allowed)
    kimini = tmp_path / "kimini"
    kimini.mkdir()
    f1 = _write(
        kimini / "client.py",
        'import os, httpx\nGOTHMOG_URL = os.getenv("GOTHMOG_URL")\nhttpx.post(GOTHMOG_URL)\n',
    )

    # somnus → imogen (NOT allowed — direct worker bypass)
    somnus = tmp_path / "somnus"
    somnus.mkdir()
    f2 = _write(
        somnus / "proxy.py",
        'import os, requests\nIMOGEN_URL = os.getenv("IMOGEN_URL")\nrequests.get(IMOGEN_URL)\n',
    )

    edges = analyze_call_graph(
        repo_files={"kimini-api": [f1], "somnus": [f2]},
        call_graph_rules=_RULES,
    )

    by_pair = {(e.from_repo, e.to_service): e for e in edges}
    assert by_pair[("kimini-api", "gothmog")].allowed is True
    assert by_pair[("somnus", "imogen")].allowed is False
    assert any("client.py" in ev for ev in by_pair[("kimini-api", "gothmog")].evidence)


def test_analyze_classifies_wildcard_sender_as_allowed(tmp_path: Path) -> None:
    sauron = tmp_path / "sauron"
    sauron.mkdir()
    f = _write(
        sauron / "probe.py",
        'import os, httpx\nKIMINI_URL = os.getenv("KIMINI_URL")\nhttpx.get(KIMINI_URL)\n',
    )

    edges = analyze_call_graph(
        repo_files={"sauron": [f]},
        call_graph_rules=_RULES,
    )

    assert len(edges) == 1
    assert edges[0].from_repo == "sauron"
    assert edges[0].to_service == "kimini-api"
    assert edges[0].allowed is True


def test_violations_from_edges_skips_allowed(tmp_path: Path) -> None:
    somnus = tmp_path / "somnus"
    somnus.mkdir()
    bad = _write(
        somnus / "proxy.py",
        'import os, requests\nIMOGEN_URL = os.getenv("IMOGEN_URL")\nrequests.get(IMOGEN_URL)\n',
    )
    kimini = tmp_path / "kimini"
    kimini.mkdir()
    good = _write(
        kimini / "client.py",
        'import os, httpx\nGOTHMOG_URL = os.getenv("GOTHMOG_URL")\nhttpx.post(GOTHMOG_URL)\n',
    )

    edges = analyze_call_graph(
        repo_files={"somnus": [bad], "kimini-api": [good]},
        call_graph_rules=_RULES,
    )
    violations = violations_from_edges(edges)

    assert len(violations) == 1
    assert violations[0].entities == ["somnus", "imogen"]
    assert violations[0].rule_name == "call_graph_violation"


def test_detect_call_graph_violations_back_compat(tmp_path: Path) -> None:
    """Public legacy API still returns the same RuleViolation shape."""
    somnus = tmp_path / "somnus"
    somnus.mkdir()
    f = _write(
        somnus / "proxy.py",
        'import os, requests\nIMOGEN_URL = os.getenv("IMOGEN_URL")\nrequests.get(IMOGEN_URL)\n',
    )

    violations = detect_call_graph_violations(
        repo_files={"somnus": [f]},
        call_graph_rules=_RULES,
    )

    assert len(violations) == 1
    v = violations[0]
    assert v.rule_name == "call_graph_violation"
    assert v.entities == ["somnus", "imogen"]
    assert v.severity == "HIGH"
    assert "proxy.py" in v.evidence


def test_annotated_assignment_of_service_url_is_followed(tmp_path: Path) -> None:
    repo = tmp_path / "typed"
    repo.mkdir()
    f = _write(
        repo / "client.py",
        'import os, httpx\ngothmog_url: str = os.getenv("GOTHMOG_URL")\nhttpx.post(gothmog_url)\n',
    )
    edges = analyze_call_graph({"typed": [f]}, _RULES)
    assert [(e.from_repo, e.to_service) for e in edges] == [("typed", "gothmog")]


def test_wildcard_rule_without_from_is_skipped(tmp_path: Path) -> None:
    repo = tmp_path / "svc"
    repo.mkdir()
    f = _write(repo / "client.py", 'import os, httpx\nhttpx.get(os.getenv("GOTHMOG_URL"))\n')
    rules = {**_RULES, "allowed_calls": [*_RULES["allowed_calls"], {"to": "*"}]}
    edges = analyze_call_graph({"svc": [f]}, rules)
    assert [(e.to_service, e.allowed) for e in edges] == [("gothmog", False)]


def test_unparseable_file_is_skipped_not_fatal(tmp_path: Path) -> None:
    repo = tmp_path / "gen"
    repo.mkdir()
    # Too deeply nested for the parser: MemoryError / RecursionError, not SyntaxError.
    deep = _write(repo / "generated.py", "x = " + "-" * 200000 + "1\n")
    ok = _write(repo / "client.py", 'import os, httpx\nhttpx.get(os.getenv("GOTHMOG_URL"))\n')
    edges = analyze_call_graph({"gen": [deep, ok]}, _RULES)
    assert [(e.from_repo, e.to_service) for e in edges] == [("gen", "gothmog")]


def test_the_suite_config_sees_direct_calls_to_iris_and_atlas(tmp_path: Path) -> None:
    """A direct call built from the broker or atlas URL is an edge to check, not invisible (argus-atlas
    audit packs ARCH-ATLAS-002, ATLAS-INV-003): a lessee's call is allowed, an unlisted caller's is not,
    and atlas's own ATLAS_* settings are not calls to atlas."""
    import yaml

    config = Path(__file__).resolve().parent.parent / "config" / "architecture_rules.yaml"
    rules = yaml.safe_load(config.read_text(encoding="utf-8"))["call_graph_rules"]
    calls = {
        "argus-atlas": 'import os, httpx\nhttpx.post(os.environ["ARGUS_GPU_BROKER_URL"] + "/leases")\n'
        'httpx.get(os.environ["ATLAS_OVERPASS_URL"])\n',
        "argus-cull": 'import os, httpx\nhttpx.get(os.environ["IRIS_URL"] + "/health")\n'
        'httpx.get(os.environ["ATLAS_URL"] + "/jobs")\n',
    }
    files = {}
    for repo, body in calls.items():
        (tmp_path / repo).mkdir()
        files[repo] = [_write(tmp_path / repo / "client.py", body)]
    edges = {
        (e.from_repo, e.to_service): e.allowed for e in analyze_call_graph(files, rules)
    }
    assert edges == {
        ("argus-atlas", "argus-iris"): True,
        ("argus-cull", "argus-iris"): False,
        ("argus-cull", "argus-atlas"): False,
    }


def test_an_open_target_takes_calls_from_any_repo_but_a_library(tmp_path: Path) -> None:
    """#346: `from: "*"` used to be stored as the literal pair ("*", target), so it allowed nothing; and the
    shared library must call no service, so the open edge never covers it."""
    rules = {"service_url_env_vars": [{"env_fragment": "COMPOSER", "service": "composer"}],
             "allowed_calls": [{"from": "*", "to": "composer"}]}
    files = {}
    for repo in ("worker-a", "core-lib"):
        d = tmp_path / repo
        d.mkdir()
        files[repo] = [_write(d / "c.py", 'import os, httpx\nU = os.getenv("COMPOSER_URL")\nhttpx.get(U)\n')]
    roles = [{"name": "worker-a", "role": "worker"}, {"name": "core-lib", "role": "library"}]
    allowed = {e.from_repo: e.allowed for e in analyze_call_graph(files, rules, service_roles=roles)}
    assert allowed == {"worker-a": True, "core-lib": False}


def test_an_open_target_with_exclude_role_excludes_repos(tmp_path: Path) -> None:
    """Wildcard edge with exclude-role excludes repos matching that role."""
    rules = {"service_url_env_vars": [{"env_fragment": "COMPOSER", "service": "agent-composer"}],
             "allowed_calls": [{"from": "*", "to": "agent-composer", "exclude-role": "library"}]}
    files = {}
    for repo in ("argus-iris", "argus-cortex"):
        d = tmp_path / repo
        d.mkdir()
        files[repo] = [_write(d / "c.py", 'import os, httpx\nU = os.getenv("COMPOSER_URL")\nhttpx.get(U)\n')]
    roles = [{"name": "argus-iris", "role": "worker"}, {"name": "argus-cortex", "role": "library"}]
    allowed = {e.from_repo: e.allowed for e in analyze_call_graph(files, rules, service_roles=roles)}
    assert allowed == {"argus-iris": True, "argus-cortex": False}


def test_a_domain_rule_forbids_by_role_and_never_its_owner() -> None:
    from patterns.boundary_violation_detector import detect_boundary_violations

    roles = [{"name": "lib", "role": "library"}, {"name": "w", "role": "worker"}, {"name": "t", "role": "tooling"}]
    rule = [{"domain": "schema", "owner": "lib", "forbidden_in_roles": ["worker", "tooling", "library"]}]
    cluster = [{"domain": "schema", "symbol": "s", "repos": ["lib", "w", "t"], "units": []}]
    hit = detect_boundary_violations(cluster, rule, service_roles=roles)
    assert sorted(v.entities[0] for v in hit) == ["t", "w"]  # by role, and never the owner
    assert detect_boundary_violations(cluster, rule) == []  # no roles to resolve: nothing forbidden


def test_retina_detector_urls_map_to_retina_in_the_shipped_rules(tmp_path: Path) -> None:
    # pack-ai-code-auditor-2a0e26cd10: substring matching gave LENS_OCR_URL to argus-lens and the
    # curator/darkroom NudeNet URLs to the callers themselves, so their allowed retina calls read as violations
    import yaml

    shipped = Path(__file__).resolve().parents[1] / "config" / "architecture_rules.yaml"
    rules = yaml.safe_load(shipped.read_text(encoding="utf-8"))
    cases = {"argus-lens": "LENS_OCR_URL", "argus-curator": "ARGUS_CURATOR_NUDENET_URL",
             "argus-darkroom": "ARGUS_DARKROOM_NUDENET_URL", "argus-proof": "PROOF_NUDENET_URL"}
    files = {}
    for repo, var in cases.items():
        d = tmp_path / repo
        d.mkdir()
        files[repo] = [_write(d / "c.py", f'import os, httpx\nU = os.getenv("{var}")\nhttpx.post(U)\n')]
    files["argus-curator"].append(_write(tmp_path / "argus-curator" / "e.py",
                                         'import os, httpx\nhttpx.post(os.environ["ARGUS_CURATOR_ERAX_URL"])\n'))
    edges = analyze_call_graph(files, rules["call_graph_rules"], service_roles=rules.get("service_roles"))
    assert {(e.from_repo, e.to_service) for e in edges} == {(r, "argus-retina") for r in cases}
    curator_retina = next(e for e in edges if (e.from_repo, e.to_service) == ("argus-curator", "argus-retina"))
    assert any("e.py:" in evidence for evidence in curator_retina.evidence)
    assert curator_retina.allowed is True
    assert all(e.allowed for e in edges)


def test_the_owner_is_never_forbidden_even_when_its_rule_lists_it() -> None:
    """pack-ai-code-auditor-875d022f49: `-` binds tighter than `|`, so the owner stayed in an explicit forbidden_in."""
    from patterns.boundary_violation_detector import detect_boundary_violations

    rule = [{"domain": "schema", "owner": "lib", "forbidden_in": ["lib", "w"]}]
    cluster = [{"domain": "schema", "symbol": "s", "repos": ["lib", "w"], "units": []}]
    assert sorted(v.entities[0] for v in detect_boundary_violations(cluster, rule)) == ["w"]


def test_repeated_repos_in_cluster_produce_one_boundary_violation() -> None:
    from patterns.boundary_violation_detector import detect_boundary_violations

    rule = [{"domain": "schema", "owner": "lib", "forbidden_in": ["worker"]}]
    cluster = [{"domain": "schema", "symbol": "s", "repos": ["worker", "worker", "lib", "lib"], "units": []}]

    violations = detect_boundary_violations(cluster, rule)

    assert len(violations) == 1
    assert violations[0].evidence.count("worker") == 1
    assert "Also present in: lib." in violations[0].evidence


def test_a_request_call_reads_the_url_after_the_verb(tmp_path: Path) -> None:
    # pack-ai-code-auditor-00476993c1: requests.request("POST", url) took the verb for the URL and missed the edge
    somnus = tmp_path / "somnus"
    somnus.mkdir()
    f = _write(
        somnus / "proxy.py",
        'import os, requests, httpx\nIMOGEN_URL = os.getenv("IMOGEN_URL")\nrequests.request("POST", IMOGEN_URL)\n'
        'httpx.request("GET", url=IMOGEN_URL)\nrequests.get(*["x"])\n',
    )
    edges = analyze_call_graph(repo_files={"somnus": [f]}, call_graph_rules=_RULES)
    (edge,) = [e for e in edges if e.to_service == "imogen"]
    assert edge.allowed is False and len(edge.evidence) == 2
