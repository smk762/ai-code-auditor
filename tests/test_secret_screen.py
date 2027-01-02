"""Committed credentials never reach a model request (#759 task 1, auditor/secret_screen.py).

A fixture file carries obviously fake decoys (documentation examples, built by concatenation so no scanner flags this
file); every entry point that sends scanned-repo text is driven through a fake client, and no decoy may appear in
anything the fake records. Line counts hold, and ordinary code goes through byte for byte. No network, no model."""
from __future__ import annotations

import json
import logging
import sys
import tomllib
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from auditor import secret_screen
from auditor.config import ModelProviderConfig, RepoConfig
from auditor.contracts import CodeUnit
from auditor.llm_client import BatchQueue, LLMClient
from tests.fake_sdk import FakeSDK

ROOT = Path(__file__).resolve().parents[1]

# Decoys: well-known documentation examples or plainly fake values. Split so this file holds none whole.
AWS_ID = "AKIA" + "IOSFODNN7EXAMPLE"
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "EXAMPLEKEY"
GITHUB = "ghp_" + "EXAMPLEexample0123456789EXAMPLEexam"[:36].ljust(36, "x")
SLACK = "xoxb-" + "123456789012-1234567890123-" + "examplefakeexample"
STRIPE = "sk_" + "live_" + "EXAMPLEfakeEXAMPLEfake00"
URL_PASSWORD = "Ex4mpleFakePassw0rd"
JWT = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" + "."
       + "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ" + "."
       + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c")
KEY_LINES = ["MIIEowIBAAKCAQEA" + "EXAMPLEfakeKEYbody" * 3, "Zm9vYmFyEXAMPLEfakeKEYbodyZm9vYmFy" * 2,
             "EXAMPLEfakeKEYbodyEXAMPLEfakeKEYbody=="]
PEM = ("-----BEGIN " + "RSA PRIVATE KEY-----\n" + "\n".join(KEY_LINES) + "\n-----END " + "RSA PRIVATE KEY-----")
# This project's own providers' key formats (built-in patterns; detect-secrets 1.5.0 has none of them).
GITHUB_PAT = "github_" + "pat_" + "11EXAMPLE0fakeEXAMPLE0" + "_" + ("fakeEXAMPLE0" * 5)[:59]
ANTHROPIC = "sk-" + "ant-api03-" + ("EXAMPLEfakeKEY" * 7)[:93] + "AA"
GOOGLE = "AI" + "za" + ("SyEXAMPLEfake" * 3)[:35]
XAI = "xai" + "-" + ("EXAMPLEfake0" * 7)[:80]
OPENAI_PROJECT = "sk-" + "proj-" + ("EXAMPLEfake0_-" * 9)[:120]
EMPTY_USER_PASSWORD = "Ex4mpleRedisPassw0rd"
# What must never be sent: the values themselves (a placeholder keeps the code around them).
DECOYS = [AWS_ID, AWS_SECRET, GITHUB, SLACK, STRIPE, URL_PASSWORD, JWT, *KEY_LINES,
          GITHUB_PAT, ANTHROPIC, GOOGLE, XAI, OPENAI_PROJECT, EMPTY_USER_PASSWORD]

SECRETS_FILE = f'''"""Settings for the demo service."""
import os

AWS_ACCESS_KEY_ID = "{AWS_ID}"
aws_secret_access_key = "{AWS_SECRET}"
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "{GITHUB}")
SLACK = "{SLACK}"
stripe_key = "{STRIPE}"
DB_URL = "postgres://app:{URL_PASSWORD}@db.internal/app"
SESSION = "{JWT}"
SIGNING_KEY = """
{PEM}
"""
GH_PAT = "{GITHUB_PAT}"
ANTHROPIC_API_KEY = "{ANTHROPIC}"
GEMINI_API_KEY = "{GOOGLE}"
XAI_API_KEY = "{XAI}"
OPENAI_API_KEY = "{OPENAI_PROJECT}"
CACHE_URL = "redis://:{EMPTY_USER_PASSWORD}@cache:6379/0"


def connect(url=DB_URL):
    return url.split("@", 1)[-1]
'''

# Code that looks near a credential and is none: it must come back byte for byte.
ORDINARY = '''import hashlib
import uuid

HEADER = "-----BEGIN RSA PRIVATE KEY-----"
FOOTER = "-----END RSA PRIVATE KEY-----"
TEMPLATE = "postgres://{user}:{password}@{host}/{db}"
ENV_TEMPLATE = "redis://:${REDIS_PASSWORD}@cache:6379"
DOC = "Drop the userinfo: https://user:password@host -> https://***@host; also https://u:p@h and docker://alpine:3@sha"
SHA = "3f786850e387550fdab836ed7e6dc881de23001b"
DIGEST = hashlib.sha256(b"x").hexdigest()
ID = uuid.UUID("12345678-1234-5678-1234-567812345678")
BLOB = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
password = os.environ["PASSWORD"]
xai_client = make_xai_client(model="xai-grok-4", key_env="XAI_API_KEY")
FAKE = "AIzaTest"
DOC_KEYS = "keys look like sk-ant-..., github_pat_..., AIza... and xai-..."
IS_PAT = token.startswith("github_pat_") or token.startswith("sk-ant-")
SLOTS = ["redis://:@cache", "redis://:{pw}@cache", "redis://:password@host", "amqp://:%s@mq", "redis://:x@h"]


def is_private_key(text):
    return text.strip().startswith(HEADER) and FOOTER in text
'''


def _unit(text: str = SECRETS_FILE, repo: str = "demo") -> CodeUnit:
    return CodeUnit(id=f"{repo}:settings.py:module", repo=repo, file_path=f"/m/{repo}/settings.py", symbol="module",
                    kind="module", language="python", start_line=1, end_line=text.count("\n") + 1, raw_text=text)


def _leaks(recorded: Any) -> list[str]:
    blob = json.dumps(recorded, default=repr)
    return [d for d in DECOYS if d in blob or json.dumps(d)[1:-1] in blob]


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "spend.db"))
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE", "0")
    monkeypatch.delenv("AI_AUDIT_SPEND_LANE", raising=False)
    secret_screen._screen.cache_clear()


# ── the screen itself ────────────────────────────────────────────────────────

def test_every_decoy_is_replaced_by_its_typed_placeholder_and_every_line_keeps_its_number() -> None:
    out = secret_screen.screen_text(SECRETS_FILE)
    assert _leaks(out.text) == []
    assert out.text.count("\n") == SECRETS_FILE.count("\n")
    kinds = {h.kind for h in out.hits}
    assert kinds == {"aws-key", "github-token", "slack-token", "stripe-key", "url-password", "jwt", "private-key",
                     "github-pat", "anthropic-key", "google-api-key", "xai-key", "openai-key"}
    assert 'CACHE_URL = "redis://:<secret:url-password>@cache:6379/0"' in out.text
    for before, after in zip(SECRETS_FILE.splitlines(), out.text.splitlines(), strict=True):
        if not any(d in before for d in DECOYS) and "PRIVATE KEY" not in before:
            assert after == before  # only the lines holding a value change
    assert 'AWS_ACCESS_KEY_ID = "<secret:aws-key>"' in out.text
    assert "postgres://app:<secret:url-password>@db.internal/app" in out.text
    # each hit names the line its value was on, and never the value
    lines = SECRETS_FILE.splitlines()
    for h in out.hits:
        assert h.kind and not any(d in repr(h) for d in DECOYS)
        assert any(d in lines[h.line - 1] for d in DECOYS) or "BEGIN" in lines[h.line - 1]
    assert secret_screen.screen_text(out.text).text == out.text  # screening twice changes nothing


def test_ordinary_code_is_unchanged_byte_for_byte() -> None:
    out = secret_screen.screen_text(ORDINARY)
    assert out.text == ORDINARY and out.hits == ()
    assert secret_screen.screen_request({"messages": [{"role": "user", "content": ORDINARY}]}) == \
        {"messages": [{"role": "user", "content": ORDINARY}]}


def test_a_key_cut_off_inside_its_block_is_still_replaced_to_the_end_of_its_lines() -> None:
    cut = "x = 1\n" + PEM.split("-----END")[0] + "y = 2\n"
    out = secret_screen.screen_text(cut)
    assert _leaks(out.text) == [] and out.text.count("\n") == cut.count("\n")
    assert out.text.endswith("y = 2\n") and out.text.startswith("x = 1\n<secret:private-key>")


def test_a_key_in_a_one_line_string_literal_is_replaced() -> None:
    literal = 'KEY = "' + PEM.replace("\n", "\\n") + '"\nok = True\n'
    out = secret_screen.screen_text(literal)
    assert _leaks(out.text) == [] and out.text == 'KEY = "<secret:private-key>"\nok = True\n'


def test_a_key_in_a_numbered_excerpt_or_escaped_twice_is_replaced() -> None:
    numbered = "\n".join(f"{i:>5}| {line}" for i, line in enumerate(SECRETS_FILE.splitlines(), 1))
    nested = json.dumps({"env": json.dumps({"private_key": PEM + "\n"})})
    for text in (numbered, nested, PEM.replace("\n", "\\\\n")):
        out = secret_screen.screen_text(text)
        assert _leaks(out.text) == [] and out.text.count("\n") == text.count("\n")
        assert "private-key" in {h.kind for h in out.hits}


def test_a_key_in_a_diff_a_comment_or_with_escaped_slashes_is_replaced() -> None:
    lines = PEM.splitlines()
    for text in ("".join(f"-{ln}\n" for ln in lines), "".join(f"+{ln}\n" for ln in lines),
                 "".join(f"# {ln}\n" for ln in lines), "".join(f" * {ln}\n" for ln in lines),
                 "".join(f"-{ln}\n" for ln in lines[:3]), json.dumps(PEM).replace("/", "\\/")):
        out = secret_screen.screen_text(text)
        assert _leaks(out.text) == [] and out.text.count("\n") == text.count("\n")
        assert [h.kind for h in out.hits] == ["private-key"]


def test_a_percent_encoded_url_password_is_replaced_and_a_printf_slot_is_not() -> None:
    out = secret_screen.screen_text(f"DB = 'postgres://app:{URL_PASSWORD[:6]}%40{URL_PASSWORD[6:]}@db/app'")
    assert URL_PASSWORD[6:] not in out.text and [h.kind for h in out.hits] == ["url-password"]
    slots = "A = 'postgres://app:%s@db/app' % pw\nB = 'postgres://app:%(pw)s@db/app'\n"
    assert secret_screen.screen_text(slots).text == slots


def test_a_url_password_holding_sub_delimiters_is_replaced_with_or_without_a_user() -> None:
    # RFC 3986 lets a password hold ``!$&'()*+,;=`` and ``:`` unencoded; neither detector matched one that did.
    for pw in ("Xk9p&Q2m+Zr=", "Xk9p!Q2m;Zr", "Xk9p*Q2m,Zr(1)", "Xk9p:Q2m+Zr"):
        for url in (f"redis://:{pw}@cache:6379/0", f"https://user:{pw}@host/", f"amqp://svc.user:{pw}@mq"):
            out = secret_screen.screen_text(f'URL = "{url}"\n')
            assert pw not in out.text and "<secret:url-password>@" in out.text, url
            assert [h.kind for h in out.hits] == ["url-password"], url


def test_a_url_password_holding_a_slots_character_is_replaced() -> None:
    # ``$``, ``{``, ``}`` and ``%`` mark a slot only as a whole one: a literal password may hold any of them
    for pw in ("Xk9p$Q2mZr", "Xk9p{Q2mZr", "Xk9p}Q2mZr", "Xk9p$Q2m{Zr!", "$Xk9p-Q2m!Zr", "Xk9p%Q2mZr", "Xk9pQ2mZr$",
               "Xk9pQ2mZr${SUFFIX}"):
        for url in (f"redis://:{pw}@cache:6379/0", f"https://user:{pw}@host/"):
            out = secret_screen.screen_text(f'URL = "{url}"\n')
            assert pw not in out.text and [h.kind for h in out.hits] == ["url-password"], url


def test_a_url_password_made_of_slots_is_left() -> None:
    for pw in ("$PW", "${PW}", "${PW:-}", "$(get_pw)", "{pw}", "{{pw}}", "${{secrets.PW}}", "{cfg.db.pw!r}", "%s", "%(pw)s",
               "%PW%", "$PW$SUFFIX", "${ENV}-${PW}", "{env}_{pw}", "$1", "$env:PW", "<pw>", "<your-password>", "$cfg.pw",
               "dev-${PW}", "{a:{w}}", "%DB_PASSWORD%", "%%DB_PW%%", "%database.password%", "%env(DB_PASSWORD)%",
               "%(db.password)s", "$$PASSWORD", "$${PASSWORD}", "$(get_pw(x))",
               "$($cred.GetNetworkCredential().Password)"):
        for url in (f"redis://:{pw}@cache:6379/0", f"https://user:{pw}@host/"):
            text = f'URL = "{url}"\n'
            assert secret_screen.screen_text(text).text == text, url


def test_a_url_password_of_many_slots_is_screened_in_linear_time() -> None:
    import time
    start = time.perf_counter()
    for pw in ("$a_" * 5_000 + "!", "$a._" * 5_000 + "!", "{" * 20_000 + "}" * 20_000, "$(" * 20_000, "%a(" * 20_000):
        assert secret_screen.screen_text(f"https://u:{pw}@h").hits, pw[:4]
    assert time.perf_counter() - start < 5  # 24 slots joined by ``_`` took seconds, and each one more doubled it


def test_a_url_ending_at_a_quote_or_an_escape_keeps_the_code_after_it() -> None:
    # the password run stops where code would end the URL: no later ``@`` (an email) pulls the code between into it
    for text in ("fetch('http://localhost:3000');email='a@b.c'", "['http://h:8000','admin@x.com']",
                 "`http://h:81`+'x@y'", "<a href=http://h:1>a@b</a>",
                 json.dumps('BASE = f"http://localhost:{PORT}"\n\n@app.get("/x")'), r'f"http://{h}:{p}\nadmin@x.com"',
                 r'printf("http://%s:%s\nadmin@x.com", h, p)',
                 "redis://:${REDIS_PASSWORD}@cache", "postgres://{user}:{password}@{host}", "amqp://%s:%s@%s",
                 "postgresql://user:<password>@host", "http://host:8080@evil.com"):
        out = secret_screen.screen_text(text)
        assert out.text == text and not out.hits, text
    # no whole slot stands alone before the quote: still a value
    for pw in ('Xk9p"Q2mZr', 'Xk9p{a}"Q2mZr', '--"Xk9pQ2mZr', "Xk9p<Q2mZr"):
        assert pw not in secret_screen.screen_text(f"https://user:{pw}@host").text, pw


def test_a_jwt_followed_by_a_path_or_a_full_stop_is_replaced() -> None:
    for text in (f"https://x/verify/{JWT}/a", f"see {JWT}.x for details", f"token {JWT}."):
        out = secret_screen.screen_text(text)
        assert _leaks(out.text) == [] and [h.kind for h in out.hits] == ["jwt"]


def test_a_provider_key_after_an_escape_or_a_percent_encoded_character_is_replaced() -> None:
    for key in (GITHUB_PAT, ANTHROPIC, GOOGLE, XAI, OPENAI_PROJECT):
        for text in (json.dumps(f"A=1\n{key}\n"), json.dumps(json.dumps(f"A=1\n\t{key}")), f"q=%3D{key}&x=1"):
            out = secret_screen.screen_text(text)
            assert _leaks(out.text) == [] and len(out.hits) == 1, text[:20]


def test_a_long_run_of_letters_is_screened_in_linear_time() -> None:
    import time
    start = time.perf_counter()
    assert secret_screen.screen_text("a" * 200_000 + "\n").hits == ()
    assert time.perf_counter() - start < 5  # an unbounded URL scheme took ~25 s here


def test_an_aws_secret_key_after_its_name_or_its_key_id_is_replaced() -> None:
    for text in (f"AWS_SECRET_ACCESS_KEY={AWS_SECRET}\n", f"aws_secret_access_key: {AWS_SECRET}",
                 f'new S3Client({{credentials: {{accessKeyId: "{AWS_ID}", secretAccessKey: "{AWS_SECRET}"}}}})',
                 f'credentials.NewStaticCredentials("{AWS_ID}", "{AWS_SECRET}", "")',
                 f'new BasicAWSCredentials("{AWS_ID}", "{AWS_SECRET}");',
                 json.dumps({"AccessKeyId": AWS_ID, "SecretAccessKey": AWS_SECRET})):
        out = secret_screen.screen_text(text)
        assert _leaks(out.text) == [] and {h.kind for h in out.hits} == {"aws-key"}, text[:30]
    digest = "da39a3ee5e6b4b0d3255bfef95601890afd80709"  # a hex digest near a key ID is not a secret key
    assert digest in secret_screen.screen_text(f'{AWS_ID} at "{digest}"').text
    unset = 'aws_secret_access_key = os.environ["AWS_SECRET_ACCESS_KEY"]'
    assert secret_screen.screen_text(unset).text == unset


def test_a_key_in_grep_output_or_with_header_fields_in_an_escaped_string_is_replaced() -> None:
    lines = PEM.split("\n")
    grep = "\n".join(f"keys/id_rsa:{n}:{line}" for n, line in enumerate(lines, 1))
    encrypted = "\n".join([lines[0], "Proc-Type: 4,ENCRYPTED", "DEK-Info: AES-128-CBC,AB12CD34EF56AB12", "",
                           *lines[1:]])
    pgp = ("-----BEGIN " + "PGP PRIVATE KEY BLOCK-----\nVersion: GnuPG v2\n\n" + "\n".join(KEY_LINES)
           + "\n-----END " + "PGP PRIVATE KEY BLOCK-----")
    for text in (grep, json.dumps({"key": encrypted}), json.dumps(json.dumps({"key": encrypted})),
                 json.dumps({"key": pgp})):
        out = secret_screen.screen_text(text)
        assert _leaks(out.text) == [] and [h.kind for h in out.hits] == ["private-key"], text[:30]
        assert out.text.count("\n") == text.count("\n")


@pytest.mark.parametrize("first, rest", [
    ("{p}:", "{p}:"), ("{p}-", "{p}-"),                # a match on every line, or context lines
    ("{p}:", "{p}-"), ("{p}:{n}:", "{p}-{n}-"),        # the header matched, the body is its context
    ("{p}-{n}-", "{p}-{n}-"), ("{n}:", "{n}-"),
])
def test_a_key_behind_any_grep_prefix_is_replaced(first: str, rest: str) -> None:
    lines = [(rest if n > 9 else first).format(p="keys/v2-prod-1/id-12.pem", n=n) + ln
             for n, ln in enumerate(PEM.splitlines(), 9)]
    whole = "before\n" + "\n".join(lines) + "\nafter"
    cut = "before\n" + "\n".join(lines[:-1]) + "\n"
    for text in (whole, cut, json.dumps({"out": whole}), json.dumps(json.dumps({"out": whole}))):
        out = secret_screen.screen_text(text)
        assert _leaks(out.text) == [] and [h.kind for h in out.hits] == ["private-key"], text[:60]
        assert out.text.count("\n") == text.count("\n") and "before" in out.text
    assert secret_screen.screen_text(whole).text.endswith("\nafter")


def test_a_header_behind_a_prefix_with_no_key_after_it_is_not_a_hit() -> None:
    head = PEM.splitlines()[0]
    for text in (f"a.py:{head}\na.py:def load(path):\na.py-    return 1\n", f"see the key: {head}\nthen call load()\n",
                 f"a.py:3:{head}\nb.py:4:def load(path):\n"):
        assert secret_screen.screen_text(text).text == text


def test_many_headers_behind_long_prefixes_are_screened_quickly() -> None:
    import time
    # bare header lines (no key body, so no finding) then one real key: the key must still be found, fast
    text = (":1-2" * 300 + PEM.splitlines()[0] + "\n") * 200 + PEM + "\n"
    start = time.perf_counter()
    screened = secret_screen.screen_text(text, cache=False)
    assert time.perf_counter() - start < 5
    assert PEM not in screened.text and len(screened.hits) >= 1


def test_a_long_line_of_double_slashes_is_screened_in_linear_time() -> None:
    import time
    start = time.perf_counter()
    assert secret_screen.screen_text("//" * 100_000 + "\n").hits == ()
    assert time.perf_counter() - start < 5  # detect-secrets' npm pattern took ~15 s here
    npmrc = "//registry.npmjs.org/:_authToken=" + "npm_" + "EXAMPLEfake0" * 3
    assert secret_screen.screen_text(npmrc).text == "//registry.npmjs.org/:_authToken=<secret:npm-token>"


def test_a_request_payload_is_copied_not_changed_and_protocol_fields_are_kept() -> None:
    params = {"model": "m", "max_tokens": 10, "messages": [
        {"role": "user", "content": [{"type": "text", "text": SECRETS_FILE, "cache_control": {"type": "ephemeral"}}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "tu1", "name": "read_file", "input": {}}]}]}
    before = json.dumps(params)
    out = secret_screen.screen_request(params)
    assert json.dumps(params) == before  # the caller's object is untouched
    assert _leaks(out) == [] and out["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert out["messages"][1] == params["messages"][1] and out["model"] == "m"


def test_a_dict_key_is_screened_like_a_value() -> None:
    # pack-ai-code-auditor-fcd012f841: keys were copied verbatim, so a credential used as a key went out whole
    params = {"model": "m", "messages": [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "tu1", "content": "ok"},
        {"type": "tool_use", "id": "tu2", "name": "lookup", "input": {GITHUB: "owner", "path": "a.py"}}]}]}
    out = secret_screen.screen_request(params)
    assert _leaks(out) == []  # json.dumps writes the keys too
    assert out["messages"][0]["content"][1]["input"]["path"] == "a.py" and out["model"] == "m"


def test_the_log_names_kinds_and_counts_never_a_value(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        secret_screen.screen_request([{"role": "user", "content": SECRETS_FILE}], where="demo")
    assert "screen: replaced" in caplog.text and "aws-key x2" in caplog.text and "(demo)" in caplog.text
    assert _leaks(caplog.text) == []


def test_the_same_text_is_screened_the_same_way_so_cached_prefixes_stay_identical() -> None:
    c = _anthropic_client(lambda **kw: None, briefing=f"## Repo Context\nadmin url postgres://a:{URL_PASSWORD}@h/x")
    first = c.request_params(c.build_prompt_blocks(_unit(), "/m/demo"))["messages"][0]["content"]
    other = c.request_params(c.build_prompt_blocks(_unit(ORDINARY), "/m/demo"))["messages"][0]["content"]
    assert _leaks(first) == [] and _leaks(other) == []
    # the whole prefix up to the last cache breakpoint is the cached part: every block in it must match, not only the
    # marked ones
    stop = max(i for i, b in enumerate(first) if "cache_control" in b) + 1
    assert first[:stop] == other[:stop] and len(first[:stop]) >= 2
    assert "<secret:url-password>" in other[1]["text"]


# ── fail closed ──────────────────────────────────────────────────────────────

def test_without_the_detector_the_screen_refuses_and_says_why(no_detector: None) -> None:
    assert not secret_screen.available()
    with pytest.raises(secret_screen.ScreenUnavailable, match="detect-secrets is not installed"):
        secret_screen.screen_text(ORDINARY)


def test_without_the_detector_no_request_is_sent(no_detector: None, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []
    c = _anthropic_client(lambda **kw: sent.append(kw))
    assert c.analyze_code(_unit(), "/m/demo") is not None and sent == []  # refused: heuristics only
    from conductor import llm as cl

    _fake_litellm(monkeypatch, sent)
    with pytest.raises(secret_screen.ScreenUnavailable):
        cl.completion([{"role": "user", "content": SECRETS_FILE}], model="anthropic/claude-opus-5-5")
    assert sent == []


def test_the_detector_is_pinned_and_the_installed_one_is_the_pin() -> None:
    from detect_secrets.__version__ import VERSION

    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    (pin,) = [d for d in deps if d.startswith("detect-secrets")]
    assert pin.startswith("detect-secrets==")
    locked = {p["name"]: p["version"] for p in tomllib.loads((ROOT / "uv.lock").read_text())["package"]}
    assert pin.split("==")[1] == locked["detect-secrets"] == VERSION
    assert secret_screen.available()


# ── every entry point: nothing a fake client records holds a decoy ───────────

def _anthropic_client(create, briefing: str = "## Repo Context\n**demo**") -> LLMClient:
    c = LLMClient(provider_config=ModelProviderConfig(provider="anthropic", model="claude-haiku-5-5", endpoint=""),
                  repo_briefing=briefing)

    def recorded(**kw: Any) -> Any:
        create(**kw)
        return SimpleNamespace(usage=SimpleNamespace(input_tokens=1, output_tokens=1), stop_reason="end_turn",
                               model=kw["model"], content=[SimpleNamespace(type="text", text="[]")])

    c._anthropic = SimpleNamespace(messages=SimpleNamespace(create=recorded))
    return c


def test_scan_sync_anthropic() -> None:
    sent: list[dict[str, Any]] = []
    c = _anthropic_client(lambda **kw: sent.append(kw))
    c.analyze_code(_unit(), "/m/demo")
    assert len(sent) == 1 and _leaks(sent) == []
    text = "".join(b["text"] for b in sent[0]["messages"][0]["content"])
    assert text.count("\n") == c.build_prompt(_unit(), "/m/demo").count("\n")


@pytest.mark.parametrize("provider", ["openai-compatible", "ollama"])
def test_scan_sync_other_providers(provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import auditor.llm_client as lc

    sent: list[dict[str, Any]] = []
    urls: list[str] = []
    endpoint = "http://127.0.0.1:9/v1/chat/completions"
    # each provider answers in its own wire shape: an OpenAI-compatible server returns choices, not Ollama's "response"
    chat = {"choices": [{"message": {"content": "[]"}, "finish_reason": "stop"}]}
    ollama = {"response": "[]"}

    def post(url: str, json: dict[str, Any], headers: dict[str, str], timeout: float) -> Any:
        sent.append(json)
        urls.append(url)
        body = chat if provider == "openai-compatible" else ollama
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)

    monkeypatch.setattr(lc.requests, "post", post)
    c = LLMClient(provider_config=ModelProviderConfig(provider=provider, model="m", endpoint=endpoint))
    c._local_ollama = False  # no GPU lease in a test
    assert c.analyze_code(_unit(), "/m/demo") == []  # the answer parses to no findings, through the provider's shape
    assert len(sent) == 1 and _leaks(sent) == [] and urls == [endpoint]  # sent once, to the configured endpoint


def test_scan_audit_lane_batch() -> None:
    import auditor.batch_review as br

    batches: list[Any] = []
    c = _anthropic_client(lambda **kw: pytest.fail("a queued review calls nothing now"))
    c._anthropic.messages.batches = SimpleNamespace(create=lambda requests: batches.append(requests)
                                                    or SimpleNamespace(id="msgbatch_1"))
    c._anthropic = FakeSDK(c._anthropic.messages)
    c.cache = SimpleNamespace(add_batch=lambda *a, **k: None, get=lambda *a: None)
    c.batch_queue = BatchQueue()
    c.analyze_code(_unit(), "/m/demo")
    assert br.submit_queue(c, c.batch_queue) == "msgbatch_1"
    assert len(batches) == 1 and _leaks(batches) == []


def test_scan_nightly_batch_prefetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import anthropic

    import auditor.batch_review as br

    monkeypatch.setenv("AI_AUDIT_LLM_CACHE", "1")
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("AI_AUDIT_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_AUDIT_LLM_MODEL", "claude-haiku-5-5")
    monkeypatch.setattr(br, "resolve_scan_root", lambda repo: tmp_path / repo.name)
    monkeypatch.setattr(br, "scan_repo", lambda repo: [repo.name])
    monkeypatch.setattr(br, "extract_code_units", lambda name, f: [_unit(repo=name)])
    monkeypatch.setattr(br, "build_repo_briefing", lambda name, root: f"## Repo Context\n**{name}**")
    submitted: list[Any] = []
    batches = SimpleNamespace(create=lambda requests: submitted.extend(requests) or SimpleNamespace(id="b1"),
                              retrieve=lambda bid: SimpleNamespace(processing_status="ended"),
                              results=lambda bid: [])
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: FakeSDK(SimpleNamespace(batches=batches)))
    br.prefetch_reviews([RepoConfig(name="demo", path=str(tmp_path / "demo"))])
    assert len(submitted) == 1 and _leaks(submitted) == []


def _fake_litellm(monkeypatch: pytest.MonkeyPatch, sent: list[Any]) -> None:
    def completion(**kw: Any) -> Any:
        sent.append(kw)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="{}"))],
                               usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1))

    mod = ModuleType("litellm")
    mod.completion = completion
    monkeypatch.setitem(sys.modules, "litellm", mod)


def test_conductor_and_workers_through_litellm(monkeypatch: pytest.MonkeyPatch) -> None:
    from conductor import llm as cl

    sent: list[Any] = []
    _fake_litellm(monkeypatch, sent)
    msgs = [{"role": "system", "content": "review"}, {"role": "user", "content": SECRETS_FILE}]
    cl.completion(msgs, model="anthropic/claude-opus-5-5", repo="demo")
    assert len(sent) == 1 and _leaks(sent) == [] and _leaks(msgs) != []  # the caller's messages are kept


def test_conductor_without_litellm(monkeypatch: pytest.MonkeyPatch) -> None:
    import requests

    from conductor import llm as cl

    sent: list[Any] = []
    monkeypatch.setitem(sys.modules, "litellm", None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

    def post(url: str, headers: dict[str, str], json: dict[str, Any], timeout: float) -> Any:
        sent.append(json)
        return SimpleNamespace(ok=True, json=lambda: {"content": [{"type": "text", "text": "{}"}], "usage": {}})

    monkeypatch.setattr(requests, "post", post)
    cl.completion([{"role": "system", "content": SECRETS_FILE}, {"role": "user", "content": SECRETS_FILE}],
                  model="anthropic/claude-opus-5-5")
    assert len(sent) == 1 and _leaks(sent) == []


def test_hunter_tool_loop_turns() -> None:
    from conductor.llm import tool_turn

    sent: list[Any] = []
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: sent.append(kw) or SimpleNamespace(
        content=[], stop_reason="end_turn", usage={"input_tokens": 1, "output_tokens": 1})))
    messages = [{"role": "user", "content": "hunt"},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": SECRETS_FILE}]}]
    tool_turn(client, model="anthropic/claude-sonnet-5-5", system=f"Repo notes:\n{SECRETS_FILE}", messages=messages,
              tools=[], lane="hunter_loop")
    assert len(sent) == 1 and _leaks(sent) == []
    assert sent[0]["messages"][1]["content"][0]["tool_use_id"] == "tu1"


@pytest.mark.parametrize("mode", ["batch", "sync"])
def test_wiki_runner(mode: str, tmp_path: Path) -> None:
    from tests.test_wiki import FakeClient
    from wiki.batch import Request, Runner, request_id

    fake = FakeClient(reply=lambda p: "answer")
    streamed: list[Any] = []
    stream = fake.messages.stream
    fake.messages.stream = lambda **p: streamed.append(p) or stream(**p)
    params = {"model": "claude-haiku-5-5", "max_tokens": 100,
              "system": [{"type": "text", "text": "notes", "cache_control": {"type": "ephemeral"}}],
              "messages": [{"role": "user", "content": f"Summarise:\n{SECRETS_FILE}"}]}
    req = Request(request_id("t", params), params, 0.01, "wiki:demo")
    results, _ = Runner(tmp_path, mode=mode, client=fake, poll_s=0).run("t", [req])
    assert results[req.custom_id].ok
    recorded = fake.batches_created if mode == "batch" else streamed
    assert len(recorded) == 1 and _leaks(recorded) == []
    assert results[req.custom_id].custom_id == request_id("t", params)  # stored under the id of the params built


def test_outside_model_judge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import outside_models as om

    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("AI_AUDIT_FREE_TIER_PROVIDERS", "gemini")
    sent: list[Any] = []

    def post(url: str, json: dict[str, Any], headers: dict[str, str], timeout: float) -> Any:
        sent.append(json)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            "choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    c = om.OutsideClient("gemini/gemini-2.5-flash", tmp_path, lane="classes", pace_s=0, post=post)
    assert c.complete(f"Judge:\n{SECRETS_FILE}", SECRETS_FILE) == "ok"
    assert len(sent) == 1 and _leaks(sent) == []


def test_prose_rules_model_pass(tmp_path: Path) -> None:
    from auditor import prose_rules as pr
    from tests.test_prose_rules import TESTS, _Client, _Ledger, _mirror

    _, cfg = _mirror(tmp_path, {"CLAUDE.md": f"- Never commit a key like {AWS_ID} or {GITHUB}.\n", **TESTS})
    client = _Client(json.dumps({"answers": []}))
    pr.run(tmp_path / "out", mirrors_path=cfg, llm=True, client=client, ledger=_Ledger())
    assert len(client.calls) == 1 and _leaks(client.calls) == []


def test_wiki_ask_on_anthropic(tmp_path: Path) -> None:
    from wiki import ask

    sent: list[Any] = []
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: sent.append(kw) or SimpleNamespace(
        model="m", stop_reason="end_turn", content=[SimpleNamespace(type="text", text="ok")],
        usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0,
                              cache_creation_input_tokens=0))))
    ask._anthropic("claude-opus-5-5", "low", f"## README.md\n{SECRETS_FILE}", f"why {AWS_ID}?", client=client)
    assert len(sent) == 1 and _leaks(sent) == []
    assert sent[0]["system"][1]["cache_control"] == {"type": "ephemeral"}


def test_readiness_llm_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_repo_readiness_packs import _load

    rr = _load(monkeypatch)
    (tmp_path / "settings.py").write_text(SECRETS_FILE)
    (tmp_path / "README.md").write_text(f"Use postgres://app:{URL_PASSWORD}@db/app\n")
    sent: list[Any] = []

    class _Stream:
        def __init__(self, **kw: Any) -> None:
            sent.append(kw)

        def __enter__(self) -> Any:
            return SimpleNamespace(get_final_message=lambda: SimpleNamespace(
                content=[SimpleNamespace(type="text", text="{}")],
                usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0,
                                      cache_creation_input_tokens=0)))

        def __exit__(self, *a: Any) -> None:
            return None

    rr.llm_review(SimpleNamespace(messages=SimpleNamespace(stream=_Stream)), tmp_path,
                  {k: [] for k in ("undocumented_env", "undocumented_routes", "undocumented_entry_points",
                                   "undocumented_subcommands")})
    assert len(sent) == 1 and _leaks(sent) == []


def test_fix_loop_turns_and_a_write_never_puts_a_placeholder_in_a_file(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from auditor import fix_loop
    from conductor.hunter_tools import ToolError

    monkeypatch.setenv("XAI_API_KEY", "xk-" + "s" * 30)
    sent: list[Any] = []

    def post(url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float) -> Any:
        sent.append(json)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            "choices": [{"message": {"role": "assistant", "content": "done"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    chat = fix_loop.Chat(model="xai/grok-4.7", agent="fix-loop:grok-4.7", session="s1", budget_usd=1.0,
                         lane="pack_loop", note="demo", post=post,
                         messages=[{"role": "user", "content": "fix it"},
                                   {"role": "tool", "tool_call_id": "c1", "content": SECRETS_FILE}])
    chat.turn([])
    assert len(sent) == 1 and _leaks(sent) == []

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "dev", str(repo)], check=True)
    (repo / "settings.py").write_text(SECRETS_FILE)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm",
                    "base"], check=True)
    wt = fix_loop.Worktree(repo)
    shown = secret_screen.screen_text(SECRETS_FILE).text
    with pytest.raises(ToolError, match="placeholder"):
        wt.write_file("settings.py", shown.replace("connect(", "open_db("))
    with pytest.raises(ToolError, match="placeholder"):
        wt.replace_in_file("settings.py", "def connect(", 'TOKEN = "<secret:aws-key>"\ndef connect(')
    assert (repo / "settings.py").read_text() == SECRETS_FILE
    wt.replace_in_file("settings.py", "def connect(", "def open_db(")  # an edit around the values is fine
    assert (repo / "settings.py").read_text() == SECRETS_FILE.replace("def connect(", "def open_db(")


# ── the eval scripts' own clients (the prompt gate, judge, hunter, overflow and wiki evals, the fixer proxy) ─────

def _script(monkeypatch: pytest.MonkeyPatch, name: str) -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(f"{name}_script", ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)  # its dataclasses look the module up
    spec.loader.exec_module(mod)
    return mod


def _usage() -> Any:
    return SimpleNamespace(input_tokens=1, output_tokens=1, cache_creation_input_tokens=0, cache_read_input_tokens=0,
                           cache_creation=None)


def test_model_eval_sync_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """model_eval.call: the prompt gate's arms and judge, and model_eval_round2's, hunter_eval's and overflow_eval's
    Anthropic calls, which all go through it."""
    me = _script(monkeypatch, "model_eval")
    sent: list[Any] = []
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: sent.append(kw) or SimpleNamespace(
        content=[SimpleNamespace(type="text", text="[]")], stop_reason="end_turn", usage=_usage())))
    assert me.call(client, me.Arm("h", "claude-haiku-5-5", "low"), f"Review:\n{SECRETS_FILE}", 100)["text"] == "[]"
    assert len(sent) == 1 and _leaks(sent) == []


def test_model_eval_batch_and_clean_text_keeps_its_request_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_wiki import FakeClient
    from wiki.batch import request_id

    me = _script(monkeypatch, "model_eval")
    monkeypatch.setattr(me, "ROOT", tmp_path)
    monkeypatch.setattr(me, "MODE", "batch")
    monkeypatch.setattr(me, "RUN_TAG", "me-20261212-000000")
    monkeypatch.setattr(me, "BATCH_POLL_S", 0)
    arm = me.Arm("h", "claude-haiku-5-5", "low")
    client = FakeClient(reply=lambda p: "[]")
    got = me.call_many(client, "review", [me.Job("a::u1", arm, f"Review:\n{SECRETS_FILE}", 100)])
    assert got["a::u1"]["text"] == "[]" and len(client.batches_created) == 1 and _leaks(client.batches_created) == []
    # Text with no credential is sent exactly as before, so its batch id (a hash of the params) and every result
    # stored under it are unchanged.
    raw = {"model": arm.model, "max_tokens": 100, "output_config": {"effort": arm.effort},
           "messages": [{"role": "user", "content": ORDINARY}]}
    assert me.request_params(arm, ORDINARY, 100) == raw
    assert request_id("p", me.request_params(arm, ORDINARY, 100)) == request_id("p", raw)


def test_model_eval_mirror_judge_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    """model_eval.call_with_mirror: the judge that reads the repo (judge_eval's too)."""
    me = _script(monkeypatch, "model_eval")
    sent: list[Any] = []
    replies = iter([
        SimpleNamespace(content=[SimpleNamespace(type="tool_use", id="tu1", name="read_file", input={"path": "s.py"})],
                        stop_reason="tool_use", usage=_usage()),
        SimpleNamespace(content=[SimpleNamespace(type="text", text="{}")], stop_reason="end_turn", usage=_usage())])
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: sent.append(json.loads(json.dumps(
        kw["messages"], default=repr))) or next(replies)))
    reader = SimpleNamespace(sibling_names=(), call=lambda name, args: SimpleNamespace(text=SECRETS_FILE, raw_bytes=1))
    out = me.call_with_mirror(client, me.Arm("j", "claude-opus-5-5", "high"), f"Judge:\n{SECRETS_FILE}", reader,
                              100, schema={"type": "object"})
    assert out["text"] == "{}" and len(sent) == 2 and _leaks(sent) == []


def test_wiki_eval_call(monkeypatch: pytest.MonkeyPatch) -> None:
    we = _script(monkeypatch, "wiki_eval")
    sent: list[Any] = []

    class _Stream:
        def __init__(self, **kw: Any) -> None:
            sent.append(kw)

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *a: Any) -> bool:
            return False

        def get_final_message(self) -> Any:
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="ok")], stop_reason="end_turn",
                                   usage=_usage())

    cl = SimpleNamespace(messages=SimpleNamespace(stream=_Stream))
    r = we.call(cl, "claude-haiku-5-5", "low", system=[{"type": "text", "text": SECRETS_FILE}],
                content=f"Page:\n{SECRETS_FILE}", max_tokens=100)
    assert r["text"] == "ok" and len(sent) == 1 and _leaks(sent) == []


def test_fixer_proxy_without_the_detector_sends_and_charges_nothing(no_detector: None, tmp_path: Path) -> None:
    import http.client
    import threading
    from http.server import ThreadingHTTPServer

    from auditor import fixer_proxy as fp
    from auditor.spend_ledger import SpendLedger

    class _Upstream:
        def stream(self, *a: Any, **k: Any) -> Any:
            pytest.fail("an unscreened request was sent")

    ledger = SpendLedger(tmp_path / "s.db")
    meter = fp.Meter(ledger, total_usd=1.0, run_usd=0.6)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), fp.handler(meter, "claude-opus-5-5", "k", _Upstream(), "access-key"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    body = json.dumps({"model": "claude-opus-5-5", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]})
    try:
        conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
        conn.request("POST", "/run/r1/v1/messages", body=body.encode(), headers={"x-api-key": "access-key"})
        status = conn.getresponse().status
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
    assert status == 503 and list(ledger.rows_since(0)) == [] and meter._open == {}


def test_fixer_proxy_forwards_the_screened_body(tmp_path: Path) -> None:
    import http.client
    import threading
    from http.server import ThreadingHTTPServer

    from auditor import fixer_proxy as fp
    from auditor.spend_ledger import SpendLedger

    sent: list[Any] = []

    class _Upstream:
        def stream(self, method: str, url: str, headers: dict[str, str], json: dict[str, Any]) -> Any:
            sent.append(json)
            return _Ctx(SimpleNamespace(status_code=200, headers={}, iter_bytes=lambda: iter([b""])))

    class _Ctx:
        def __init__(self, r: Any) -> None:
            self.r = r

        def __enter__(self) -> Any:
            return self.r

        def __exit__(self, *a: Any) -> bool:
            return False

    meter = fp.Meter(SpendLedger(tmp_path / "s.db"), total_usd=1.0, run_usd=0.6)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), fp.handler(meter, "claude-opus-5-5", "k", _Upstream(), "access-key"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    body = json.dumps({"model": "claude-opus-5-5", "max_tokens": 10, "messages": [
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": SECRETS_FILE}]}]})
    try:
        conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
        conn.request("POST", "/run/r1/v1/messages", body=body.encode(), headers={"x-api-key": "access-key"})
        conn.getresponse().read()
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
    assert len(sent) == 1 and _leaks(sent) == []


def test_a_models_signed_thinking_block_is_forwarded_untouched() -> None:
    def message() -> list[dict[str, Any]]:  # built afresh: compared with itself, a block changed in place would pass
        return [{"role": "assistant", "content": [
            {"type": "thinking", "thinking": f"recall {AWS_ID}", "signature": "sig"}]}]

    assert secret_screen.screen_request(message()) == message()


def test_a_dry_run_prefetch_and_a_refused_wiki_batch_need_no_screen_and_leave_no_intent(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_detector: None) -> None:
    import auditor.batch_review as br
    from tests.test_wiki import FakeClient
    from wiki.batch import Request, Runner, request_id

    monkeypatch.setenv("AI_AUDIT_LLM_CACHE", "1")
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("AI_AUDIT_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_AUDIT_LLM_MODEL", "claude-haiku-5-5")
    monkeypatch.setattr(br, "resolve_scan_root", lambda repo: tmp_path / repo.name)
    monkeypatch.setattr(br, "scan_repo", lambda repo: [repo.name])
    monkeypatch.setattr(br, "extract_code_units", lambda name, f: [_unit(repo=name)])
    monkeypatch.setattr(br, "build_repo_briefing", lambda name, root: "## Repo Context")
    stats = br.prefetch_reviews([RepoConfig(name="demo", path=str(tmp_path / "demo"))], dry_run=True)
    assert stats.candidates == 1 and stats.submitted == 0  # priced without the detector, nothing sent

    fake = FakeClient(reply=lambda p: "answer")
    params = {"model": "claude-haiku-5-5", "max_tokens": 10, "messages": [{"role": "user", "content": "q"}]}
    req = Request(request_id("t", params), params, 0.01, "wiki:demo")
    runner = Runner(tmp_path, client=fake, poll_s=0)
    with pytest.raises(secret_screen.ScreenUnavailable):
        runner.run("t", [req])
    assert fake.batches_created == [] and runner._load_state()["batches"] == {}


def test_a_reply_object_carried_into_the_next_turn_is_screened() -> None:
    # An SDK reply (a pydantic model, as the Anthropic SDK returns) or a dataclass sent back in a later turn can carry
    # text the model echoed from the repo: its string fields are screened like a dict's, its signed thinking is not.
    import dataclasses
    from unittest.mock import MagicMock

    import pydantic

    class TextBlock(pydantic.BaseModel):
        type: str = "text"
        text: str
        citations: list[Any] | None = None

    class ThinkingBlock(pydantic.BaseModel):
        type: str = "thinking"
        thinking: str
        signature: str

    class Fallback(pydantic.BaseModel):  # a field whose API name is a Python keyword, as the SDK declares it
        type: str = "fallback"
        from_: str = pydantic.Field(alias="from")

    class Parsed(pydantic.BaseModel):  # what the SDK's parse() adds and never sends
        type: str = "text"
        text: str
        parsed_output: Any = None
        __api_exclude__ = {"parsed_output"}

    @dataclasses.dataclass
    class Note:
        text: str

    thought = ThinkingBlock(thinking=f"saw {AWS_ID}", signature="sig")
    msg = [{"role": "assistant", "content": [TextBlock(text=f"key {AWS_ID}"), Note(f"token {GITHUB}"), thought,
                                             Fallback(**{"from": "x"}), Parsed(text="t", parsed_output={"a": 1})]}]
    out = secret_screen.screen_request(msg)
    assert _leaks([out[0]["content"][:2]]) == []
    assert out[0]["content"][0] == {"type": "text", "text": out[0]["content"][0]["text"]}
    assert out[0]["content"][2] == {"type": "thinking", "thinking": f"saw {AWS_ID}", "signature": "sig"}  # signed
    assert out[0]["content"][3] == {"type": "fallback", "from": "x"}
    assert out[0]["content"][4] == {"type": "text", "text": "t"}
    assert secret_screen.screen_request(SimpleNamespace(n=1)).n == 1  # an object without fields goes as it is
    assert secret_screen.screen_request([TextBlock]) == [TextBlock]  # a class is not a reply
    mock = MagicMock()
    assert secret_screen.screen_request([mock]) == [mock]  # a stand-in's model_dump gives no dict
