"""Error signatures per provider (auditor/error_signatures.py, #613)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from auditor import error_signatures as es
from auditor import fix_loop, pack_loop

GROK = "xai/grok-4.7"
AGENT = "fix-loop:grok-4.7"

# The oracle. Error texts as the pack loop's run logs and the fix loop's traces hold them, read from 17 nights of
# real sessions (2026-12-05 to 2026-12-21: 1,257 sessions, with 71 distinct end texts and 166 distinct refusals of a
# tool call, which the signatures below bring to 12 and 17) and grouped here by hand, by cause. Only the shape is
# kept: every path, name and pattern is replaced by another of the same form (the same quoting, the same cut where
# the log cut the text). Every signature the real records gave has its cause here.
REAL: dict[str, list[str]] = {
    "one provider wants payment": [
        "session ended on error: HTTPError: 402 Client Error: Payment Required for url: "
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"],
    "another provider wants payment": [
        "session ended on error: HTTPError: 402 Client Error: Payment Required for url: "
        "https://api.x.ai/v1/chat/completions"],
    "the provider didn't answer in time": [
        "session ended on error: ReadTimeout: HTTPSConnectionPool(host='api.x.ai', port=443): Read timed out. "
        "(read timeout=300)",
        "session ended on error: ReadTimeout: HTTPSConnectionPool(host='generativelanguage.googleapis.com', "
        "port=443): Read timed out. (read timeout=120)",
    ],
    "the turn cap": ["session ended on turns: 30 turns", "session ended on turns: 40 turns"],
    "the dollar cap": [
        "session ended on budget: $0.77 spent; the next turn could cost $0.36, past the $1.11 cap",
        "session ended on budget: $2.64 spent; the next turn could cost $0.38, past the $3.00 cap",
        "session ended on budget: $0.13 spent; the next turn could cost $0.21, past the $0.32 cap",
    ],
    "the tool-output cap": ["session ended on tool_bytes: 401635 bytes of tool output",
                            "session ended on tool_bytes: 400007 bytes of tool output"],
    "the model went silent": ["session ended on silent: the model stopped calling tools"],
    "the audit API was locked": ["audit API: HTTPError: HTTP Error 423: Locked"],
    "the agent box's image is old": [
        "BoxRefused: image agent-box:latest is built from older docker/agent-box files: run `ai-audit agent-box "
        "setup`"],
    "the session's binary is gone": [
        "FileNotFoundError: [Errno 2] No such file or directory: '/home/user/.editor-server/extensions/"
        "vendor.tool-2.1.336-linux-x64/resources/native-binary/tool'",
        "FileNotFoundError: [Errno 2] No such file or directory: '/usr/local/bin/tool'",
    ],
    "an agent box kept for a person": [
        "agent box kept at /home/user/agent-boxes/some-repo-11159efe51-20261216t181303 (no PR; the session's .git "
        "(its config and hooks) is git.untrusted, untrusted: don't run git in it or under work/; look at its "
        "commits in a copy, `",
        "agent box kept at /home/user/agent-boxes/other-9d001d6596-20261221t195428-27d35e (no PR; the session's "
        ".git (its config and hooks) is git.untrusted, untrusted: don't run git in it or under work/; look at its "
        "commits in a copy, `",
    ],
    "the hand-off skipped the pack": [
        "hand-off skipped it: status is claimed: only open or unverified packs are handed over"],
    "a path that isn't there": [
        "no such path on the worktree: .git", "no such path on the worktree: .git/logs/HEAD",
        "no such path on the worktree: venv", "no such path on the worktree: web/node_modules/some-dep/cjs",
        "no such path on the worktree: src/app/pages/ThingPage.tsx",
        "no such path on the worktree: https:/example.invalid/o/r/actions/runs/49007569451/job/150738662983",
    ],
    "a file that isn't there": ["no such file: src/app/thing.py"],
    "a directory read as a file": [".github/workflows is a directory, not a file", "docs is a directory, not a file"],
    "a path outside the repo": [
        "'..' is refused: the tools read inside the repo only ('..')",
        "'..' is refused: the tools read inside the repo only ('../..')",
        "'..' is refused: the tools read inside the repo only ('../other-repo/docs/adr')",
        "'..' is refused: the tools read inside the repo only ('../../mirrors/other-repo/.github/actions/deploy/"
        "action.yml')",
    ],
    "an absolute path": [
        "absolute paths are refused: name a path relative to the repo root ('/')",
        "absolute paths are refused: name a path relative to the repo root ('/usr/lib')",
        "absolute paths are refused: name a path relative to the repo root ('/usr/lib/python3/dist-packages/"
        "some_pkg/fs.py')",
        # cut by the trace at 200 characters, inside the quoted path
        "absolute paths are refused: name a path relative to the repo root ('/usr/local/lib/python3.12/"
        "site-packages/some_pkg/a_long_package_name/another_long_directory/and_one_more_directory_name/mod",
    ],
    "a range that ends before it starts": ["end 40 is before start 210: name a range with end >= start",
                                           "end 100 is before start 1480: name a range with end >= start"],
    "a range past the file's end": ["src/app/api.py has 4624 lines; start 4820 is past the end",
                                    "Makefile has 12 lines; start 400 is past the end"],
    "old text that doesn't occur once": [
        "old occurs 0 times in web/fixtures/things/list.json: it must occur exactly once (give more of the text)",
        "old occurs 3 times in tests/test_thing.py: it must occur exactly once (give more of the text)",
        "old occurs 2 times in README: it must occur exactly once (give more of the text)",
    ],
    "a file too big to write": [
        "src/app/api.py: 246257 bytes, more than the 200000 a write may hold",
        "NOTES.md: 252264 bytes, more than the 200000 a write may hold",
        "cli.py: 240653 bytes, more than the 200000 a write may hold",
        "web/src/lib/api-types.ts: 417810 bytes, more than the 200000 a write may hold",
    ],
    "a write under .git or .github": [
        ".github/workflows/ci.yml: writes under .git and .github are refused",
        ".github/workflows/pages.yml: writes under .git and .github are refused",
    ],
    "a file only a person may change": [
        "src/app/evidence.py: a change to this file needs a person, not this session",
        "src/app/loop.py: a change to this file needs a person, not this session",
    ],
    "validate with nothing changed": ["nothing has changed: write the fix first, or give_up"],
    "a tool the loop doesn't have": ["no such tool: git_status", "no such tool: run_tests"],
    "grep: a look-around git can't read": [
        "grep failed: fatal: -e option, '(?i)thing': Invalid preceding regular expression\n",
        "grep failed: fatal: -e option, '(?<!with )open\\(': Invalid preceding regular expression\n",
        "grep failed: fatal: -e option, 'except .+:\\n(?:.+\\n){0,3}?\\s+raise ': Invalid preceding regular "
        "expression\n",
        "grep failed: fatal: -e option, '(?<![\\w\\\"'])'(?:[^'\\\"\\\\]|\\\\.)*'': Invalid preceding regular "
        "expression\n",
        "grep failed: fatal: -e option, '(?<![A-Za-z\\\\])'[^\"'\\n]*'': Invalid preceding regular expression\n",
    ],
    "grep: a trailing backslash": [
        "grep failed: fatal: -e option, '\\(\\?!/\\)\\(\\?!\\(\\?:\\.\\*/\\)\\?\\\\.\\.\\\\.\\': Trailing backslash\n"],
    "grep: an unmatched bracket": [
        "grep failed: fatal: -e option, 'empty|\"\"|\"[]\"|\"null\"|\"false\"|\"\\n\"': Unmatched [, [^, [:, [., or [=\n"],
    "grep: an unmatched brace": [
        "grep failed: fatal: -e option, 'endswith\\(f\"\\(#{': Unmatched \\{\n",
        "grep failed: fatal: -e option, 'endswith\\(f\\\"\\(#{': Unmatched \\{\n",
    ],
}


def test_real_errors_of_one_cause_share_a_signature_and_two_causes_never_do() -> None:
    by_cause = {cause: {es.signature(raw) for raw in raws} for cause, raws in REAL.items()}
    split = {cause: sigs for cause, sigs in by_cause.items() if len(sigs) != 1}
    assert not split, f"one cause, several signatures: {split}"
    owner: dict[str, str] = {}
    for cause, sigs in by_cause.items():
        (sig,) = sigs
        assert sig and sig not in owner, f"{cause!r} and {owner.get(sig)!r} share the signature {sig!r}"
        owner[sig] = cause


def test_a_signature_keeps_the_cause_and_none_of_what_varies() -> None:
    sig = {cause: es.signature(raws[0]) for cause, raws in REAL.items()}
    assert sig["another provider wants payment"] == \
        "session ended on error: HTTPError: 402 Client Error: Payment Required for url: https://api.x.ai/v1/chat/completions"
    assert sig["the audit API was locked"] == "audit API: HTTPError: HTTP Error 423: Locked"
    assert sig["the session's binary is gone"] == "FileNotFoundError: [Errno <n>] No such file or directory: '…'"
    assert sig["a file too big to write"] == "<path>: <n> bytes, more than the <n> a write may hold"
    assert sig["a path that isn't there"] == "no such path on the worktree: <path>"
    assert sig["an absolute path"] == "absolute paths are refused: name a path relative to the repo root (<path>)"
    assert sig["grep: a look-around git can't read"] == \
        "grep failed: fatal: -e option, <pattern>: Invalid preceding regular expression"
    assert sig["a tool the loop doesn't have"] == "no such tool: <name>"
    for cause, raws in REAL.items():
        for raw in raws:
            got = es.signature(raw)
            assert "/home/" not in got and "user" not in got, (cause, got)


def test_an_end_error_reads_as_on_the_night_page() -> None:
    """One masker: the notice names a fault in the night page's words (auditor/provider_errors.py)."""
    from auditor import provider_errors

    for text in ("session ended on error: KeyError: 'choices'", "rate limited, retry in 12.5s (request 0f3a9c1be2)",
                 "HTTPError: 402 Client Error: Payment Required for url: https://api.example.com/v1/chat?key=abc"):
        assert es.signature(text) == provider_errors.signature(text)


@pytest.mark.parametrize("one, other", [
    # the provider's own words are the cause: a status, an exception's type
    ("HTTPError: 400 Client Error: Bad Request for url: https://api.x.ai/v1/chat/completions",
     "HTTPError: 402 Client Error: Payment Required for url: https://api.x.ai/v1/chat/completions"),
    ("HTTPError: 500 Server Error: Internal Server Error for url: https://api.x.ai/v1/chat/completions",
     "HTTPError: 503 Server Error: Internal Server Error for url: https://api.x.ai/v1/chat/completions"),
    ("session ended on error: KeyError: 'choices'", "session ended on error: TypeError: 'choices'"),
    ("no such tool: ", "no such tool: git_status"),
    ("arguments are not JSON: Expecting value: line 1 column 1 (char 0)", "arguments must be a JSON object"),
    ("OSError: [Errno 2] No such file or directory: '/a/b'", "OSError: [Errno 13] Permission denied: '/a/b'"),
])
def test_two_causes_that_differ_by_a_status_or_a_type_stay_two(one: str, other: str) -> None:
    assert es.signature(one) and es.signature(one) != es.signature(other)


@pytest.mark.parametrize("one, other", [
    ("session ended on error: JSONDecodeError: Expecting value: line 1 column 1 (char 0)",
     "session ended on error: JSONDecodeError: Expecting value: line 3 column 17 (char 212)"),
    ("validate_patch refused the request (409): pack 3f9a1c22b7 is held by fl-00242b5fa7e74a99",
     "validate_patch refused the request (409): pack a81b03cc9e is held by fl-9c54e93a01d2b4f6"),
    ("KeyError: 'path'\nTraceback (most recent call last):", "KeyError: 'path'"),
    ("  read timed out after 300.5 s  ", "read timed out after 12 s"),
    # a place in a text, or a count of something, that happens to read like an HTTP status
    ("arguments are not JSON: Expecting ',' delimiter: line 1 column 30 (char 29)",
     "arguments are not JSON: Expecting ',' delimiter: line 1 column 412 (char 411)"),
    ("session ended on error: JSONDecodeError: Extra data: line 2 column 1 (char 97)",
     "session ended on error: JSONDecodeError: Extra data: line 404 column 500 (char 512)"),
    ("ChunkedEncodingError: IncompleteRead(118 bytes read, 906 more expected)",
     "ChunkedEncodingError: IncompleteRead(512 bytes read, 512 more expected)"),
])
def test_one_cause_with_another_number_id_or_tail_is_one_signature(one: str, other: str) -> None:
    assert es.signature(one) == es.signature(other) != ""


def test_no_text_is_said_and_makes_no_tool_signature() -> None:
    assert es.signature("") == es.signature(None) == es.signature("  \n ") == "no error text"
    assert es.session_signatures({}, [{"tool": "grep", "error": ""}, {"tool": "grep"}]) == []


# ── a provider that changes its tool-call format ─────────────────────────────

def _reply(message: dict[str, Any], finish: str = "tool_calls", **top: Any) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", **message}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10}, **top}


def _good(name: str, **args: Any) -> dict[str, Any]:
    return _reply({"content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})


class Provider:
    """A scripted provider: each turn answers with the next raw response body, the last one from then on."""

    def __init__(self, *bodies: dict[str, Any]):
        self.bodies = list(bodies)

    def __call__(self, url: str, **_kw: Any) -> Any:
        body = self.bodies.pop(0) if len(self.bodies) > 1 else self.bodies[0]

        class Resp:
            status_code = 200

            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict[str, Any]:
                return body

        return Resp()


GIVE_UP = {"category": "false_positive", "message": "pages() already rounds up on dev."}


class Api:
    """The audit API a session talks to: it claims, reads its brief and gives up."""

    def claim(self, pack_id: str) -> None:
        return None

    def brief(self, pack_id: str) -> str:
        return "# p1\nOff-by-one in pkg/m.py."

    def feedback(self, *_a: Any) -> None:
        return None


@pytest.fixture
def tree(tmp_path: Path, monkeypatch, outside_models_allowed) -> Path:
    """A checkout on a pack's branch, and what a fix-loop session needs around it."""
    monkeypatch.setenv("XAI_API_KEY", "xk-" + "s" * 30)
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "shared-" + "t" * 30)
    wt = tmp_path / "repo"
    (wt / "pkg").mkdir(parents=True)
    (wt / "pkg" / "m.py").write_text("def pages(n, size):\n    return n // size\n")
    for cmd in (["init", "-q", "-b", "fix/pack-loop-p1"], ["add", "-A"],
                ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "base"]):
        subprocess.run(["git", "-C", str(wt), *cmd], check=True, capture_output=True)
    return wt


def _session(tree: Path, provider: Provider, night: str = "2026-12-22") -> dict[str, Any]:
    """One fix-loop session on a pack against *provider* (``fix_loop.run_pack``: the loop's own turns, tools and
    trace), and the line the pack loop writes to its run log for it."""
    res = fix_loop.run_pack(repo="r", pack_id="p1", title="t", finding_class="", file_path="pkg/m.py", kind="finding",
                            worktree=tree, branch="fix/pack-loop-p1", model=GROK, agent=AGENT, lane="pack_loop",
                            harness_paths=(), max_validates=3, budget_usd=5.0, api_base="http://audit.invalid",
                            output_dir=tree.parent, post=provider, api=Api(), pr=lambda *a, **k: "")
    return {"started_at": f"{night}T19:00:00+00:00", "model": GROK, "agent": AGENT, "session_id": res["session_id"],
            "is_error": res["is_error"], "subtype": res["subtype"],
            "error": str(res["result"])[:500] if res["is_error"] else ""}


@pytest.fixture
def out(tree: Path) -> Path:
    """An output dir whose log already knows how this provider's sessions usually go wrong."""
    out = tree.parent
    rows = [_session(tree, body, night="2026-12-21") for body in [
        Provider(_reply({"content": "I am done."}, finish="stop")),                    # silent, the usual reply
        Provider(_good("read_file", path="pkg/m.py"), _good("give_up", **GIVE_UP)),    # fine
        Provider(_good("git_status"), _good("give_up", **GIVE_UP)),                    # a tool it made up
        Provider(_good("read_file", path="pkg/m.py")),                                 # reads until the turn cap
    ]]
    assert [r["subtype"] for r in rows] == ["error_silent", "", "", "error_turns"]
    (out / "pack_loop" / "2026-12-21.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert es.backfill(out) == 2 and es.backfill(out) == 0, "once: the log is append-only from then on"
    known = {(r["kind"], r["signature"]) for r in es.read(out)}
    assert known == {("call", "no such tool: <name>"),
                     ("end", "session ended on silent: the model stopped calling tools [finish=stop keys=content,role]")}, \
        "an end at the turn cap is the session's own limit, as on the night page: no signature"
    return out


CHANGED = {
    # the arguments arrive as a list of pairs instead of a JSON object
    "arguments in another form": _reply({"content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "[[\"path\", \"pkg/m.py\"]]"}}]}),
    # the arguments arrive as text that isn't JSON
    "arguments that aren't JSON": _reply({"content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "path=pkg/m.py"}}]}),
    # the name moves out of ``function``
    "the name somewhere else": _reply({"content": "", "tool_calls": [
        {"id": "c1", "type": "function", "name": "read_file", "arguments": "{\"path\": \"pkg/m.py\"}"}]}),
    # the arguments are wrapped in another object: the tool's own argument is missing
    "arguments under another key": _reply({"content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "read_file",
                                                      "arguments": "{\"input\": {\"path\": \"pkg/m.py\"}}"}}]}),
    # the calls move to another field of the message: the loop sees a reply with no call
    "the calls in another field": _reply({"content": "", "function_call": {"name": "read_file",
                                                                         "arguments": "{\"path\": \"pkg/m.py\"}"}}),
    # the reply itself has another top-level shape
    "no choices at all": {"candidates": [{"content": {"parts": [{"functionCall": {"name": "read_file"}}]}}],
                          "usage": {"prompt_tokens": 100, "completion_tokens": 10}},
    # a choice that isn't an object: the loop's own read of the reply fails
    "a choice that isn't an object": {"choices": ["read_file"], "usage": {"prompt_tokens": 1, "completion_tokens": 1}},
}


EXPECTED = {
    "arguments in another form": ("call", "arguments must be a JSON object"),
    "arguments that aren't JSON": ("call", "arguments are not JSON: Expecting value: line <n> column <n> (char <n>)"),
    "the name somewhere else": ("call", "no such tool:"),
    "arguments under another key": ("call", "path is required, as a string"),
    "the calls in another field": ("end", "session ended on silent: the model stopped calling tools "
                                          "[finish=tool_calls keys=function_call,role]"),
    "no choices at all": ("end", "session ended on silent: the model stopped calling tools "
                                 "[no choices top=candidates,usage]"),
    "a choice that isn't an object": ("end", "session ended on error: AttributeError: '…' object has no attribute '…'"),
}


@pytest.mark.parametrize("change", sorted(CHANGED))
def test_a_changed_tool_call_shape_is_told_after_the_first_session(change: str, out: Path, tree: Path) -> None:
    """The first session of a provider whose tool calls changed shape names a new signature to the status webhooks,
    so before the run's ``MAX_CONSECUTIVE_MISSES`` sessions in a row end the provider's night; the same failure in
    the next session is known."""
    assert pack_loop.MAX_CONSECUTIVE_MISSES > 1
    told: list[dict[str, Any]] = []
    row = _session(tree, Provider(CHANGED[change]))
    assert row["is_error"], "the changed shape ends the session without a decision"
    es.observe(out, row, notify=told.append)
    assert len(told) == 1, change
    status = told[0]
    assert status["type"] == "pack_loop_error_signature" and status["severity"] == "notice"
    assert status["provider"] == "xai" and status["session"] == row["session_id"] and row["session_id"]
    assert "xai" in status["summary_one_liner"] and row["session_id"] in status["summary"]
    assert [(s["kind"], s["signature"]) for s in status["signatures"]] == [EXPECTED[change]]
    es.observe(out, _session(tree, Provider(CHANGED[change])), notify=told.append)
    assert len(told) == 1, "the same failure a second time is not new"


def _loop(tmp_path: Path, monkeypatch, sessions: list[dict[str, Any]], ci: list[pack_loop.CiResult]) -> pack_loop.Report:
    """A pack-loop run whose sessions end as *sessions* say, with *ci* as its CI pass."""
    out = tmp_path / "out"
    (out / "agent_packs").mkdir(parents=True)
    (out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": [
        {"id": f"p{i}", "repo": "r", "kind": "nightly", "status": "open", "severity": "MEDIUM", "score": 0.5 - i / 100,
         "file_path": "/host/r/pkg/m.py"} for i in range(len(sessions))]}))
    co = tmp_path / "r"
    (co / "pkg").mkdir(parents=True)
    (co / "pyproject.toml").write_text("")
    monkeypatch.setattr(pack_loop, "checkouts", lambda: {"r": co})
    left = list(sessions)

    def worker(pick: pack_loop.Pick, **_kw: Any) -> pack_loop.Outcome:
        return pack_loop.Outcome(pick=pick, started_at="2026-12-22T19:00:00+00:00", cost_usd=0.1, **left.pop(0))

    return pack_loop.run(out, api=pack_loop.Api("http://x", "t"), binary="claude", limit=10, budget_usd=100,
                         per_pack_usd=5, worker=worker, ci=lambda *_a, **_k: ci)


FAILED = {"model": GROK, "agent": AGENT, "is_error": True, "subtype": "error_error"}


def test_the_pack_loop_tells_it_when_it_writes_the_session_to_its_run_log(tmp_path: Path, monkeypatch) -> None:
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr("conductor.webhook.notify_extra_targets",
                        lambda *, status, **_kw: sent.append(status) or [{"sent": True}])
    (tmp_path / "out" / "pack_loop").mkdir(parents=True)
    (tmp_path / "out" / "pack_loop" / es.LOG_NAME).write_text("")  # a host whose log has begun
    ci = pack_loop.CiResult(url="https://example.invalid/o/r/pull/1", pack_id="p9", repo="r", state="red",
                            action="fix", started_at="2026-12-22T19:30:00+00:00", model="gemini/gemini-4-neon",
                            session_id="fl-ci1", error="session ended on error: KeyError: 'choices'")
    rep = _loop(tmp_path, monkeypatch, [
        {**FAILED, "session_id": "s0", "error": "session ended on error: KeyError: 'choices'"},
        {**FAILED, "session_id": "s1", "error": "session ended on error: KeyError: 'message'"},
        {"model": GROK, "session_id": "s2", "status_after": "resolved"},
    ], [ci])
    assert len(rep.outcomes) == 3
    assert [(s["type"], s["provider"], s["session"]) for s in sent] == [
        ("pack_loop_error_signature", "gemini", "fl-ci1"),  # the CI pass runs first: a CI-fix session's, per provider
        ("pack_loop_error_signature", "xai", "s0")], "once: the second session failed the same way"
    assert {r["session"] for r in es.read(tmp_path / "out")} == {"fl-ci1", "s0", "s1"}


def test_a_logging_failure_never_stops_the_loop(tmp_path: Path, monkeypatch) -> None:
    def boom(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("no disk")

    monkeypatch.setattr(es, "observe", boom)
    rep = _loop(tmp_path, monkeypatch, [{**FAILED, "session_id": "s0", "error": "x"},
                                        {"model": GROK, "session_id": "s1", "status_after": "resolved"}], [])
    assert len(rep.outcomes) == 2 and len((tmp_path / "out" / "pack_loop" / "2026-12-22.jsonl").read_text().splitlines()) == 2


def _row(session: str, error: str, *, night: str = "2026-12-22", model: str = GROK) -> dict[str, Any]:
    return {"started_at": f"{night}T19:00:00+00:00", "model": model, "session_id": session, "is_error": True,
            "error": error}


def test_a_models_slip_with_a_working_tool_is_counted_and_never_told(out: Path, tree: Path) -> None:
    told: list[dict[str, Any]] = []
    slips = [_good("read_file", path="pkg/gone.py"), _good("read_file", path="/etc/hosts"),
             _good("read_file", path="pkg/nor_this.py"), _good("grep", pattern="(?<!x)y"), _good("give_up", **GIVE_UP)]
    rows = es.observe(out, _session(tree, Provider(*slips)), notify=told.append)
    assert sorted((r["kind"], r["signature"], r["n"]) for r in rows) == [
        ("tool", "absolute paths are refused: name a path relative to the repo root (<path>)", 1),
        ("tool", "grep failed: fatal: -e option, <pattern>: Invalid preceding regular expression", 1),
        ("tool", "no such path on the worktree: <path>", 2)]
    assert told == []


def test_a_session_the_agent_box_refused_is_no_providers_error(tmp_path: Path) -> None:
    """The watchdog tells it once, as the host's fault: a notice here would name the provider."""
    told: list[dict[str, Any]] = []
    row = _row("", "BoxRefused: docker network missing")
    assert es.observe(tmp_path, {**row, "box_refused": True}, notify=told.append) == [] and not told
    assert es.observe(tmp_path, row, notify=told.append)  # any other error of a session is logged


def test_a_first_run_with_logs_on_disk_takes_them_as_known(tmp_path: Path) -> None:
    d = tmp_path / "pack_loop"
    d.mkdir()
    old = _row("fl-a", "session ended on error: HTTPError: 402 Client Error: Payment Required for url: "
               "https://x.invalid/y?key=a", night="2026-12-20")
    (d / "2026-12-20.jsonl").write_text(json.dumps(old) + "\nnot json\n[1]\n")
    (d / "ci-2026-12-21.jsonl").write_text(json.dumps(_row("fl-b", "audit API: HTTPError: HTTP Error 423: Locked",
                                                           night="2026-12-21")) + "\n")
    told: list[dict[str, Any]] = []
    es.observe(tmp_path, _row("fl-c", old["error"].replace("key=a", "key=b")), notify=told.append)
    assert told == []
    assert {r["session"] for r in es.read(tmp_path)} == {"fl-a", "fl-b", "fl-c"}
    es.observe(tmp_path, _row("fl-d", "session ended on error: KeyError: 'choices'"), notify=told.append)
    assert len(told) == 1 and told[0]["signatures"][0]["signature"] == "session ended on error: KeyError: '…'"


def test_known_is_per_provider_and_lasts_the_window(tmp_path: Path) -> None:
    told: list[dict[str, Any]] = []
    (tmp_path / "pack_loop").mkdir()
    (tmp_path / "pack_loop" / es.LOG_NAME).write_text("")
    err = "session ended on error: KeyError: 'choices'"
    es.observe(tmp_path, _row("s1", err, night="2026-11-01"), notify=told.append)
    es.observe(tmp_path, _row("s2", err, night="2026-11-20"), notify=told.append)
    assert len(told) == 1, "seen 19 days ago: known"
    es.observe(tmp_path, _row("s3", err, night="2026-11-21", model="gemini/gemini-4-neon"), notify=told.append)
    assert len(told) == 2 and told[1]["provider"] == "gemini", "another provider's first"
    es.observe(tmp_path, _row("s4", err, night="2026-12-22"), notify=told.append)
    assert len(told) == 3, f"not seen for over {es.WINDOW_DAYS} days: new again"


def test_a_night_tells_at_most_so_many_and_logs_them_all(tmp_path: Path) -> None:
    told: list[dict[str, Any]] = []
    (tmp_path / "pack_loop").mkdir()
    (tmp_path / "pack_loop" / es.LOG_NAME).write_text("")
    words = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta"]
    for i, word in enumerate(words):
        es.observe(tmp_path, _row(f"s{i}", f"the model said {word} and stopped"), notify=told.append)
    assert len(told) == es.MAX_NOTICES < len(words)
    assert len(es.read(tmp_path)) == len(words)


def test_a_notice_that_fails_or_reaches_nobody_still_logs(tmp_path: Path) -> None:
    def boom(_status: dict[str, Any]) -> None:
        raise OSError("down")

    (tmp_path / "pack_loop").mkdir()
    (tmp_path / "pack_loop" / es.LOG_NAME).write_text("garbage\n{\"night\": 3}\n")
    assert len(es.observe(tmp_path, _row("s1", "session ended on error: KeyError: 'choices'"), notify=boom)) == 1
    assert len(es.observe(tmp_path, _row("s2", "session ended on error: TypeError: 'usage'"), notify=lambda s: [])) == 1
    assert [r["session"] for r in es.read(tmp_path)] == ["s1", "s2"], "appended, and the bad lines skipped"


def test_a_notice_that_reached_nobody_is_tried_again_by_the_next_session(tmp_path: Path) -> None:
    """A webhook that was down when the signature first showed costs the notice a session, not the whole window."""
    def boom(_status: dict[str, Any]) -> None:
        raise OSError("down")

    told: list[dict[str, Any]] = []
    (tmp_path / "pack_loop").mkdir()
    (tmp_path / "pack_loop" / es.LOG_NAME).write_text("")
    err = "session ended on error: KeyError: 'choices'"
    for session, down in (("s1", boom), ("s2", lambda s: [{"sent": False}]), ("s3", lambda s: [])):
        (row,) = es.observe(tmp_path, _row(session, err), notify=down)
        assert row["new"] and row["unsent"], session
    (row,) = es.observe(tmp_path, _row("s4", err), notify=told.append)
    assert len(told) == 1 and told[0]["session"] == "s4" and row["new"] and "unsent" not in row
    (row,) = es.observe(tmp_path, _row("s5", err), notify=told.append)
    assert len(told) == 1 and "new" not in row, "told once it got out: known from then on"


def test_a_night_tries_a_notice_that_reaches_nobody_at_most_so_many_times(tmp_path: Path) -> None:
    tries: list[dict[str, Any]] = []
    told: list[dict[str, Any]] = []
    (tmp_path / "pack_loop").mkdir()
    (tmp_path / "pack_loop" / es.LOG_NAME).write_text("")
    err = "session ended on error: KeyError: 'choices'"
    for i in range(es.MAX_NOTICES + 3):
        es.observe(tmp_path, _row(f"s{i}", err), notify=lambda s: tries.append(s) or [])
    assert len(tries) == es.MAX_NOTICES, "a webhook that stays down is not asked once per failing session"
    es.observe(tmp_path, _row("next", err, night="2026-12-23"), notify=told.append)
    assert len(told) == 1, "still new the night after: the sessions past the night's cap didn't make it known"


def test_a_log_that_cannot_be_written_tells_nothing(tmp_path: Path) -> None:
    """A notice sent and then not logged would be sent again by every session after it, past any cap."""
    told: list[dict[str, Any]] = []
    (tmp_path / "pack_loop" / es.LOG_NAME).mkdir(parents=True)  # nothing can be appended to it
    for session in ("s1", "s2"):
        with pytest.raises(OSError):
            es.observe(tmp_path, _row(session, "session ended on error: KeyError: 'choices'"), notify=told.append)
    assert told == []


def test_an_argument_in_another_form_is_a_call_the_loop_could_not_read(out: Path, tree: Path) -> None:
    """A line number that isn't one, or the review's findings as text: the arguments' form changed, which is the
    provider's to answer for as much as a missing one. Each refusal is the loop's own words."""
    told: list[dict[str, Any]] = []
    row = _session(tree, Provider(_good("read_file", path="pkg/m.py", start="first"), _good("give_up", **GIVE_UP)))
    es.observe(out, row, notify=told.append)
    assert [(s["kind"], s["signature"]) for s in told[0]["signatures"]] == [("call", "start and end are line numbers")]
    # a review session (fix_loop.run_review) of a PR on the branch: its diff's line as text, its findings as text
    origin = tree.parent / "origin.git"
    (tree / "pkg" / "m.py").write_text("def pages(n, size):\n    return n // size + 1\n")
    for cmd in (["init", "-q", "--bare", str(origin)], ["remote", "add", "origin", str(origin)],
                ["push", "-q", "origin", "HEAD:refs/heads/dev"],
                ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-am", "the PR"]):
        subprocess.run(["git", "-C", str(tree), *cmd], check=True, capture_output=True)
    res = fix_loop.run_review(
        repo="r", pack_id="p1", worktree=tree, branch="fix/pack-loop-p1", pr_url="https://example.invalid/o/r/pull/1",
        model=GROK, agent=AGENT, lane="pack_loop", budget_usd=5.0, output_dir=out, comment=lambda *_a: None,
        post=Provider(_good("read_diff", path="pkg/m.py", start="3"), _good("read_diff", path="pkg/m.py"),
                      _good("reviewed", summary="", findings="[]"), _good("cant_fix", reason="it takes no findings")))
    assert res["result"].startswith("RESULT: cant_fix") and not res["is_error"]
    es.observe(out, {"started_at": "2026-12-22T19:30:00+00:00", "model": GROK, "agent": AGENT, "action": "review",
                     "session_id": res["session_id"], "error": ""}, notify=told.append)
    assert [(s["kind"], s["signature"]) for s in told[1]["signatures"]] == [
        ("call", "findings must be a list of objects ([] when there are none)"),
        ("call", "start must be a line number from <n>")]


def test_a_session_from_the_night_before_that_ends_later_is_not_told_again(tmp_path: Path) -> None:
    """Sessions are logged as they end: one that started before midnight (UTC) can end after one that started
    after it, and what the later night's session was told is known to it."""
    told: list[dict[str, Any]] = []
    (tmp_path / "pack_loop").mkdir()
    (tmp_path / "pack_loop" / es.LOG_NAME).write_text("")
    err = "session ended on error: KeyError: 'choices'"
    es.observe(tmp_path, _row("after-midnight", err, night="2026-12-22"), notify=told.append)
    es.observe(tmp_path, _row("before-midnight", err, night="2026-12-21"), notify=told.append)
    assert [s["session"] for s in told] == ["after-midnight"]


def test_an_end_at_the_sessions_own_limit_is_no_error(tmp_path: Path) -> None:
    """As on the night page: the provider answered as it should. A CI-fix line has no ``subtype`` to say so."""
    capped = {"session_id": "s", "is_error": True, "error": "session ended on turns: 30 turns"}
    assert es.session_signatures({**capped, "subtype": "error_turns"}) == []
    assert es.session_signatures(capped) == [], "a CI-fix line"
    assert es.ended_in(capped) == ("limit", "") and es.ended_in({}) == ("ok", "")
    assert es.session_signatures({"error": "session ended on budget: $1 spent; the next turn could cost $1, past "
                                           "the $1 cap"}) == []
    assert es.session_signatures({"limited": True, "is_error": True, "error": "usage limit reached"}) == []
    assert es.session_signatures({"error": "agent box kept at /b/x (no PR)"}) == [], "the loop's note, not an error"
    assert es.session_signatures({"error": es.PR_UNKNOWN}) == [], "GitHub's failure, not the provider's"
    assert es.without_box_note(f"boom; {es.PR_UNKNOWN}; agent box kept at /b/x (no PR)") == "boom"
    assert es.session_signatures({"is_error": True, "subtype": "error_during_execution"}) == \
        [("end", "no error text (error_during_execution)", 1)]
    assert es.session_signatures({"error": "session ended on silent: the model stopped calling tools"},
                                 [{"turn": 1, "calls": 0, "shape": "finish=stop keys=content"}, "junk",
                                  {"turn": 1, "tool": "grep", "error": "bad arguments"}]) == \
        [("end", "session ended on silent: the model stopped calling tools [finish=stop keys=content]", 1),
         ("call", "bad arguments", 1)]


def test_a_skipped_pick_and_a_pr_only_looked_at_are_no_session(tmp_path: Path) -> None:
    assert es.observe(tmp_path, {"started_at": "2026-12-22T19:00:00+00:00", "preflight": "gone", "error": "x"}) == []
    assert es.observe(tmp_path, {"started_at": "2026-12-22T19:00:00+00:00", "action": "none", "error": "x"}) == []
    assert not (tmp_path / "pack_loop" / es.LOG_NAME).exists()


def test_the_nights_table_counts_per_provider_and_signature(out: Path, tree: Path) -> None:
    for _ in range(2):
        row = _session(tree, Provider(CHANGED["arguments in another form"]))
        with (out / "pack_loop" / "2026-12-22.jsonl").open("a") as fh:
            fh.write(json.dumps(row) + "\n")
        es.observe(out, row, notify=lambda s: [{"sent": True}])
    with (out / "pack_loop" / "2026-12-22.jsonl").open("a") as fh:
        fh.write(json.dumps({"started_at": "2026-12-22T20:00:00+00:00", "model": GROK, "session_id": "ok"}) + "\n")
        fh.write(json.dumps(_row("e1", "session ended on error: KeyError: 'choices'")) + "\n")
    table = es.night_counts(out, "2026-12-22")
    xai = table["xai"]
    assert (xai["sessions"], xai["error"]) == (4, 1), "the two that ran out of turns ended at their own limit"
    call = xai["signatures"][("call", "arguments must be a JSON object")]
    assert call["sessions"] == 2 and call["n"] >= 2 and call["new"] and call["first_seen"] == "2026-12-22"
    text = es.render(out, "2026-12-22")
    assert "arguments must be a JSON object" in text and "NEW" in text and text.startswith("xai: 4 session(s)")
    assert es.render(out, "2026-01-01") == "2026-01-01: no session in the run logs"


def test_a_jsonl_row_with_a_unicode_line_separator_in_a_string_is_read_whole(tmp_path: Path) -> None:
    # json.dumps(ensure_ascii=False) writes U+2028 raw inside a string; str.splitlines() would cut the row in two.
    row = {"night": "2026-12-22", "provider": "xai", "signature": "a\u2028b", "count": 1}
    rows = [row, {"night": "2026-12-23", "provider": "gemini", "signature": "plain", "count": 2}]
    log = tmp_path / es.REPORT_DIR / es.LOG_NAME
    log.parent.mkdir(parents=True)
    log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    assert "\u2028" in log.read_text(encoding="utf-8")
    assert es.read(tmp_path) == rows
