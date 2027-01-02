"""``auditor/protected_paths.py``: one list of the files an agent may not change on its own say, read by every gate."""
from __future__ import annotations

import ast
import fnmatch
import re
from collections.abc import Iterable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from auditor import autonomy, person_packs, pr_labeller, pr_labels, pre_merge_review
from auditor import protected_paths as pp

ROOT = Path(__file__).resolve().parents[1]
GROUPS = (pp.MERGE_POLICY, pp.JUDGES, pp.AGENT_TEXT, pp.LOOP_CONTROLS)


def _rank(path: str, tmp_path: Path) -> str:
    """What decide answers an agent pinned at merge in every tier, as a person's grant makes it."""
    pin = {"repo": "*", "agent": "*", "tier": "*", "rank": "merge", "reason": "granted"}
    cfg = replace(autonomy.load_config(), ceiling="merge", overrides=(pin,))
    return autonomy.decide("ai-code-auditor", agent="a:b", tier="LOW", paths=[path], title="tidy up",
                           output_dir=tmp_path, cfg=cfg).rank


@pytest.mark.parametrize("path", pp.JUDGES)
def test_a_judge_is_never_merged_by_the_server_and_is_labelled(path: str, tmp_path: Path) -> None:
    assert _rank(path, tmp_path) == "pr"
    assert pr_labels.TOUCHES_HARNESS in pr_labeller.sensitive([path], "tidy up")
    assert pre_merge_review.why_needed(base="dev", body="", author_is_bot=False, additions=1, paths=[path],
                                       title="tidy up", min_lines=400)


@pytest.mark.parametrize("path", ["auditor/pr_labels.py", "auditor/pr_labeller.py", "auditor/pr_card.py",
                                  "auditor/pr_state.py", "auditor/validation_progress.py"])
def test_what_writes_a_prs_labels_and_card_is_labelled(path: str) -> None:
    assert pr_labels.TOUCHES_HARNESS in pr_labeller.sensitive([path], "tidy up")


def test_an_ordinary_file_still_merges_at_that_rank(tmp_path: Path) -> None:
    assert _rank("auditor/work.py", tmp_path) == "merge"
    assert not pr_labeller.sensitive(["auditor/work.py"], "tidy up")


def test_the_models_shares_are_never_merged_by_the_server(tmp_path: Path) -> None:
    assert _rank("config/comparisons.yaml", tmp_path) == "pr"


def test_the_list_protects_itself() -> None:
    assert autonomy.policy_reason(["auditor/protected_paths.py"])
    assert person_packs.person_only({"file_path": "auditor/protected_paths.py"})  # nor may the loop work on it


def test_every_protected_module_exists() -> None:
    """A renamed module would leave a glob that holds nothing."""
    named = {g for group in GROUPS for g in group if g.startswith(("auditor/", "conductor/", "config/", "ecosystem/", "scripts/")) and "*" not in g}
    # optional or made on the host, so not in the repo
    missing = {g for g in named if not (ROOT / g).is_file()} - {"config/prompts.yaml"}
    assert not missing


def test_each_gate_is_built_from_the_one_list() -> None:
    assert autonomy.POLICY_PATHS == (*pp.MERGE_POLICY, *pp.JUDGES)
    assert pr_labeller.HARNESS_PATHS == pp.AGENT_TEXT
    assert person_packs.HARNESS_PATHS == tuple(f"*{p}" for p in pp.LOOP_CONTROLS)
    for p in pp.LOOP_CONTROLS:
        assert person_packs.person_only({"file_path": f"/host/r/{p}"}), p
        assert any(fnmatch.fnmatch(p, g) for g in person_packs.HARNESS_PATHS)


# ── what the gates import ────────────────────────────────────────────────────

AUDIT_API = "auditor/audit_api.py"  # every route: only what its autonomy routes use is walked
# What a gate module imports that decides no merge or tag (the last group aside), so an agent may still change it. Each
# was read, and has the reason. A module that holds a verdict, a threshold, an identity or a credential rule the merge or tag decision relies
# on belongs in MERGE_POLICY instead.
NOT_A_DECIDER = {
    # reads or carries data; the gate judges it
    "auditor/blast_radius.py": "splits 1-hop neighbors across landing batches; files & p.files and server_merge.recheck still decide every merge",
    "auditor/pack_loop.py": "what the agent box's boundary test checks, not a part of the check",
    "auditor/bombadil.py": "a source name the trust metrics leave out of the scans",
    "auditor/contracts.py": "the shape of a parsed diff",
    "auditor/person_close.py": "the record of a close a person made: a flag pack GC reads, no metric does",
    "auditor/db.py": "the findings tables",
    "auditor/github_schema.py": "reads a PR body's status card, for the PR report",
    "auditor/linchpin.py": "the PR report's cross-repo blockers",
    "auditor/pr_model.py": "the PR report's records",
    "auditor/merge_state.py": "what the merge poll has queued for a refresh",
    "auditor/repo_resolver.py": "hands git the read token for a fetch, and masks it in git's output",
    "auditor/run_views.py": "the statuses of a finished scan",
    # general helpers and config loaders
    "auditor/cli_usd.py": "parses the USD flags of the CLI",
    "auditor/merge_hook.py": "the name of the dev branch",
    "auditor/persistence.py": "writes the log line of an auth check",
    "auditor/diff_auditor.py": "refuses a git ref that reads as an option",
    "auditor/safe_paths.py": "joins and normalises paths",
    "auditor/secret_screen.py": "redacts text before it is posted",
    "auditor/spend_ledger.py": "the priced model names the token form offers",
    "auditor/textio.py": "decodes text",
    "auditor/yamlio.py": "parses YAML",
    # runs a patch's tests; evidence.py judges the outcomes
    "auditor/install_cause.py": "words why an install failed",
    # reports and readiness checks beside the ones a gate reads
    "auditor/comparison_report.py": "a report; the model rankings read its credits, no merge or tag does",
    "auditor/cost_efficiency.py": "a report people read; no rank or tag does",
    "auditor/doc_refs.py": "a readiness check outside MERGE_SIGNAL_CHECKS",
    "auditor/fix_records.py": "a report people read; no rank or tag does",
    "auditor/outcome_causes.py": "a block of the trust report no rank reads",
    "auditor/pr_fixes.py": "a block of the trust report no rank reads",
    "auditor/repro_fidelity.py": "a block of the trust report no rank reads",
    "auditor/runtime_unchecked.py": "a block of the trust report no rank reads",
    "auditor/test_env_readiness.py": "a readiness check outside MERGE_SIGNAL_CHECKS",
    "auditor/ui.py": "the DB session the trust metrics read with",
    "auditor/usage_store.py": "a report people read; no rank or tag does",
    "auditor/work.py": "the work page's trend",
    # labels, messages and response shapes
    "auditor/api_models/__init__.py": "response shapes",
    "auditor/api_models/trust.py": "response shapes",
    "auditor/pr_labels.py": "label names and texts; in AGENT_TEXT, so a PR on it is labelled needs-human",
    "auditor/pre_escalation.py": "the evidence sweep's diagnosis before it asks a person",
    "auditor/standing_agents.py": "the evidence sweep records that it ran; no merge or tag reads that record",
    "auditor/routes/__init__.py": "the tag the UI routes carry",
    "conductor/publish.py": "where the audit API is, for the sweep's calls; the merge route reads its own record",
    "conductor/webhook.py": "posts a suspension to the status webhooks",
    # not held although part of each is read by a gate: agents change them most weeks, so holding one is the owner's call
    "auditor/agent_pack.py": "loads a pack's YAML; also links a finding that came back to the pack it repeats",
    "auditor/limits.py": "loads config/limits.yaml, which holds a few of the gates' thresholds",
    "auditor/validate_node.py": "installs and runs node projects, and says whether their tests passed",
    "auditor/validator.py": "builds the test environments, and says whether a patch's tests passed",
}


def _module_file(dotted: str) -> str:
    """The repo's file for a dotted module name, or "" when it isn't one of ours."""
    base = dotted.replace(".", "/")
    return next((f for f in (f"{base}.py", f"{base}/__init__.py") if (ROOT / f).is_file()), "")


def _imports(*nodes: ast.AST) -> set[str]:
    """The first-party files *nodes* import, at any depth, a module named in a string (``import_module``) included."""
    out: set[str] = set()
    for x in (x for n in nodes for x in ast.walk(n)):
        if isinstance(x, ast.Import):
            out |= {_module_file(a.name) for a in x.names}
        elif isinstance(x, ast.ImportFrom):
            assert not x.level, "teach this test relative imports"
            out |= {_module_file(f"{x.module}.{a.name}") or _module_file(str(x.module)) for a in x.names}
        elif isinstance(x, ast.Constant) and isinstance(x.value, str) and x.value.startswith(("auditor.", "conductor.")):
            out.add(_module_file(x.value))
    return out - {""}


def _module_level(body: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """Every statement that runs when the module loads: *body*, and what its ``if``, ``try``, ``with`` and loops hold."""
    for n in body:
        yield n
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield from _module_level(c for c in ast.iter_child_nodes(n)
                                     if isinstance(c, (ast.stmt, ast.ExceptHandler, ast.match_case)))


def _autonomy_routes(tree: ast.Module) -> list[ast.stmt]:
    """The ``/audit/autonomy`` routes of the API and every top-level definition and import they use, followed through."""
    defs: dict[str, list[ast.stmt]] = {}  # every statement that binds the name: any of them may be the one in force
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defs.setdefault(n.name, []).append(n)
        elif isinstance(n, ast.Import):
            for a in n.names:
                defs.setdefault((a.asname or a.name).split(".")[0], []).append(ast.Import(names=[a]))
        elif isinstance(n, ast.ImportFrom):
            for a in n.names:
                defs.setdefault(a.asname or a.name, []).append(
                    ast.ImportFrom(module=n.module, names=[a], level=n.level))
        else:  # an assignment, unpacked or not, or a block (``try``, ``if``) that binds names at any depth
            for x in ast.walk(n):
                bound = ([x.id] if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)
                         else [x.name] if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                         else [(x.asname or x.name).split(".")[0]] if isinstance(x, ast.alias) else [])
                for name in bound:
                    defs.setdefault(name, []).append(n)
    assert defs.pop("app", None), "expected module-level 'app' binding in audit_api.py"  # its start-up code serves every route
    todo: list[ast.stmt] = [n for n in _module_level(tree.body)
                            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                            and any("/audit/autonomy" in ast.unparse(d) for d in n.decorator_list)]
    seen: list[ast.stmt] = []
    while todo:
        if (n := todo.pop()) not in seen:
            seen.append(n)
            todo += [d for x in ast.walk(n) if isinstance(x, ast.Name) for d in defs.get(x.id, ())]
    return seen


def _gate_imports() -> dict[str, set[str]]:
    """Each module of ``MERGE_POLICY`` and the first-party files it imports."""
    out = {}
    for path in (g for g in pp.MERGE_POLICY if g.endswith(".py")):
        tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        out[path] = _imports(*_autonomy_routes(tree)) if path == AUDIT_API else _imports(tree)
    return out


def test_what_a_gate_module_imports_is_protected_or_reviewed_as_no_decider() -> None:
    unreviewed = {f"{path} (imported by {gate})" for gate, files in _gate_imports().items() for path in files
                  if not autonomy.policy_reason([path]) and path not in NOT_A_DECIDER}
    assert not unreviewed, (f"{', '.join(sorted(unreviewed))}: add each to protected_paths.MERGE_POLICY and "
                            ".github/CODEOWNERS if a change to it could allow a merge or a tag, else to NOT_A_DECIDER "
                            "with the reason")


def test_the_reviewed_list_holds_only_unprotected_modules_a_gate_imports() -> None:
    """An entry nothing imports any more would excuse the module the day a gate starts to rely on it."""
    imported = set().union(*_gate_imports().values())
    assert not {p for p in NOT_A_DECIDER if p not in imported or autonomy.policy_reason([p])}
    assert all(why.strip() for why in NOT_A_DECIDER.values())


def test_the_walk_sees_each_way_a_gate_imports() -> None:
    got = _gate_imports()
    assert "auditor/check_runs.py" in got["auditor/repo_readiness.py"]  # from auditor import x
    assert "auditor/http_credential.py" in got["auditor/server_merge.py"]  # inside a function
    assert "auditor/finding_match.py" in got["auditor/trust_metrics.py"]  # from auditor.x import y
    assert "auditor/cost_efficiency.py" in got["auditor/trust_recompute.py"]  # by name, at run time
    assert {"auditor/server_merge.py", "auditor/server_tag.py", "auditor/merge_grants.py", "auditor/tag_grants.py",
            "auditor/auth.py"} <= got[AUDIT_API]  # the routes, and the person check they depend on
    assert "auditor/pack_gc.py" not in got[AUDIT_API]  # another route's


def test_the_walk_sees_what_a_route_uses_from_inside_a_top_level_block() -> None:
    tree = ast.parse("""
app = FastAPI()
try:
    from auditor import server_merge as gate
except ImportError:
    from auditor import merge_grants as gate
if FAST:
    def helper():
        from auditor import pack_gc
        return gate
else:
    from auditor.auth import helper
with warnings.catch_warnings():
    import auditor.ui as unused
@app.post("/audit/autonomy/merge")
def merge():
    return helper()
""")
    assert _imports(*_autonomy_routes(tree)) == {"auditor/server_merge.py", "auditor/merge_grants.py", "auditor/pack_gc.py",
                                                 "auditor/auth.py"}


@pytest.mark.parametrize("bound", [
    "X, Y = import_module('auditor.db'), 1",
    "[Y, (X, *Z)] = 1, (import_module('auditor.db'), 2)",
    "X = []\nX += [import_module('auditor.db')]",
    "X = [import_module('auditor.db')]\nX += [1]",  # the later statement doesn't hide the first
])
def test_the_walk_follows_each_way_a_module_level_name_is_bound(bound: str) -> None:
    route = "@app.get('/audit/autonomy/x')\ndef route():\n    return X\n"
    assert _imports(*_autonomy_routes(ast.parse(f"app = FastAPI()\n{bound}\n{route}"))) == {"auditor/db.py"}


@pytest.mark.parametrize("binds", [
    "check = make()", "check: object = make()", "check, other = make()", "[other, (check, *rest)] = make()",
    "check = None\ncheck += make()", "check = make()\ncheck = check or None",
    "try:\n    check = make()\nexcept ValueError:\n    check = None",
    "if True:\n    from auditor.server_merge import merge as check",
    "if True:\n    def check():\n        return make()",
])
def test_the_walk_follows_a_name_however_the_module_binds_it(binds: str) -> None:
    tree = ast.parse("app = object()\ndef make():\n    from auditor import server_merge\n    return server_merge\n"
                     f"{binds}\n@app.post('/audit/autonomy/x')\ndef route():\n    return check\n")
    assert _imports(*_autonomy_routes(tree)) == {"auditor/server_merge.py"}


def test_the_pre_merge_review_check_is_protected() -> None:
    """No gate imports it: CI runs it, and its commit status is in the rollup the merge route needs green."""
    assert autonomy.policy_reason(["auditor/pre_merge_review.py"])


def test_the_config_that_says_which_auth_code_is_a_person_is_protected() -> None:
    """No import shows it: ``auditor/config.py`` reads ``auth_mode`` and ``auth_code_env`` from it."""
    assert autonomy.policy_reason(["config/ecosystem.yaml"])


def test_every_file_compose_reads_by_itself_is_protected() -> None:
    """The API runs with the settings and mounts it names. Compose picks up each of these names without being told to, so
    a new one beside docker-compose.yml counts as much."""
    assert (ROOT / "docker-compose.yml").is_file()
    for stem in ("docker-compose", "docker-compose.override", "compose", "compose.override"):
        for path in (f"{stem}.yml", f"{stem}.yaml"):
            assert autonomy.policy_reason([path]), path
            assert pr_labels.TOUCHES_HARNESS in pr_labeller.sensitive([path], "tidy up"), path


def test_the_dockerfile_is_protected() -> None:
    """Its ``ENV`` lines and files are part of what the API runs with."""
    assert (ROOT / "Dockerfile").is_file()
    assert autonomy.policy_reason(["Dockerfile"])
    assert pr_labels.TOUCHES_HARNESS in pr_labeller.sensitive(["Dockerfile"], "tidy up")


def test_the_image_and_compose_helper_files_are_protected() -> None:
    """What the Dockerfile installs with and compose confines the container by, so they count as much as those two."""
    used = (ROOT / "Dockerfile").read_text(encoding="utf-8") + (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for path in ("docker/seccomp-userns.json", "docker/semgrep.sh", "docker/semgrep-requirements.txt",
                 "scripts/install_locked.sh"):
        assert (ROOT / path).is_file(), path
        assert path in used, f"{path} is no longer used by the image or compose: take it off the list"
        assert autonomy.policy_reason([path]), path
        assert pr_labels.TOUCHES_HARNESS in pr_labeller.sensitive([path], "tidy up"), path


def test_what_the_images_are_built_from_is_protected() -> None:
    """The API's locked dependencies and geo tools, the web image with the proxy rules that reach the API, and the agent
    box with its egress proxy: each sets what runs beside the merge credential or what an agent's session can reach."""
    built = {"Dockerfile": ("uv.lock", "docker/geo/geo-linux-64.lock", "docker/geo/proj-grids.sha256", "docker/geo/wrap.sh"),
             "web/Dockerfile": ("web/nginx.conf", "web/nginx-headers.conf", "web/nginx-proxy.conf")}
    for image, inputs in built.items():
        used = (ROOT / image).read_text(encoding="utf-8")
        for path in inputs:
            assert path.removeprefix("web/") in used, f"{path} is no longer used by {image}: take it off the list"
    images = ("Dockerfile", "web/Dockerfile", "docker/agent-box/Dockerfile", "docker/agent-box/proxy.Dockerfile")
    for path in (*images, *(p for inputs in built.values() for p in inputs)):
        assert (ROOT / path).is_file(), path
        assert autonomy.policy_reason([path]), path
        assert pr_labels.TOUCHES_HARNESS in pr_labeller.sensitive([path], "tidy up"), path


def test_what_sets_the_web_images_routes_and_the_agent_boxs_reach_is_protected() -> None:
    """What the web image's build runs and writes its nginx routes from, and what decides which hosts a boxed session
    reaches: the proxy's allowlist, the config that names the hosts, and the module that makes the box."""
    for path, user in (("web/package.json", "web/Dockerfile"), ("web/package-lock.json", "web/Dockerfile"),
                       ("web/scripts/nginx-routes.mjs", "web/Dockerfile"), ("web/routes.mjs", "web/scripts/nginx-routes.mjs"),
                       ("web/scripts/csp.mjs", "web/package.json"),
                       ("docker/agent-box/proxy-entry.sh", "docker/agent-box/proxy.Dockerfile"),
                       ("config/agent_box.yaml", "auditor/agent_box.py")):
        used = (ROOT / user).read_text(encoding="utf-8")
        # the name as a reference, not inside a longer name: "routes.mjs" is inside "nginx-routes.mjs"
        assert re.search(rf"(?<![\w-]){re.escape(Path(path).name)}(?![\w-])", used), \
            f"{path} is no longer used by {user}: take it off the list"
    for path in ("web/package.json", "web/package-lock.json", "web/routes.mjs", "web/scripts/nginx-routes.mjs",
                 "web/scripts/csp.mjs", "docker/agent-box/proxy-entry.sh", "config/agent_box.yaml", "auditor/agent_box.py"):
        assert (ROOT / path).is_file(), path
        assert autonomy.policy_reason([path]), path
        assert pr_labels.TOUCHES_HARNESS in pr_labeller.sensitive([path], "tidy up"), path


def test_every_config_next_build_would_run_is_protected() -> None:
    """Next takes the first of these names it finds, so a new ``next.config.js`` would win over the one there is."""
    assert (ROOT / "web/next.config.ts").is_file()
    for ending in ("js", "mjs", "ts", "mts"):
        assert autonomy.policy_reason([f"web/next.config.{ending}"]), ending


def test_what_picks_the_repo_the_policy_file_and_devs_tip_is_protected() -> None:
    """The mirror config (no import shows it) names the GitHub repo a grant's repo is; ``profile`` picks the policy file
    autonomy opens; ``validate_base`` says whether dev was fetched, and ``trust_recompute`` can't tell otherwise."""
    for path in ("config/repo_mirrors.yaml", "conductor/mirrors.py", "auditor/merge_poll.py", "auditor/profile.py",
                 "auditor/validate_base.py"):
        assert autonomy.policy_reason([path]), path


def test_what_picks_the_tree_the_environment_and_the_sweeps_identity_is_protected() -> None:
    """Each makes a choice a gate takes as given: which directory is a repo, which commit readiness reads, which value of
    a credential's variable counts, which link a patch's tests may read through, whose token the evidence sweep sends."""
    for path in ("auditor/repo_paths.py", "auditor/repo_tree.py", "auditor/env_loader.py", "auditor/validate_cache.py",
                 "auditor/validate_client.py"):
        assert autonomy.policy_reason([path]), path
