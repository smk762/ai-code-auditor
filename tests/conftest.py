from __future__ import annotations

import atexit
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

import pytest

# Never touch the real audit DB. auditor.db binds its engine at import time from DATABASE_URL,
# and auditor.env_loader only setdefault()s from .env, so this must be set before any test
# module imports auditor.*. Without it, the pipeline smoke test wrote two runs into the
# production Postgres on every suite run from a checkout with a real .env.
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="ai-audit-test-db-"), "audit.db")
# Nor run as an audit profile selected in the developer's shell: activation would move every state path.
os.environ.pop("AI_AUDIT_PROFILE_DIR", None)
# Nor read the host's Argus suite file (/etc/argus/suite.env holds real provider keys and agent tokens):
# auditor.env_loader loads it after .env. A test of that loading points ARGUS_ENV_FILE at its own file.
os.environ["ARGUS_ENV_FILE"] = "off"

# Property tests (hypothesis): CI runs a fixed set of examples, so a red run is the same run on a re-try and a
# green one doesn't hide a flake behind luck; a local run explores new ones. HYPOTHESIS_PROFILE=deep hunts
# (thousands of examples per test) when a parser or the pack lifecycle changes.
from hypothesis import settings as _hyp

from tests import yaml_memo

yaml_memo.install()

# Each pytest process, xdist's workers too, removes its own test DB directory when it ends: 11,500 of them (1.1 GB, in a
# /tmp held in memory) piled up in six days.
atexit.register(shutil.rmtree, os.path.dirname(os.environ["DATABASE_URL"].removeprefix("sqlite:///")), ignore_errors=True)

# Fixtures other test modules share, registered once here rather than imported into each module that uses them: an
# imported fixture is a name the test's parameter then shadows (ruff F401 + F811, a waiver per test). A module that
# needs one just names it as a parameter. A new shared fixture goes in this list (tests/test_waiver_ratchet.py).
pytest_plugins = (
    "tests.test_evidence",  # host_python, mono
    "tests.test_finding_embeddings",  # pg_env
    "tests.test_llm_cache",  # cache_env
    "tests.test_merge_hook_batch5",  # world
    "tests.test_wiki",  # ecosystem, code
    "tests.test_wiki_eval_packs",  # we, repo
    "tests.test_wiki_public",  # wiki
    "tests.test_wiki_rag_packs",  # fake
    "tests.test_wiki_refresh",  # eco
)

_hyp.register_profile("ci", derandomize=True, deadline=None, print_blob=True, database=None)
_hyp.register_profile("dev", deadline=None)
_hyp.register_profile("deep", deadline=None, max_examples=3000)
_hyp.load_profile(os.environ.get("HYPOTHESIS_PROFILE") or ("ci" if os.environ.get("CI") else "dev"))


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config: pytest.Config, log):
    """``-n`` runs hand a worker that runs out of tests half of what another has left. xdist's default (``load``)
    fixes each worker's share early, so the tests queued behind one long one held up the end of the run (50 s of 318)."""
    from xdist.scheduler import WorkStealingScheduling

    return WorkStealingScheduling(config, log) if config.getvalue("dist") == "load" else None


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """``TEST_SHARD=K/N`` runs the Kth of N parts of the suite: CI splits it over N runners. By test and not by file,
    so a slow file is shared out. By a hash of the test's id and not by its position: a PR that adds a test must not
    move the others to another shard, since ``auditor.dev_blocked`` compares a PR's red checks with dev's by name."""
    if not (shard := os.environ.get("TEST_SHARD")):
        return
    k, n = (int(part) for part in shard.split("/"))
    if not 0 <= k < n:
        raise pytest.UsageError(f"TEST_SHARD={shard}: K/N, with K from 0 to N-1")
    mine: list[pytest.Item] = []
    others: list[pytest.Item] = []
    for item in items:
        (mine if zlib.crc32(item.nodeid.encode()) % n == k else others).append(item)
    config.hook.pytest_deselected(items=others)
    items[:] = mine


@pytest.fixture(autouse=True)
def _default_profile(monkeypatch: pytest.MonkeyPatch):
    """Every test runs as the default profile; a test that activates one (``tests/profile_helpers.py``) has its
    environment put back afterwards, since activation writes os.environ directly."""
    from auditor import profile

    monkeypatch.delenv("AI_AUDIT_PROFILE_DIR", raising=False)
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)
    profile._APPLIED = None


@pytest.fixture(autouse=True)
def _validator_python_is_this_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests run as if on validate_patch's interpreter, so the test-env check never shells out to
    docker (#136). Tests about a mismatch set AI_AUDIT_VALIDATOR_PYTHON themselves."""
    import sys

    monkeypatch.setenv("AI_AUDIT_VALIDATOR_PYTHON", f"{sys.version_info[0]}.{sys.version_info[1]}")


@pytest.fixture(autouse=True)
def _no_outside_provider_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """No outside provider's key, shared or the auditor's own (``AI_AUDIT_GEMINI_API_KEY``…), from the shell or
    .env reaches a test: a "no key" test would find one, and a real paid call could go out. A test about a key
    sets it itself."""
    from auditor.providers import outside_key_vars

    for var in outside_key_vars():
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _not_an_agent_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests run as a person's shell whoever runs them: an agent session's ``AI_AUDIT_AGENT_TOKEN`` would make the
    CLI refuse every person-only action (cli.PERSON_ONLY). A test about an agent session sets it itself."""
    monkeypatch.delenv("AI_AUDIT_AGENT_TOKEN", raising=False)


@pytest.fixture(autouse=True)
def _no_open_pr_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """No claim or page in a test counts a repo's real open PRs on GitHub (``auditor/pr_sort.py``): a test of that gives
    its own ``read_github``."""
    from auditor import pr_sort

    def offline(slug: str) -> dict:
        raise OSError("tests don't read GitHub")

    monkeypatch.setattr(pr_sort, "read_github", offline)


@pytest.fixture(autouse=True)
def _no_agent_box(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pack-loop session runs on the host whatever ``config/agent_box.yaml`` says, and whatever the shell's
    ``AI_AUDIT_AGENT_BOX`` is: a session must never start a container. A test about the box sets it itself."""
    monkeypatch.setenv("AI_AUDIT_AGENT_BOX", "0")


@pytest.fixture(autouse=True)
def _a_home_of_their_own(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """``~`` in config never means the real home, and loads where there is none: in validate_patch's
    container ``HOME`` is ``/`` and ``AI_AUDIT_HOST_HOME`` is stripped, so every test that loads the config failed."""
    monkeypatch.setenv("AI_AUDIT_HOST_HOME", str(tmp_path_factory.mktemp("home")))


@pytest.fixture(autouse=True)
def _patch_tests_may_use_the_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests that run real pytest or npm through validate_patch test what those runs report, not network
    isolation (#274), and GitHub's runners refuse unprivileged user namespaces: under the production default
    (``isolate``) every such run would be skipped there. ``tests/test_validate_network.py`` sets ``isolate``
    itself, and skips where a namespace can't be made."""
    monkeypatch.setenv("AI_AUDIT_VALIDATE_NETWORK", "allow")
    # The same for the Landlock file confinement (#356): many tests write beside the tree they validate.
    # ``tests/test_validate_fs.py`` sets ``isolate`` itself, and skips where Landlock is unavailable.
    monkeypatch.setenv("AI_AUDIT_VALIDATE_FS", "allow")


@pytest.fixture(autouse=True)
def _no_real_merge_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never mint with this host's GitHub App (a checkout's .env may name its key file): every test starts with no
    App settings and an empty token cache; tests of the App set their own key and fake GitHub."""
    from auditor import merge_app

    for var in merge_app.APP_ENVS:
        monkeypatch.delenv(var, raising=False)
    merge_app.reset()


@pytest.fixture(autouse=True)
def _no_real_chancellor_forge(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Chancellor's digest reads GitHub: in a test it finds no credential, from the shell or a ``gh`` login, and
    nothing another test's read kept. Tests of the reads give it a token and a fake GitHub."""
    from auditor import chancellor_forge

    monkeypatch.setattr(chancellor_forge, "github_token", lambda: "")
    monkeypatch.setattr(chancellor_forge, "_gh_login_token", lambda: "")
    chancellor_forge.forget()


@pytest.fixture(autouse=True)
def _no_real_mirror_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pack loop fetches a repo's mirror before its first session (``pack_loop.MirrorSync``): in a test that
    would reach the network, or clone into the test home. Every test's fetch succeeds without git; tests of the fetch
    call the real ``fetch_repo`` they imported, on temp repos."""
    import conductor.mirrors as cm

    monkeypatch.setattr(cm, "fetch_repo", lambda name, config_path=None: cm.MirrorSyncResult(
        name=name, path="", ok=True, action="test"))


@pytest.fixture(autouse=True)
def _no_real_llm_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests from reading or writing the real review cache under index/."""
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE", "0")


@pytest.fixture(autouse=True)
def _no_pr_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Registering a PR queues no pre-merge audit (a forge read, a fetch and model calls); its own tests turn it on."""
    monkeypatch.setenv("AI_AUDIT_PR_AUDIT", "0")
    monkeypatch.setenv("AI_AUDIT_VALIDATION_LABEL", "0")  # validate_patch would look for the PR on GitHub


@pytest.fixture(autouse=True)
def _isolated_action_log(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never append test requests to the real API action log (#269)."""
    monkeypatch.setenv("AI_AUDIT_ACTION_LOG", str(tmp_path_factory.mktemp("actions") / "api_actions.jsonl"))
    # nor read the host's per-agent tokens (#270): any token there would turn on auth for every write route
    monkeypatch.setenv("AI_AUDIT_AGENT_TOKENS", str(tmp_path_factory.mktemp("agents") / "tokens.yaml"))
    # nor the pack loop's session tokens, kept in clear
    monkeypatch.setenv("AI_AUDIT_AGENT_SESSION_TOKENS", str(tmp_path_factory.mktemp("sessions") / "tokens.yaml"))


@pytest.fixture(autouse=True)
def _limits_at_code_defaults(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests run on auditor/limits.py's code defaults, not this host's config/limits.yaml (its caps and intervals
    are hand-tuned); a test that needs other values calls ``set_limits``. tests/test_limits.py reads the real file."""
    from auditor import limits

    empty = tmp_path_factory.getbasetemp() / "limits-code-defaults.yaml"
    if not empty.exists():
        empty.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(limits, "SHARED", empty)
    local = empty.with_name("local-limits-empty.yaml")  # nor this host's spend caps
    if not local.exists():
        local.write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv(limits.LOCAL_ENV, str(local))
    limits._cache = None


@pytest.fixture
def set_comparisons(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """``set_comparisons("comparisons:\n  - ...")``: config/comparisons.yaml for this test, in place of the
    checked-in one. Each call replaces the last."""
    from auditor import comparisons

    path = tmp_path_factory.mktemp("comparisons") / "comparisons.yaml"

    def _set(text: str) -> None:
        path.write_text(text, encoding="utf-8")
        monkeypatch.setenv(comparisons.ENV, str(path))
        comparisons._cache = None

    return _set


@pytest.fixture
def set_limits(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """``set_limits({"spend.total_usd": 5, "spend.lanes.audit_usd": None})``: those keys of config/limits.yaml for
    this test (the rest at their code defaults). Later calls add to earlier ones."""
    import yaml

    from auditor import limits

    path = tmp_path_factory.mktemp("limits") / "limits.yaml"
    values: dict = {}

    def _set(new: dict) -> None:
        values.update(new)
        nested: dict = {}
        for key, v in values.items():
            *parents, leaf = key.split(".")
            node = nested
            for part in parents:
                node = node.setdefault(part, {})
            node[leaf] = v
        path.write_text(yaml.safe_dump(nested), encoding="utf-8")
        monkeypatch.setattr(limits, "SHARED", path)
        monkeypatch.setattr(limits, "_cache", None)  # teardown restores it, so no entry outlives this test

    return _set


@pytest.fixture(autouse=True)
def _isolated_spend_ledger(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never read or write the real spend ledger under index/."""
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path_factory.mktemp("spend") / "spend.db"))


@pytest.fixture(autouse=True)
def _isolated_rag_ledger(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never read or write the real record of RAG doc ids (reports/rag_ingested.json)."""
    monkeypatch.setenv("AI_AUDIT_RAG_LEDGER", str(tmp_path_factory.mktemp("rag") / "rag_ingested.json"))


@pytest.fixture(autouse=True)
def _no_real_status_webhooks(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pack-loop run that skipped a repo sends the status webhooks a notice (``pack_loop.notify_mirror_sync``):
    never to the ones a host's env names."""
    for var in ("AI_AUDIT_STATUS_WEBHOOKS", "AI_AUDIT_MITHRANDIR_WEBHOOK_URL"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _no_real_rag_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pack RAG ingest is on by default: a test emitting packs (the pipeline smoke tests) would post
    them to whatever rag-ingest the env names, the live one on the host or in the API container."""
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    for var in ("AI_AUDIT_RAG_INGEST_URL", "RAG_INGEST_URL", "INGEST_SHARED_SECRET"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _isolated_eval_dir(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never read the private gold sets under ~/.config/ai-code-auditor/eval (they quote real findings)."""
    monkeypatch.setenv("AI_AUDIT_EVAL_DIR", str(tmp_path_factory.mktemp("eval")))


@pytest.fixture(autouse=True)
def _isolated_suite_rules(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never run the real argus-ci catalogue from tests (it shells out to ruff and semgrep)."""
    monkeypatch.setenv("AI_AUDIT_SUITE_RULES_DIR", str(tmp_path_factory.mktemp("no-suite-rules")))


SEMGREP_LOCAL_RULES = Path(__file__).resolve().parent / "fixtures" / "semgrep" / "canary.yaml"
_REAL_SUBPROCESS_RUN = subprocess.run


def semgrep_registry_config(cmd: list[str]) -> str:
    """The registry ruleset (``p/…``, ``r/…``, ``auto``, a URL) a semgrep command would fetch, or ""."""
    if not cmd or Path(str(cmd[0])).name != "semgrep":
        return ""
    args = [str(arg) for arg in cmd[1:]]
    for i, arg in enumerate(args):
        if arg in ("--config", "-c"):
            config = args[i + 1] if i + 1 < len(args) else ""
        elif arg.startswith(("--config=", "-c=")):
            config = arg.split("=", 1)[1]
        else:
            continue
        if config == "auto" or config.startswith(("p/", "r/", "s/", "http://", "https://")):
            return config
    return ""


@pytest.fixture(autouse=True)
def _no_semgrep_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test never runs the real semgrep on a registry ruleset: fetching it needs the network, and in
    validate_patch's sandbox (no network) each fetch stalled about 97 s, which put the suite past the
    validator's time limit (#545). It fails at once instead, saying to use ``local_semgrep_rules``. A test that
    fakes the process (its own ``subprocess.run``) is left alone: nothing is fetched."""
    from auditor import static_tools

    real_run_tool = static_tools._run_tool

    def guarded(cmd: list[str]):
        if (config := semgrep_registry_config(cmd)) and static_tools.subprocess.run is _REAL_SUBPROCESS_RUN:
            pytest.fail(f"this test would run the real semgrep on the registry ruleset {config!r}, which needs the "
                        "network (it stalls in validate_patch's sandbox): use the local_semgrep_rules fixture")
        return real_run_tool(cmd)

    monkeypatch.setattr(static_tools, "_run_tool", guarded)


@pytest.fixture
def local_semgrep_rules(monkeypatch: pytest.MonkeyPatch) -> Path:
    """The real semgrep (where installed) on a local ruleset that flags watchdog.CANARY_PY: no registry fetch."""
    monkeypatch.setenv("AI_AUDIT_SEMGREP_CONFIG", str(SEMGREP_LOCAL_RULES))
    return SEMGREP_LOCAL_RULES


@pytest.fixture(autouse=True)
def _fresh_llm_breakers() -> None:
    """LLM circuit breakers are process-wide; one test's failures must not trip the next's."""
    from auditor import retry

    retry._BREAKERS.clear()


@pytest.fixture
def outside_models_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every repo opted in to outside models (allow_outside_models), for a test of what an OpenAI/xAI call
    sends rather than whether it may (that is tests/test_model_scope.py)."""
    from auditor import model_scope

    monkeypatch.setattr(model_scope, "check", lambda *a, **kw: None)
    monkeypatch.setattr(model_scope, "opted_in", lambda repo, **kw: True)


@pytest.fixture(autouse=True)
def _isolate_model_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """auditor.env_loader pulls the developer's real .env into os.environ; tests must
    see built-in defaults, not whichever provider/model is configured locally."""
    import os

    for name in list(os.environ):
        if name.startswith(("AI_AUDIT_LLM_", "AI_AUDIT_EMBEDDER_")) or name in {
            "AI_AUDIT_CONDUCTOR_MODEL", "AI_AUDIT_WORKER_MODEL", "AI_AUDIT_PR_REVIEW_MODEL",
        }:
            if name != "AI_AUDIT_LLM_CACHE":
                monkeypatch.delenv(name, raising=False)
    # the host's rest-window timezone override must not leak into tests
    monkeypatch.delenv("AI_AUDIT_REST_TZ", raising=False)
    # bughunt runs the tool loop by default (config/generator.yaml), and the loop builds a real
    # Anthropic client from the key auditor.env_loader reads out of .env: a test running a bughunt
    # worker would make a paid call. Tests get single-shot unless they set this themselves.
    monkeypatch.setenv("AI_AUDIT_TOOL_LOOP_MISSIONS", "")
    # nor the host's rag-chat API key (cli repair sends it as a Bearer token)
    monkeypatch.delenv("RAG_CHAT_API_KEY", raising=False)
    # nor the host's audit API token (it turns on auth for every mutating route)
    monkeypatch.delenv("AI_AUDIT_API_TOKEN", raising=False)
    # nor the host jobs' token: with one set, a client's plain-http fake base is refused (auditor.http_credential)
    monkeypatch.delenv("AI_AUDIT_JOB_TOKEN", raising=False)
    # with no token, writes are refused unless the API is opted open: tests take the local dev mode,
    # and a test of the refusal deletes this
    monkeypatch.setenv("AI_AUDIT_AUTH_OPEN", "1")


@pytest.fixture(autouse=True, scope="session")
def _plain_tracebacks_in_the_log() -> None:
    """The MCP server's library puts a rich handler on the root logger, which syntax-highlights the whole source file
    of every frame of a logged traceback: about 30 ms each, most of the CPU of a test that makes the code log
    thousands. The handler and every record stay; it prints the traceback as the logging module formats it.

    The API module builds that server. It may be imported already (a test module's import) or by a later test, so
    both the handlers there are and the ones still to come are set. Importing it here cost every run over a second."""
    from rich.logging import RichHandler

    for handler in logging.getLogger().handlers:
        if getattr(handler, "rich_tracebacks", False):
            handler.rich_tracebacks = False
    real = RichHandler.__init__

    def init(self, *args, **kwargs) -> None:
        real(self, *args, **kwargs)
        self.rich_tracebacks = False

    RichHandler.__init__ = init


@pytest.fixture(autouse=True, scope="session")
def _hold_ui_answers_to_their_models():
    """Every 200 a ``ui`` route gives in any test is checked against the model it names (auditor/ui_contract.py), so
    a response that changes shape fails the tests that already read it, not the web app in a browser. The API module
    is looked up at each request, never imported here: a test that asks it anything has imported it."""
    from starlette.testclient import TestClient

    from auditor import ui_contract

    real = TestClient.request
    routes: set[int] = set()

    def request(self, method, url, *args, **kwargs):
        response = real(self, method, url, *args, **kwargs)
        app = getattr(sys.modules.get("auditor.audit_api"), "app", None)
        if app is not None and not routes:
            routes.update(id(r) for r in ui_contract.ui_routes(app))
        if app is not None and self.app is app and response.status_code == 200 and "json" in response.headers.get("content-type", ""):
            route = ui_contract.route_for(app, str(method), response.request.url.path)
            if route is not None and id(route) in routes:
                problem = ui_contract.mismatch(route, response.json())
                assert not problem, problem
        return response

    TestClient.request = request
    yield
    TestClient.request = real


@pytest.fixture
def client(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """API test client with output_dir pointed at tmp_path."""
    from fastapi.testclient import TestClient

    from auditor.audit_api import app

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    return TestClient(app)


@pytest.fixture
def memdb(monkeypatch: pytest.MonkeyPatch):
    """Point the web UI's DB reads (auditor.ui._db_session) at a throwaway in-memory SQLite.

    StaticPool shares one connection, so TestClient's worker thread sees the same database.
    """
    from contextlib import contextmanager

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from auditor import ui
    from auditor.db import Base

    engine = create_engine("sqlite://", future=True, poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, future=True)

    @contextmanager
    def session():
        s = factory()
        try:
            yield s
            s.commit()
        finally:
            s.close()

    monkeypatch.setattr(ui, "_db_session", session)
    return session


@pytest.fixture(autouse=True)
def _no_gpu_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never lease from a real argus-iris broker (a host .env may set ARGUS_GPU_COORDINATOR=broker):
    with the variables gone, leases are off, as they are by default."""
    import os as _os

    from auditor import gpu_lease

    for var in [v for v in _os.environ if v.startswith("ARGUS_GPU_")] + ["AI_AUDIT_OLLAMA_NODE_URLS"]:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(gpu_lease, "_coordinator", None)
    monkeypatch.setattr(gpu_lease, "_coordinator_error", "")


@pytest.fixture(autouse=True)
def _isolated_merge_poll_state(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never read or write the real merge poll state (reports/merge_poll_state.json): the merge worker records
    unaudited merges there (#288). Tests that read it from an output dir delete the variable themselves."""
    monkeypatch.setenv("AI_AUDIT_MERGE_POLL_STATE", str(tmp_path_factory.mktemp("merge-poll") / "merge_poll_state.json"))


@pytest.fixture(autouse=True)
def _audit_model_is_healthy(monkeypatch: pytest.MonkeyPatch):
    """A merge refresh probes the audit model before auditing (merge_hook.model_unhealthy). Tests never call a real
    model; tests/test_llm_health.py exercises the probe itself."""
    monkeypatch.setattr("auditor.merge_hook.model_unhealthy", lambda *a, **k: "")


@pytest.fixture
def no_detector(monkeypatch: pytest.MonkeyPatch):
    """detect-secrets can't be imported (test_secret_screen, test_secret_findings): the screen must fail closed."""
    import sys

    from auditor import secret_screen

    monkeypatch.setitem(sys.modules, "detect_secrets.core.plugins.util", None)
    secret_screen._patterns.cache_clear()
    yield
    secret_screen._patterns.cache_clear()


@pytest.fixture
def crew_since_2026_12_19(tmp_path_factory, monkeypatch) -> None:
    """The checked-in agents.yaml with every PR bot started on 2026-12-19. Tests of the crew fix the clock on the day
    after, and a person restarts a stopped bot by moving its real ``started``, which must not break them."""
    from auditor import standing_agents

    text = standing_agents.config_file().read_text(encoding="utf-8")
    text, n = re.subn(r"(?m)^(  (?:conflict-resolution|red-ci|review)-bot:\n    started: ).*$", r"\g<1>2026-12-19", text)
    assert n == 3
    cfg = tmp_path_factory.mktemp("crew") / "agents.yaml"
    cfg.write_text(text, encoding="utf-8")
    monkeypatch.setattr(standing_agents, "CONFIG_PATH", cfg)
