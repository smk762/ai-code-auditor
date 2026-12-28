"""Secret-exposure class guard (``pack-class-secret-exposure``, CWE-200, #1148).

The part of the class a check can hold: a request is given a credential only by :mod:`auditor.http_credential`,
which refuses a URL that is plain http to a host neither this machine nor listed in ``ARGUS_PLAIN_HTTP_KEY_HOSTS``
(the rule is ``argus_cortex.net.plaintext_credential_host``, the suite's one copy), and whose urllib requests carry
the credential on the first request and on a redirect to the same scheme, host and port, never to another.

:func:`findings` reports a credential header (:data:`CREDENTIAL_HEADERS`) written anywhere
else: as a key of a dict, stored under its name, or passed to ``add_header``, ``add_unredirected_header`` or
``setdefault``. Reading one (``headers.get("Authorization")``) or naming one in text is not a hit.

A comment waives nothing here. The call sites not moved yet, and the few that write the header somewhere that is no
request, are listed in ``ALLOWED`` with their count and the reason; a stale entry fails, so the list only shrinks.

The suite rule recorded on the class pack is argus-ci's ``token-compare`` (a secret compared with ``==``), run over
this repo by the suite-rules workflow and never copied here; the baseline grandfathers none of its hits.

This file is the class pack's proof test: the nightly runs it on dev and on the tree before the guard merged, where it
must fail because of the headers it finds. So it imports nothing the guard added; the helper's tests are in
``test_http_credential.py``.

It fires on ``fixtures/secret_exposure_guard/unguarded.py`` and stays quiet on ``guarded.py``. Tests are out of
scope, as they are for the suite rules.
"""
from __future__ import annotations

import ast
import functools
import json
from pathlib import Path

from tests import repo_files as tree

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "secret_exposure_guard"
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "fixtures", "build", "dist",
             ".claude", "reports", "alembic", "tests"}
HELPER = "auditor/http_credential.py"
SUITE_RULE = "token-compare"
# The helper's own set, spelled out because the proof runs where the helper doesn't exist. test_http_credential.py
# checks the two are the same.
CREDENTIAL_HEADERS = frozenset({"authorization", "proxy-authorization", "x-api-token", "x-api-key", "x-goog-api-key",
                                "x-auth-code", "private-token", "cookie"})
_SETTERS = {"add_header", "add_unredirected_header", "setdefault"}
_NOT_MOVED = "a call site not moved to auditor.http_credential yet (#1148)"
# path → (hits, why). A stale entry fails, so the list only shrinks.
ALLOWED: dict[str, tuple[int, str]] = {
    "auditor/agent_box.py": (1, "no request: the boxed session's MCP config file, which names the header its client "
                                "sends to the audit API"),
    "auditor/awaiting_evidence.py": (1, _NOT_MOVED),
    "auditor/bombadil.py": (1, _NOT_MOVED),
    "auditor/fixer_proxy.py": (1, _NOT_MOVED),
    "auditor/llm_client.py": (2, _NOT_MOVED),
    "auditor/merge_bot.py": (1, _NOT_MOVED),
    "auditor/outside_models.py": (3, _NOT_MOVED),
    "auditor/pack_loop.py": (1, _NOT_MOVED),
    "auditor/pr_intel.py": (1, _NOT_MOVED),
    "auditor/service_checks.py": (1, _NOT_MOVED),
    "auditor/topology_public.py": (1, _NOT_MOVED),
    "conductor/llm.py": (2, _NOT_MOVED),
    "scripts/check_pack_awareness.py": (1, _NOT_MOVED),
    "semantic/embedding_index.py": (1, _NOT_MOVED),
}


def _is_credential(node: ast.AST | None) -> bool:
    return (isinstance(node, ast.Constant) and isinstance(node.value, str)
            and node.value.lower() in CREDENTIAL_HEADERS)


def findings(path: Path) -> list[int]:
    """The line of every credential header *path* writes by hand, one entry per header."""
    out: list[int] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Dict):
            out += [k.lineno for k in node.keys if _is_credential(k)]
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and _is_credential(node.slice):
            out.append(node.lineno)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _SETTERS
              and node.args and _is_credential(node.args[0])):
            out.append(node.lineno)
    return sorted(out)


def repo_files() -> list[Path]:
    return sorted(p for p in tree.repo_files("*.py", root=REPO)
                  if not SKIP_DIRS.intersection(p.relative_to(REPO).parts[:-1])
                  and p.relative_to(REPO).as_posix() != HELPER)


def _expected(name: str) -> list[int]:
    """Lines of fixture *name*, once per ``header`` in their ``# expect:`` comment."""
    return [i for i, line in enumerate((FIXTURES / name).read_text(encoding="utf-8").splitlines(), 1)
            for word in line.partition("# expect:")[2].split() if word == "header"]


def test_fires_on_the_positive_fixture() -> None:
    got = findings(FIXTURES / "unguarded.py")
    assert got == _expected("unguarded.py") and len(got) == 9, got


def test_silent_on_the_negative_fixture() -> None:
    assert findings(FIXTURES / "guarded.py") == []


@functools.cache  # one scan for the tests that read it
def _repo_hits() -> dict[str, list[int]]:
    files = repo_files()
    assert len(files) > 100, "the scan found too few files: REPO moved?"
    return {f.relative_to(REPO).as_posix(): got for f in files if (got := findings(f))}


def test_repo_gives_a_request_its_credential_only_through_the_helper() -> None:
    over = {path: hits for path, hits in _repo_hits().items() if len(hits) > ALLOWED.get(path, (0, ""))[0]}
    assert over == {}, ("build the header with auditor.http_credential (with_bearer, with_header, request): it "
                        "judges the URL first")


def test_every_allowed_header_is_still_there_and_says_why() -> None:
    hits = _repo_hits()
    for path, (count, why) in ALLOWED.items():
        assert len(hits.get(path, [])) == count, f"{path}: lower or drop its ALLOWED entry"
        assert len(why) >= 20, f"{path}: say why this header is written by hand"


def test_the_suite_rule_runs_in_ci_with_nothing_grandfathered() -> None:
    base = json.loads((REPO / ".suite-rules-baseline.json").read_text(encoding="utf-8"))
    assert SUITE_RULE in base["rules"], f"the suite-rules baseline doesn't record {SUITE_RULE}"
    kept = [f"{e['rule']} {e['path']}" for e in base["entries"] if e["rule"] == SUITE_RULE]
    assert kept == [], "compare the secret with hmac.compare_digest instead of baselining it"
