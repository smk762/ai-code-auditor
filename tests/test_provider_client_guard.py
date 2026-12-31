"""Every paid model call goes through ``auditor/llm_client.py`` or a short allowlist (#760).

Spend caps are enforced in the caller's own code: ``llm_client`` checks the lane's budget and records to the spend
ledger. A file that builds its own provider client can forget both and spend, unrecorded and uncapped, up to the
provider console's limit. This check fails when a file outside the gateway and ``ALLOWED`` builds one.

What counts as building a provider client, read from the AST (so an aliased import is the same name):

* a reference to an SDK's client constructor or call function: ``anthropic.Anthropic`` / ``AsyncAnthropic`` (and the
  Bedrock / Vertex variants), ``openai.OpenAI`` / ``AsyncOpenAI`` / ``AzureOpenAI``, ``litellm.completion`` and its
  kin, ``google.genai.Client``, ``google.generativeai.GenerativeModel``, however it was imported
  (``import anthropic as a; a.Anthropic()``, ``from anthropic import Anthropic as X; X()``);
* a string holding a provider's API URL (``https://api.anthropic.com``, ``https://api.x.ai``, ...), the raw-HTTP
  route; docstrings aside;
* importing a module-level name that holds such a URL from another module (``from auditor.outside_models import
  ENDPOINTS``), so a shared endpoint table doesn't hide the files that post to it.

``importlib`` and ``getattr`` by string are not followed: review catches those.

Each ``ALLOWED`` entry says why it builds its own client and how it is metered. One that neither records to the
ledger nor checks a lane says so plainly: those are the work of #760's later tasks. An entry whose file is gone or no
longer builds a client fails ``test_every_allowed_entry_still_builds_a_client``, so the list only shrinks.
"""
from __future__ import annotations

import ast
import functools
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests import repo_files as tree

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "provider_client_guard"
SKIP_DIRS = {"fixtures", ".claude", "reports"}

GATEWAY = "auditor/llm_client.py"

# Fully qualified names that build a client or make a call.
_SDK_NAMES = {
    "anthropic": {"Anthropic", "AsyncAnthropic", "AnthropicBedrock", "AsyncAnthropicBedrock", "AnthropicVertex",
                  "AsyncAnthropicVertex", "Client", "AsyncClient"},
    "openai": {"OpenAI", "AsyncOpenAI", "AzureOpenAI", "AsyncAzureOpenAI", "Client", "AsyncClient"},
    "litellm": {"completion", "acompletion", "text_completion", "atext_completion", "responses", "aresponses",
                "Router", "batch_completion", "embedding", "aembedding"},
    "google.genai": {"Client"},
    "google.generativeai": {"GenerativeModel", "configure"},
}
CONSTRUCTORS = {f"{mod}.{name}" for mod, names in _SDK_NAMES.items() for name in names}
PROVIDER_URL = re.compile(
    r"://(?:[a-z0-9-]+\.)*(?:api\.anthropic\.com|api\.openai\.com|api\.x\.ai|generativelanguage\.googleapis\.com"
    r"|aiplatform\.googleapis\.com|openrouter\.ai|api\.groq\.com|api\.mistral\.ai|api\.deepseek\.com"
    r"|api\.together\.xyz|api\.fireworks\.ai)", re.IGNORECASE)

# Files besides the gateway that build a provider client: why, and how the spend is metered. "UNRECORDED" or
# "UNCAPPED" marks what #760's later tasks move onto the gateway. Only remove entries.
ALLOWED: dict[str, str] = {
    "auditor/batch_review.py": "Message Batches API, which llm_client doesn't speak; fits the batch to the lane's "
                               "remaining budget, reserves it, records each result",
    "auditor/fix_loop.py": "tool-calling sessions with xAI/Gemini over outside_models.ENDPOINTS; checks and holds "
                           "the lane per turn, records every turn, plus its own session cap",
    "auditor/fixer_proxy.py": "HTTP proxy holding the key for the fixer eval's containers; caps per run, lifetime "
                              "and the lane's month, records every response",
    "auditor/outside_models.py": "the outside-model (xAI/Gemini) chat client; checks and holds the lane for a paid "
                                 "provider, records every call ($0 on a free tier)",
    "conductor/llm.py": "the conductor's gateway (litellm, raw HTTP fallback, tool-loop client); checks the lane "
                        "before a metered call, records every call",
    "scripts/model_eval.py": "the prompt gate's eval; checks the eval lane (reserves for a batch), records every call",
    "wiki/batch.py": "Message Batches runner for the wiki and classifiers; reserves the lane before submitting, "
                     "records each result",
}


def _docstrings(tree_: ast.AST) -> set[int]:
    """ids of the string constants that are docstrings or bare expression statements."""
    return {id(n.value) for n in ast.walk(tree_) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}


def _dotted(node: ast.expr, aliases: dict[str, str]) -> str:
    """``a.b.c`` resolved through the file's import aliases, or ``""``."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name) or node.id not in aliases:
        return ""
    return ".".join([aliases[node.id], *reversed(parts)])


def _module(path: Path, root: Path) -> str:
    rel = path.relative_to(root).with_suffix("")
    return ".".join(rel.parts[:-1] if rel.name == "__init__" else rel.parts)


def _module_level(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Every statement that runs when the module is imported: *body* and what its ``if``, ``try``, ``with``, loop and
    ``match`` blocks hold. A function's or a class's body binds no module-level name."""
    for stmt in body:
        yield stmt
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for part in (stmt, *getattr(stmt, "handlers", []), *getattr(stmt, "cases", [])):
            for block in ("body", "orelse", "finalbody"):
                yield from _module_level(getattr(part, block, []))


def _url_names(parsed: ast.Module) -> set[str]:
    """Module-level names assigned a value holding a provider URL. Every name an unpacking binds counts."""
    out = set()
    for stmt in _module_level(parsed.body):
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target] if isinstance(
            stmt, ast.AnnAssign) and stmt.value is not None else []
        value = getattr(stmt, "value", None)
        if value is not None and any(isinstance(n, ast.Constant) and isinstance(n.value, str)
                                     and PROVIDER_URL.search(n.value) for n in ast.walk(value)):
            out |= {n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    return out


def scan(files: list[Path], root: Path) -> dict[str, list[str]]:
    """``{relative path: ["line: what", ...]}`` for each file that builds a provider client. Under ``tests/`` only
    an SDK client counts: a URL there is an endpoint handed to the gateway under test, whose posts are faked.
    A file that cannot be read as UTF-8 or parsed is an ``unparsed: <error>`` entry; the rest are still scanned."""
    parsed: dict[Path, ast.AST] = {}
    out: dict[str, list[str]] = {}
    for path in files:
        try:
            parsed[path] = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, ValueError) as exc:
            # UnicodeDecodeError is a ValueError; a null byte in otherwise valid UTF-8 is too.
            out[path.relative_to(root).as_posix()] = [f"unparsed: {type(exc).__name__}"]
    url_names = {f"{_module(p, root)}.{n}" for p, t in parsed.items() for n in _url_names(t)}
    for path, t in parsed.items():
        aliases: dict[str, str] = {}
        hits: list[str] = []
        for node in ast.walk(t):
            if isinstance(node, ast.Import):
                for a in node.names:
                    # ``import google.genai`` binds ``google``; ``import google.genai as g`` binds the whole path
                    aliases[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for a in node.names:
                    full = f"{node.module}.{a.name}"
                    aliases[a.asname or a.name] = full
                    if full in url_names and path.relative_to(root).parts[0] != "tests":
                        hits.append(f"{node.lineno}: imports provider URL {full}")
        skip = _docstrings(t)
        urls = path.relative_to(root).parts[0] != "tests"
        for node in ast.walk(t):
            if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
                name = _dotted(node, aliases)
                if name in CONSTRUCTORS:
                    hits.append(f"{node.lineno}: {name}")
                elif urls and name in url_names and isinstance(node, ast.Attribute):
                    hits.append(f"{node.lineno}: uses provider URL {name}")
            elif (urls and isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip
                  and (m := PROVIDER_URL.search(node.value))):
                hits.append(f"{node.lineno}: raw HTTP to {m.group(0)[3:]}")
        if hits:
            out[path.relative_to(root).as_posix()] = sorted(set(hits), key=lambda h: int(h.split(":")[0]))
    return out


def repo_files() -> list[Path]:
    return [p for p in tree.repo_files("*.py", root=REPO)
            if not SKIP_DIRS.intersection(p.relative_to(REPO).parts[:-1])]


@functools.cache  # one scan for the tests that read it
def _repo_found() -> dict[str, list[str]]:
    return scan(repo_files(), REPO)


def stale(allowed: dict[str, str], found: dict[str, list[str]], root: Path) -> list[str]:
    """Allowlist entries whose file is gone or no longer builds a client."""
    return [k for k in allowed if not (root / k).is_file() or k not in found]


def test_no_provider_client_outside_the_gateway() -> None:
    found = _repo_found()
    assert GATEWAY in found, "the scan no longer sees llm_client's own client: the check is broken"
    new = {k: v for k, v in found.items() if k != GATEWAY and k not in ALLOWED}
    assert not new, ("these build a provider client outside auditor/llm_client.py: call the model through "
                     "LLMClient (which checks the lane and records the spend) instead (#760):\n"
                     + "\n".join(f"{k}: {v}" for k, v in new.items()))


def test_every_allowed_entry_still_builds_a_client() -> None:
    """The allowlist only shrinks: an entry for a file that's gone or moved onto the gateway would quietly cover
    the next client built there."""
    gone = stale(ALLOWED, _repo_found(), REPO)
    assert not gone, f"remove from ALLOWED: {gone}"


def test_every_allowed_entry_gives_its_reason() -> None:
    assert all(len(why.strip()) >= 20 for why in ALLOWED.values()), ALLOWED


def _fixtures() -> dict[str, list[str]]:
    return scan(sorted(FIXTURES.glob("*.py")), FIXTURES)


def test_catches_a_planted_direct_client() -> None:
    assert _fixtures()["direct.py"] == ["6: anthropic.Anthropic"]


def test_catches_aliased_clients() -> None:
    assert sorted(_fixtures()["aliased.py"]) == ["9: anthropic.Anthropic", "9: google.genai.Client",
                                                 "9: litellm.completion", "9: openai.OpenAI"]


def test_catches_raw_http_to_a_provider_and_through_a_shared_endpoint_table() -> None:
    found = _fixtures()
    assert found["raw_http.py"] == ["6: raw HTTP to api.x.ai"]
    assert found["endpoints.py"] == ["2: raw HTTP to generativelanguage.googleapis.com"]
    assert found["uses_endpoints.py"] == ["4: imports provider URL endpoints.URLS"]


@pytest.mark.parametrize("bound", [
    'if True:\n    URL = "https://api.x.ai/v1"\nelse:\n    URL = ""\n',
    'try:\n    import nothing\nexcept ImportError:\n    URL = "https://api.x.ai/v1"\n',
    'URL, OTHER = "https://api.x.ai/v1", "x"\n',
    'match 1:\n    case 1:\n        URL = "https://api.x.ai/v1"\n',
])
def test_catches_a_shared_url_however_the_module_binds_it(tmp_path: Path, bound: str) -> None:
    """pack-ai-code-auditor-b894efd7d4: only a plain top-level assignment to one name was seen."""
    (tmp_path / "shared.py").write_text(bound, encoding="utf-8")
    (tmp_path / "poster.py").write_text("from shared import URL\n", encoding="utf-8")
    assert scan(sorted(tmp_path.glob("*.py")), tmp_path)["poster.py"] == ["1: imports provider URL shared.URL"]


def test_a_url_local_to_a_function_or_class_is_no_module_level_name(tmp_path: Path) -> None:
    (tmp_path / "shared.py").write_text(
        'URL = ""\ndef f():\n    URL = "https://api.x.ai/v1"\nclass C:\n    URL = "https://api.x.ai/v1"\n', encoding="utf-8")
    (tmp_path / "reader.py").write_text("from shared import URL\n", encoding="utf-8")
    assert "reader.py" not in scan(sorted(tmp_path.glob("*.py")), tmp_path)


def test_quiet_on_a_file_that_goes_through_the_gateway() -> None:
    assert (FIXTURES / "clean.py").is_file()
    assert _fixtures().get("clean.py", []) == []


def test_a_stale_entry_fails(tmp_path: Path) -> None:
    (tmp_path / "moved.py").write_text("from auditor.llm_client import LLMClient\n", encoding="utf-8")
    (tmp_path / "still.py").write_text("import anthropic\nanthropic.Anthropic()\n", encoding="utf-8")
    files = sorted(tmp_path.glob("*.py"))
    allowed = {"gone.py": "deleted since", "moved.py": "now on the gateway", "still.py": "builds one"}
    assert stale(allowed, scan(files, tmp_path), tmp_path) == ["gone.py", "moved.py"]


def test_one_unparsable_file_does_not_abort_the_scan(tmp_path: Path) -> None:
    """A SyntaxError or non-UTF-8 file is recorded and does not hide clients built in the other files."""
    (tmp_path / "client.py").write_text("import anthropic\nanthropic.Anthropic()\n", encoding="utf-8")
    (tmp_path / "broken.py").write_text("def oops(\n", encoding="utf-8")
    (tmp_path / "binary.py").write_bytes(b"\xff\xfe not utf-8")
    found = scan(sorted(tmp_path.glob("*.py")), tmp_path)
    assert found["client.py"] == ["2: anthropic.Anthropic"]
    assert found["broken.py"] == ["unparsed: SyntaxError"]
    assert found["binary.py"] == ["unparsed: UnicodeDecodeError"]
