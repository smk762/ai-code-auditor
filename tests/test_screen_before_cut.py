"""Text cut from a repo's file is screened before the cut (``auditor/secret_screen.py``): lines from the middle of a
private key can't be told from other text once its header is gone. And a token's end is found in linear time."""
from __future__ import annotations

import base64
import importlib.util
import random
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor import secret_screen
from auditor.agent_pack import read_code_snippet

HEAD, FOOT = ("-----" + word + " RSA PRIVATE KEY-----" for word in ("BEGIN", "END"))
KEY = "\n".join([HEAD, *(f"EXAMPLEfakeKEYbody{n:03}" * 3 for n in range(200)), FOOT])
TEXT = f'import os\n\nKEY = """{KEY}"""\n\n\ndef widget_total():\n    return 1\n'
CITED = "a [conf.py:L100-L102] b [conf.py:L203-L208]"  # inside the key, and from its end into the code after it


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "demo"
    root.mkdir()
    (root / "conf.py").write_text(TEXT)
    return root


def _clean(shown: str) -> None:
    assert "fakeKEY" not in shown and "def widget_total():" in shown


def test_the_security_missions_excerpts(repo: Path) -> None:
    from conductor.missions import scanner_excerpts

    _clean(scanner_excerpts(repo, [SimpleNamespace(source="semgrep", type="", file_path="conf.py", line=n)
                                   for n in (100, 207)]))


def test_the_code_a_wiki_page_cites(repo: Path) -> None:
    from wiki import citations

    shown = citations.cited_code(CITED, repo)
    _clean(shown)
    assert "  207| def widget_total():" in shown  # line numbers hold


def test_the_code_a_wiki_eval_page_cites(repo: Path) -> None:
    spec = importlib.util.spec_from_file_location("wiki_eval_cut", Path(__file__).parents[1] / "scripts" / "wiki_eval.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _clean(module.cited_code(CITED, SimpleNamespace(name="demo", path=str(repo), subpath="")))


def test_the_code_an_issue_names(repo: Path) -> None:
    from auditor import issues_audit

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args], check=True,
                       capture_output=True)

    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "x")
    git("update-ref", "refs/remotes/origin/dev", "HEAD")
    shown = issues_audit.Dev(repo).code(["conf.py"], ["body100", "widget_total"])  # a name can match inside a key
    _clean(shown)
    assert "where body100 appears: \nconf.py:104:\n" in shown + "\n"


def test_the_texts_an_issue_prompt_cuts(repo: Path) -> None:
    from auditor import issues_audit

    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    (repo / "odd.txt").write_bytes(b"a\rb\nneedle here\r\n")
    (repo / "blob.bin").write_bytes(b"\0 needle_two\n")
    for args in (["add", "-A"], ["commit", "-qm", "x"], ["update-ref", "refs/remotes/origin/dev", "HEAD"]):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args], check=True)
    dev = issues_audit.Dev(repo)
    long = f"{KEY}\n" + "word " * (issues_audit.MAX_COMMENTS // 5 - 300)  # the cut falls inside the key
    issue = {"number": 1, "title": "t", "body": "b", "created_at": "2026-12-01T00:00:00Z", "labels": []}
    said = [{"body": long, "author_association": "OWNER"}]
    prompt = issues_audit.build(issue, said, [], dev).prompt
    assert "fakeKEY" not in prompt and "word word" in prompt
    code = dev.code([], ["needle", "needle_two"])
    assert "odd.txt:2:needle here\n" in code and "blob.bin: a binary file" in code  # git's own line number


@pytest.mark.parametrize("line", [4, 100, 203])
def test_a_packs_snippet_holds_no_part_of_a_key(repo: Path, line: int) -> None:
    shown = read_code_snippet(repo, "conf.py", line)
    assert "fakeKEY" not in shown and f"{line:>5}| " in shown


def test_a_packs_snippet_that_holds_a_whole_key_is_quoted_as_it_is(repo: Path) -> None:
    """The pack reports that key itself, and code agents copy is not rewritten (``secret_screen``, task 3)."""
    small = f'a = 1\nKEY = """{HEAD}\n{"EXAMPLEfakeKEYbody" * 3}\n{FOOT}"""\nb = 2\n'
    (repo / "conf.py").write_text(small)
    shown = read_code_snippet(repo, "conf.py", 3)
    assert [ln.partition("| ")[2] for ln in shown.splitlines()] == small.splitlines()


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _every_cut(text: str) -> list[list[int]]:
    """Where each token in *text* starts and ends, trying every cut: what the screen did before, in quadratic time."""
    from detect_secrets.plugins.jwt import JwtTokenDetector

    out: list[list[int]] = []
    for m in JwtTokenDetector.denylist[0].finditer(text):
        tail = m.end()
        while tail < len(text) and (text[tail].isalnum() or text[tail] in "_-.+/="):
            tail += 1
        cuts = [tail, *(i for i in range(tail - 1, m.end() - 1, -1) if text[i] in "./+="), m.end()]
        if (end := next((c for c in cuts if JwtTokenDetector.is_formally_valid(text[m.start():c])), None)) is None:
            continue
        if out and m.start() < out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([m.start(), end])
    return out


def test_a_tokens_end_is_where_trying_every_cut_finds_it() -> None:
    rng = random.Random(7)
    head = _b64('{"a":1}')
    pieces = [head, _b64('{"alg":"HS256"}'), base64.b64encode('{"b":"ÿþ?>~~ÿ"}'.encode()).decode(), _b64("{}  "), "eyJ",
              _b64("12"), "abc", "ab", "a", "", "=", "==", "/", "+", "-", "path", "AAAA", "ICAg"]
    found = 0
    # a second token that starts in the part where the first one ends
    texts = [f"{head}.{head}.ab=/{head}.{head}.c2ln", f"{head}.e30.IA/{_b64('{"alg":"HS256"}')}==.bnVsbA"]
    for _ in range(20_000):
        text = head if rng.random() < 0.6 else ""
        texts.append(text + "".join(rng.choice([".", ".", "", "/", "+", "=", " "]) + rng.choice(pieces) for _ in range(rng.randint(1, 12))))
    for text in texts:
        out, pos = "", 0
        want = _every_cut(text)
        for start, end in want:
            out, pos = out + text[pos:start] + "<secret:jwt>", end
        got = secret_screen.screen_text(text, cache=False).text
        # a full stop right after a token may be on either side of its end
        assert got.replace("<secret:jwt>.", "<secret:jwt>") == (out + text[pos:]).replace("<secret:jwt>.", "<secret:jwt>"), text
        found += len(want)
    assert found > 1000


def test_a_token_nested_too_deep_to_read_is_hidden_and_stops_nothing(repo: Path) -> None:
    from conductor.missions import scanner_excerpts

    (repo / "deep.py").write_text("x = 1\n" * 300 + _b64('{"a":' + "[" * 100_000) + ".e30.c2ln\n")
    assert "x = 1" in scanner_excerpts(repo, [SimpleNamespace(source="semgrep", type="", file_path="deep.py", line=5)])
    assert secret_screen.find((repo / "deep.py").read_text(), cache=False)[0].kind == "jwt"


@pytest.mark.parametrize("tail", [".a" * 20_000 + ".", ".a" + "/a" * 20_000, "." + "a=" * 20_000, ".eyJhIjoxfQ" * 4000 + "/a",
                                  ".eyJhIjoxfQ" * 450 + ".a" + ".abcd" * 1000])
def test_a_long_token_is_screened_in_linear_time(tail: str) -> None:
    head = _b64('{"a":1}')
    start = time.perf_counter()
    assert secret_screen.screen_text(f"{head}.{head}{tail}", cache=False).hits[0].kind == "jwt"
    assert time.perf_counter() - start < 5  # the last, 10 KB, took 18 s when every cut was tried
