"""Single-shot model calls nobody waits on go out as batches (the owner, 2026-12-10: "use the batch api for both
grok and claude for anything that can run in the background and isn't time critical"; Batches are half price).

Every call site of a model sender in the code (the Anthropic SDK's ``messages.create`` / ``messages.stream``, and the
wrappers that end in one: ``LLMClient``, ``OutsideClient``, ``conductor.llm.completion`` / ``tool_turn``,
``run_worker``, the eval scripts' ``call`` / ``call_with_mirror``) is listed in ``SYNC_CALLERS`` with why it is not
batched. A new one fails here: route it through the batch path (``wiki.batch.Runner``, which the wiki, the
classifier, the recurrence judge and the eval scripts share, or the scan's ``auditor/batch_review.py``), or list it
with its reason. A listed site that is gone fails too, so the list stays the inventory. A file that does not
parse is recorded as ``path::<unparsed>`` and fails here as well: dropping it would hide a new single-shot call.

Raw HTTP senders (``auditor/fix_loop.py``'s and ``auditor/fixer_proxy.py``'s tool loops, ``outside_models``' own
post) are not matched by call name; a new single-shot sender written as a bare ``requests.post`` is left to review.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIRS = ("auditor", "conductor", "wiki", "scripts", "pipelines", "ecosystem", "copilot", "semantic")
SENDERS = {"LLMClient", "OutsideClient", "anthropic_create", "anthropic_stream", "completion", "tool_turn", "call_with_mirror", "run_worker"}

PROMPT_ONLY = "builds prompts or the cache key only (model 'eval' or the scan's config); sends nothing"
TOOL_LOOP = "multi-turn tool loop: each turn needs the last one's answer, so a batch would cost a day per turn"
PERSON_WAITS = "a person or an agent waits on the answer"
BY_HAND = "run by hand with the CLI open; a person reads the report when it ends"
FOLLOW_UP = "single-shot and nobody waits: moving to the batch path is a follow-up PR"

# "path::function" -> why that call is sync (or what it is). Nested functions are dotted.
SYNC_CALLERS: dict[str, str] = {
    # the batch paths themselves
    "auditor/batch_review.py::prefetch_reviews": "the scan's batch path: LLMClient builds the batched prompts",
    "wiki/batch.py::_run_sync.one": "Runner's --sync mode, for a person waiting; batch is its default",
    "scripts/model_eval.py::call": "model_eval's --sync / AI_AUDIT_EVAL_SYNC mode; call_many batches by default",
    "scripts/model_eval.py::_main": PROMPT_ONLY,
    "scripts/judge_eval.py::_main": PROMPT_ONLY,
    "scripts/overflow_eval.py::public_prompts.take": PROMPT_ONLY,
    "auditor/finder_paired.py::price": PROMPT_ONLY,
    "auditor/pr_audit.py::_price": PROMPT_ONLY,
    # probes
    "auditor/merge_hook.py::model_unhealthy": "health check: count_tokens, free",
    "auditor/watchdog.py::_scan_probe": "health check: count_tokens, free",
    # tool loops
    "conductor/llm.py::tool_turn": TOOL_LOOP,
    "conductor/hunter_loop.py::run_tool_loop.turn": TOOL_LOOP,
    "scripts/model_eval.py::call_with_mirror": TOOL_LOOP + " (the repo-reading judge)",
    "scripts/model_eval.py::_main.run_judges.one": TOOL_LOOP + " (the repo-reading judge)",
    "scripts/judge_eval.py::_main.one": TOOL_LOOP + " (judge_eval --mirror)",
    # someone waits
    "auditor/equivalence.py::classify_patch": PERSON_WAITS + ": validate_patch's opt-in semantic check",
    "wiki/ask.py::ask": PERSON_WAITS + ": the wiki's ask box",
    "wiki/ask.py::_anthropic": PERSON_WAITS + ": the wiki's ask box",
    "cli.py::_run_eval_classes": BY_HAND + " (eval classes --council --outside: Gemini, a few dozen calls)",
    "auditor/recurrence_judge.py::judge_outside": BY_HAND + " (embeddings judge --model xai/...; its Claude arm is "
                                                            "batched; the lane is retired, cap 0, #415)",
    "auditor/harm_council.py::ask": BY_HAND + " (harm-council run: a few dozen calls on the backlog, then about three "
                                              "candidates a week; its Grok seat is a sync call either way)",
    "auditor/prose_rules.py::llm_pass": BY_HAND + " (prose-rules --llm, one call per repo, cached)",
    "auditor/governance_surfaces.py::_call_anthropic_text": BY_HAND + " (chancellor --llm / eval-bot --use-llm, opt-in CLI)",
    "auditor/pre_escalation.py::_call_live_senior_llm": PERSON_WAITS + ": real-time pre-escalation senior diagnosis before needs-human (max 1 consult per PR)",
    "scripts/repo_readiness.py::llm_review": BY_HAND + " (--llm)",
    "scripts/wiki_eval.py::call": BY_HAND,
    "scripts/overflow_eval.py::step_judge._baseline": BY_HAND + " (the overflow trial; use "
                                                            "model_eval.call_many if it is run again)",
    "scripts/overflow_eval.py::step_judge._judge": BY_HAND + " (as _baseline)",
    "scripts/overflow_eval.py::run_outside.one_model": BY_HAND + " (outside models, sync HTTP)",
    # the wrappers themselves: their callers are listed
    "auditor/llm_client.py::_anthropic_generate": "LLMClient's Anthropic send; its callers are listed",
    "auditor/llm_client.py::anthropic_create": "llm_client's metered Anthropic create helper; its callers are listed",
    "auditor/llm_client.py::anthropic_stream": "llm_client's metered Anthropic stream helper; its callers are listed",
    "conductor/llm.py::completion": "conductor.llm.completion's litellm fallback chain calls itself",
    # nobody waits: to move
    "auditor/diff_auditor.py::run_diff_audit": "background=True (the merge refresh: merge-poll and the webhook; "
                                               "POST /audit/diff with background) sends its misses as one batch "
                                               "(batch_review.audit_queue); sync only where a caller waits (POST "
                                               "/audit/diff by default, the diff-audit CLI) or a batch already "
                                               "tried the unit",
    "auditor/issues_audit.py::asker.ask": FOLLOW_UP + " (about $0.50 for every open issue, 2026-12-19)",
    "auditor/repo_auditor.py::run_repo_audit": FOLLOW_UP + " (repo-run without --batch; with --batch it reads the "
                                                         "cache audit_batch filled)",
    "pipelines/nightly_repo_audit.py::run": FOLLOW_UP + " (as run_repo_audit)",
    "conductor/workers.py::run_worker": FOLLOW_UP + " (the night conductor's single-shot security worker, ~$0.26/day)",
    "conductor/code_review.py::review_draft_pr": FOLLOW_UP + " (the conductor's review of its own draft PR)",
    "scripts/hunter_eval.py::run.one": BY_HAND + " (hunter_eval's single-shot arm beside its loop arm)",
    "scripts/hunter_eval.py::judge_task": BY_HAND + " (one Opus judge call per task, each behind the run's --max-usd "
                                                    "check; batching it moves that check to the batch reservation: "
                                                    "a follow-up)",
}


def call_sites(root: Path | None = None) -> dict[str, set[str]]:
    """``path::function`` -> the model senders it calls.

    A file that is not UTF-8, is not valid Python, or cannot be read (an OSError: permission, a file removed
    or replaced between the pointer check and the read), is recorded under ``<unparsed>`` and the scan
    continues, so one file mid-edit does not abort the inventory of the rest. The batch guard fails on that
    record: an unread file cannot be verified as batched or sync.
    """
    found: dict[str, set[str]] = {}
    base = ROOT if root is None else root
    files = ([p for d in DIRS if (base / d).is_dir() for p in sorted((base / d).rglob("*.py"))]
             + [p for p in (base / "cli.py",) if p.is_file()])
    for path in files:
        if not path.is_file():
            continue
        rel = path.relative_to(base).as_posix()

        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError, OSError) as exc:
            found[f"{rel}::<unparsed>"] = {type(exc).__name__}
            continue
        bound = _model_eval_names(tree)

        def walk(node: ast.AST, fn: str, rel: str = rel, bound: set[str] = bound) -> None:
            for child in ast.iter_child_nodes(node):
                name = fn
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = f"{fn}.{child.name}" if fn else child.name
                if isinstance(child, ast.Call) and (what := _sender(child.func, bound)):
                    found.setdefault(f"{rel}::{fn or '<module>'}", set()).add(what)
                walk(child, name)

        walk(tree, "")
    return found


def _model_eval_names(tree: ast.AST) -> set[str]:
    """The names ``scripts/model_eval.py`` is bound to in this file, so a call on any of them is its ``call``.

    ``import model_eval as me`` binds ``me``, ``import model_eval`` binds ``model_eval``,
    ``import scripts.model_eval`` binds the package name ``scripts``, and ``from scripts import model_eval as m``
    binds ``m``.
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ("model_eval", "scripts.model_eval"):
                    names.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module == "scripts":
            for alias in node.names:
                if alias.name == "model_eval":
                    names.add(alias.asname or alias.name)
    return names


def _sender(f: ast.expr, model_eval_names: set[str] = frozenset()) -> str | None:
    if isinstance(f, ast.Attribute) and f.attr in ("create", "stream") and isinstance(f.value, ast.Attribute) \
            and f.value.attr == "messages":
        return f"messages.{f.attr}"  # messages.batches.create is the batch path, not this
    if isinstance(f, ast.Name) and f.id in SENDERS:
        return f.id
    if isinstance(f, ast.Attribute) and f.attr in SENDERS:
        return f.attr
    # the eval scripts' sync call: model_eval.call, whichever name this file imports the module under
    if isinstance(f, ast.Attribute) and f.attr == "call":
        if isinstance(f.value, ast.Name) and f.value.id in model_eval_names | {"me", "model_eval"}:
            return "model_eval.call"
        if isinstance(f.value, ast.Attribute) and f.value.attr == "model_eval" \
                and isinstance(f.value.value, ast.Name) and f.value.value.id in model_eval_names:
            return "model_eval.call"
    return None


def test_every_model_call_site_is_batched_or_names_why_it_is_sync() -> None:
    sites = call_sites()
    # Empty, or an explicit allowlist with a reason. Never dropped: a file the parser cannot read cannot
    # be verified as batched or sync, so a new single-shot call in it would otherwise go unnoticed.
    unparsed = {site: sorted(what) for site, what in sites.items() if site.endswith("::<unparsed>")}
    new = {site: sorted(what) for site, what in sites.items() if site not in SYNC_CALLERS and site not in unparsed}
    assert not unparsed, (
        f"files the parser could not read, so their model calls cannot be verified as batched or sync: {unparsed}. "
        "Fix the syntax or encoding; an unparsed file is not an allowlisted exception")
    assert not new, (
        f"model calls outside the batch path: {new}. A single-shot call nobody waits on goes through "
        "wiki.batch.Runner (or auditor/batch_review.py for the scan); otherwise list it in SYNC_CALLERS with why")


def test_unparsed_call_sites_fail_the_batch_guard(monkeypatch) -> None:
    """A site call_sites cannot attribute must fail the guard, not vanish from it."""
    monkeypatch.setattr(
        sys.modules[__name__],
        "call_sites",
        lambda root=None: {"auditor/mid_edit.py::<unparsed>": {"SyntaxError"}},
    )
    raised = False
    try:
        test_every_model_call_site_is_batched_or_names_why_it_is_sync()
    except AssertionError as exc:
        raised = True
        assert "::<unparsed>" in str(exc), exc
    assert raised, "unparsed call sites were silently excluded from the batch guard"


def test_the_listed_sync_call_sites_still_exist() -> None:
    gone = sorted(set(SYNC_CALLERS) - set(call_sites()))
    assert not gone, f"SYNC_CALLERS lists call sites that no longer call a model: {gone}; drop them"


def test_call_sites_skips_a_missing_cli_py(monkeypatch, tmp_path: Path) -> None:
    """A checkout with no top-level cli.py must not abort the scan (FileNotFoundError on read_text)."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "sender.py").write_text("def run():\n    completion('x')\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    assert call_sites() == {"scripts/sender.py::run": {"completion"}}


def test_a_call_through_an_aliased_model_eval_import_is_found(tmp_path: Path) -> None:
    """``import model_eval as me`` (overflow_eval) and ``from scripts import model_eval as m`` bind other
    names; the sync call must be classified whatever name the module arrives under, not only ``me``."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "aliased.py").write_text(
        "import model_eval as ev\n"
        "from scripts import model_eval as m\n\n"
        "def first(client):\n"
        "    ev.call(client, 'arm', 'prompt', 1000)\n\n"
        "def second(client):\n"
        "    m.call(client, 'arm', 'prompt', 1000)\n",
        encoding="utf-8")
    (tmp_path / "cli.py").write_text("", encoding="utf-8")
    assert call_sites(tmp_path) == {"scripts/aliased.py::first": {"model_eval.call"},
                                     "scripts/aliased.py::second": {"model_eval.call"}}


def test_plain_dotted_model_eval_import_is_found(tmp_path: Path) -> None:
    """A plain dotted import binds its first package segment, so ``scripts.model_eval.call`` is found."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "plain.py").write_text(
        "import scripts.model_eval\n\n"
        "def run(client):\n"
        "    scripts.model_eval.call(client, 'arm', 'prompt', 1000)\n",
        encoding="utf-8")
    (tmp_path / "cli.py").write_text("", encoding="utf-8")
    assert call_sites(tmp_path) == {"scripts/plain.py::run": {"model_eval.call"}}


def test_a_renamed_import_is_not_a_sync_call(tmp_path: Path) -> None:
    """Only ``model_eval`` is resolved; ``x.call`` for an unrelated module stays unseen, as before."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "other.py").write_text(
        "import other_eval as ev\nimport model_eval\n\n"
        "def run(client):\n"
        "    ev.call(client, 'arm')\n",
        encoding="utf-8")
    (tmp_path / "cli.py").write_text("", encoding="utf-8")
    assert call_sites(tmp_path) == {}


def test_one_unparseable_file_does_not_abort_the_scan(tmp_path: Path) -> None:
    """A syntax error or non-UTF-8 bytes in one scanned .py file is recorded and skipped; later files still count."""
    pkg = tmp_path / "auditor"
    pkg.mkdir()
    (pkg / "aa_broken.py").write_text("def (\n", encoding="utf-8")
    (pkg / "mm_binary.py").write_bytes(b"x = '\xff'\n")
    (pkg / "zz_good.py").write_text("def run():\n    LLMClient()\n", encoding="utf-8")
    (tmp_path / "cli.py").write_text("", encoding="utf-8")
    found = call_sites(tmp_path)
    assert found["auditor/zz_good.py::run"] == {"LLMClient"}
    assert found["auditor/aa_broken.py::<unparsed>"] == {"SyntaxError"}
    assert found["auditor/mm_binary.py::<unparsed>"] == {"UnicodeDecodeError"}


def test_one_unreadable_file_does_not_abort_the_scan(monkeypatch, tmp_path: Path) -> None:
    """An OSError on read_text does not abort the scan either: it is recorded under ``<unparsed>``.

    Permission denied, or a file removed or replaced between the ``is_file()`` pointer check and the read,
    is an OSError from ``path.read_text``; like a syntax error it must not lose the rest of the inventory.
    """
    pkg = tmp_path / "auditor"
    pkg.mkdir()
    (pkg / "aa_unreadable.py").write_text("def run():\n    completion('x')\n", encoding="utf-8")
    (pkg / "mm_vanished.py").write_text("def run():\n    completion('x')\n", encoding="utf-8")
    (pkg / "zz_good.py").write_text("def run():\n    LLMClient()\n", encoding="utf-8")
    (tmp_path / "cli.py").write_text("", encoding="utf-8")
    real_read_text = Path.read_text

    def read_text(self: Path, *args, **kwargs):
        if self.parent == pkg and self.name == "aa_unreadable.py":
            raise PermissionError(13, "Permission denied", str(self))
        if self.parent == pkg and self.name == "mm_vanished.py":
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    found = call_sites(tmp_path)
    assert found["auditor/aa_unreadable.py::<unparsed>"] == {"PermissionError"}, found
    assert found["auditor/mm_vanished.py::<unparsed>"] == {"FileNotFoundError"}, found
    assert found["auditor/zz_good.py::run"] == {"LLMClient"}, found
