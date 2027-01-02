"""#759 task 3: what the auditor writes is screened before it is written (``secret_screen.redact`` / ``report``).

Prose (finding and pack titles, descriptions, recommendations, wiki pages and notes) and text that leaves the host (PR
titles and bodies, the pack-summary section, issue and PR comments, the public wiki export) hold no decoy. Code an agent
copies (a pack's snippet and evidence) stays byte for byte, and its hits are reported by kind and line on the pack.
Decoys and fixtures are task 1's (``tests/test_secret_screen.py``). No network, no model."""
from __future__ import annotations

import dataclasses
import json
import logging
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from auditor import agent_pack, awaiting_evidence, fix_loop, pack_loop, secret_screen, suspension, suspension_issues
from auditor import trailers
from auditor.config import ModelProviderConfig
from auditor.contracts import CodeUnit
from auditor.llm_client import LLMClient
from conductor import draft_pr
from tests.test_secret_screen import (
    AWS_ID,
    DECOYS,
    GITHUB,
    GITHUB_PAT,
    ORDINARY,
    PEM,
    SECRETS_FILE,
    SLACK,
    STRIPE,
)
from tests.test_suspension_issues import SLUG, FakeGitHub, _red
from tests.test_wiki import FakeClient, responder
from tests.test_wiki_public import VIS
from wiki import build as build_mod
from wiki import notes as notes_mod
from wiki import public
from wiki.batch import Runner

PROSE = f"Rotate {STRIPE} and {GITHUB}; the Slack bot uses {SLACK}.\nKey:\n{PEM}\n"


def _leaks(value: object) -> list[str]:
    blob = value if isinstance(value, str) else json.dumps(value, default=repr)
    return [d for d in DECOYS if d in blob or json.dumps(d)[1:-1] in blob]


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "spend.db"))
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE", "0")
    monkeypatch.delenv("AI_AUDIT_SPEND_LANE", raising=False)


# ── the rule ─────────────────────────────────────────────────────────────────

def test_prose_is_redacted_and_code_is_reported_unchanged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    record = {"title": PROSE, "description": [PROSE], "code_snippet": SECRETS_FILE, "evidence": PROSE,
              "other": PROSE}
    out, reported = secret_screen.screen_stored(record, where="t")
    assert _leaks([out["title"], out["description"]]) == []
    assert "<secret:stripe-key>" in out["title"] and out["title"].count("\n") == PROSE.count("\n")
    assert out["code_snippet"] == SECRETS_FILE and out["evidence"] == PROSE  # byte for byte
    assert out["other"] == PROSE  # neither prose nor code: not this rule's
    assert {r["field"] for r in reported} == {"code_snippet", "evidence"}
    assert {(r["kind"], r["line"]) for r in reported if r["field"] == "code_snippet"} == {
        (h.kind, h.line) for h in secret_screen.find(SECRETS_FILE)}
    assert record["title"] == PROSE  # the caller's record is not changed
    assert _leaks(reported) == [] and _leaks(caplog.text) == []
    assert secret_screen.screen_stored({"title": ORDINARY}, where="t") == ({"title": ORDINARY}, [])


def test_a_wiki_note_is_prose_throughout() -> None:
    out, _ = secret_screen.screen_stored({"summary": PROSE, "symbols": [{"name": "x", "purpose": PROSE}],
                                          "risks": PROSE}, prose=True)
    assert _leaks(out) == []


# ── findings ─────────────────────────────────────────────────────────────────

def test_a_models_findings_hold_no_decoy_in_their_prose(monkeypatch: pytest.MonkeyPatch) -> None:
    import auditor.llm_client as lc

    unit = CodeUnit(id="demo:a.py:f", repo="demo", file_path="/m/demo/a.py", symbol="f", kind="function",
                    language="python", start_line=1, end_line=3, raw_text="def f():\n    pass\n")
    reply = json.dumps([{"severity": "HIGH", "title": f"Key {STRIPE}", "description": PROSE,
                         "recommendation": f"Revoke {GITHUB}", "line": 1}])
    monkeypatch.setattr(lc.requests, "post", lambda url, json, headers, timeout: SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"choices": [{"message": {"content": reply}}]}))
    client = LLMClient(provider_config=ModelProviderConfig(provider="openai-compatible", model="m",
                                                           endpoint="http://127.0.0.1:9/v1/chat/completions"))
    found = client.analyze_code(unit, "/m/demo")
    assert found and _leaks([dataclasses.asdict(f) for f in found]) == []
    assert "<secret:stripe-key>" in found[0].title


# ── packs ────────────────────────────────────────────────────────────────────

def _pack(snippet: str) -> agent_pack.AgentCodingPack:
    return agent_pack.AgentCodingPack(
        work_item_id="pack-demo-0123456789", kind="security", priority={"severity": "HIGH", "score": 1.0},
        repo={"name": "demo"}, location={"file_path": "app/settings.py", "line": 4, "code_snippet": snippet,
                                         "evidence": ""},
        narrative={"title": f"Key {STRIPE} committed", "description": PROSE, "recommendation": f"Revoke {GITHUB}",
                   "acceptance_criteria": [f"{SLACK} is gone"]},
        impact={}, governance={}, verification={}, repair={"intent_markdown": f"stale brief quoting {STRIPE}"},
        provenance={}, status_note=f"claimed; saw {GITHUB}")


def test_a_pack_redacts_its_prose_and_reports_its_code_byte_for_byte(tmp_path: Path) -> None:
    snippet = f'AWS_ACCESS_KEY_ID = "{AWS_ID}"\n'
    path = agent_pack.write_pack(_pack(snippet), tmp_path)
    stored = yaml.safe_load(path.read_text())
    assert stored["location"]["code_snippet"] == snippet
    assert stored["governance"]["secret_report"] == [{"field": "location.code_snippet", "kind": "aws-key", "line": 1}]
    rest = {k: v for k, v in stored.items() if k not in ("location", "repair")}  # the brief quotes the snippet
    assert _leaks(rest) == [] and "<secret:stripe-key>" in stored["narrative"]["title"]
    for brief in (stored["repair"]["intent_markdown"], path.with_suffix(".md").read_text()):
        assert [d for d in _leaks(brief) if d != AWS_ID] == []  # rebuilt from the redacted narrative
    # a later write whose code no longer holds a hit drops the report
    clean = agent_pack.AgentCodingPack.from_dict(agent_pack.load_pack(tmp_path, "pack-demo-0123456789"))
    clean.location["code_snippet"] = ORDINARY
    stored = yaml.safe_load(agent_pack.write_pack(clean, tmp_path).read_text())
    assert "secret_report" not in stored["governance"]


# ── text that leaves the host ────────────────────────────────────────────────

def _fake_forge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sent: list[Any]) -> None:
    """``create_draft_pr`` with git and gh faked: what it commits (the intent note too) and runs lands in *sent*."""
    clone = tmp_path / "scratch" / "clone"
    clone.mkdir(parents=True)
    monkeypatch.setattr(draft_pr, "scratch_clone", lambda repo, base: clone)
    monkeypatch.setattr(draft_pr, "create_repair_branch", lambda repo, slug: SimpleNamespace(branch="repair/x"))
    monkeypatch.setattr(draft_pr, "commit_repair", lambda repo, message, paths: sent.append(
        [message, *((repo / p).read_text() for p in paths)]))
    monkeypatch.setattr(draft_pr, "push_repair_branch", lambda repo, branch: SimpleNamespace(pushed=True))
    monkeypatch.setattr(draft_pr.subprocess, "run", lambda cmd, **kw: sent.append(cmd) or SimpleNamespace(
        returncode=0, stdout="https://github.com/o/r/pull/1\n", stderr=""))


def test_a_draft_pr_sends_no_decoy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []
    _fake_forge(tmp_path, monkeypatch, sent)
    draft_pr.create_draft_pr(tmp_path, repo_name="demo", title=f"Fix {STRIPE}", body=PROSE, slug="x",
                             base_branch="dev")
    assert len(sent) == 3 and _leaks(sent) == [] and "<secret:stripe-key>" in sent[1][1]  # the intent note


def test_the_fix_loops_pr_and_the_pack_loops_comment_send_no_decoy(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[list[str]] = []

    def run(cmd: list[str], **kw: Any) -> Any:
        sent.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "https://github.com/o/r/pull/2\n", "")

    class Hub:  # the handoff's labels go through REST (#1456): fixed names, but screened like the rest
        def _call(self, method: str, path: str, body: Any = None, **kw: Any) -> Any:
            sent.append([method, path, repr(body)])
            return []

    monkeypatch.setattr(fix_loop.subprocess, "run", run)
    monkeypatch.setattr(pack_loop.subprocess, "run", run)
    monkeypatch.setattr(awaiting_evidence, "GitHubHub", Hub)
    fix_loop.open_pr(tmp_path, "fix/x", f"Fix {STRIPE}", PROSE, draft=True)
    pack_loop.needs_human("https://github.com/o/r/pull/2", tmp_path, f"CI printed {GITHUB}")
    assert [c[0] for c in sent] == ["gh", "POST", "POST", "POST", "gh"] and _leaks(sent) == []


def test_the_fix_loops_commit_messages_hold_no_decoy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                     outside_models_allowed: None) -> None:
    """pack-ai-code-auditor-2d92272294: drive decoy secrets through both fix-loop commit-message paths
    (run_pack and run_ci_fix) and verify pushed git commits and INVARIANTS.md hold no unredacted gap."""
    from tests.test_fix_loop import AGENT, GROK, KEY, RESOLVED, SHARED, Api, Provider, _call, _git

    for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@example.invalid"),
                 ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@example.invalid"),
                 ("XAI_API_KEY", KEY), ("AI_AUDIT_API_TOKEN", SHARED)):
        monkeypatch.setenv(k, v)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    wt = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "dev", str(wt)], check=True)
    (wt / "pkg").mkdir()
    (wt / "pkg" / "m.py").write_text("def pages(n, size):\n    return n // size\n", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "base")
    _git(wt, "remote", "add", "origin", str(origin))
    _git(wt, "push", "-q", "origin", "dev")
    _git(wt, "checkout", "-q", "-b", "fix/pack-loop-p1")

    pack_provider = Provider(
        [_call("replace_in_file", path="pkg/m.py", old="n // size", new="-(-n // size)")],
        [_call("validate", summary=PROSE)],
    )
    res_pack = fix_loop.run_pack(
        repo="r", pack_id="p1", worktree=wt, branch="fix/pack-loop-p1", model=GROK, agent=AGENT,
        lane="pack_loop", harness_paths=(), max_validates=2, budget_usd=1.0, api_base="http://audit.invalid",
        output_dir=tmp_path / "out", post=pack_provider, api=Api(RESOLVED),
        pr=lambda *_a, **_kw: "https://github.com/o/r/pull/7",
        title="Off-by-one", file_path="pkg/m.py", kind="finding", finding_class="",
    )
    assert res_pack["result"].startswith("RESULT: resolved")

    ci_provider = Provider(
        [_call("replace_in_file", path="pkg/m.py", old="-(-n // size)", new="(n + size - 1) // size")],
        [_call("done", summary=PROSE)],
    )
    res_ci = fix_loop.run_ci_fix(
        repo="r", pack_id="p1", worktree=wt, branch="fix/pack-loop-p1",
        pr_url="https://github.com/o/r/pull/7", state="red", detail="test_m failed",
        model=GROK, agent=AGENT, lane="pack_loop", budget_usd=1.0,
        output_dir=tmp_path / "out", post=ci_provider,
    )
    assert res_ci["result"].startswith("RESULT: pushed")

    pushed_msgs = _git(origin, "log", "-2", "--format=%B", "refs/heads/fix/pack-loop-p1")
    assert _leaks(pushed_msgs) == []
    assert pushed_msgs.count("<secret:stripe-key>") == 2
    invariants = (Path(__file__).resolve().parents[1] / "INVARIANTS.md").read_text(encoding="utf-8")
    assert "for the fix loop's commit messages" not in invariants


def test_the_pack_summary_section_holds_no_decoy_from_an_old_pack(tmp_path: Path) -> None:
    pack = _pack("")
    d = agent_pack.packs_dir(tmp_path)
    d.mkdir(parents=True)
    # written before the screen existed: straight to disk, not through write_pack
    (d / f"{pack.work_item_id}.yaml").write_text(yaml.safe_dump(pack.to_dict()))
    out = trailers.summary_markdown(tmp_path, [pack.work_item_id])
    assert pack.work_item_id in out and _leaks(out) == []


def test_issue_and_pr_comments_send_no_decoy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, Any]] = []
    hub = awaiting_evidence.GitHubHub(token="t")
    monkeypatch.setattr(hub, "_call", lambda method, path, body=None: calls.append((method, path, body)))
    hub.comment("o/r", 3, PROSE)
    assert calls and _leaks(calls) == []

    gh = FakeGitHub()
    report = _red()
    report["gates"][0]["description"] = PROSE
    suspension.auto_suspend(report, output_dir=tmp_path, notify=lambda _r: None)
    done = suspension_issues.sync(tmp_path, gates_report=report, github=(SLUG, gh))
    assert done["opened"] and _leaks(gh.issues) == []


# ── the wiki ─────────────────────────────────────────────────────────────────

def test_wiki_pages_raw_drafts_and_notes_hold_no_decoy(ecosystem: Path) -> None:
    def reply(params: dict) -> str:  # the model quotes a credential in its note and in the checked page
        text = responder(params)
        if params["model"].startswith("claude-haiku"):
            return json.dumps({**json.loads(text), "summary": PROSE})
        sys0 = params["system"][0]["text"] if params.get("system") else ""
        return text if sys0.startswith("You write pages") else text + "\n" + PROSE

    rep = build_mod.build(["svc"], ecosystem, runner=Runner(ecosystem, client=FakeClient(reply=reply), poll_s=0))
    assert rep.repos["svc"].notes_written == 1 and "overview" in rep.repos["svc"].pages_written
    pages = "".join(p.read_text() for p in (ecosystem / "wiki").rglob("*.md"))
    notes = "".join(p.read_text() for p in notes_mod.notes_dir(ecosystem).rglob("*.json"))
    assert "<secret:stripe-key>" in pages and "secret:stripe-key" in notes
    assert _leaks(pages) == [] and _leaks(notes) == []


def test_a_wiki_note_holds_no_decoy(tmp_path: Path) -> None:
    job = notes_mod.NoteJob(repo="svc", path="app/settings.py", key="k", text=SECRETS_FILE)
    reply = {k: PROSE for k in notes_mod.NOTE_SCHEMA["required"]}
    assert notes_mod.save_note(job, json.dumps(reply), tmp_path)
    stored = (notes_mod.notes_dir(tmp_path) / "svc" / "k.json").read_text()
    assert _leaks(stored) == []


def test_the_public_export_holds_no_decoy_from_a_page_built_before_the_screen(wiki: Path) -> None:
    page = wiki / "wiki" / "argus-good" / "interfaces.md"
    page.write_text(page.read_text() + f"\nThe demo token is {STRIPE}.\n")
    rep = public.export(wiki, denylist_path=wiki.parent / "deny.txt", visibility=VIS.get)
    b = wiki / "wiki_public"
    assert "interfaces" in rep.exported["argus-good"]
    html = (b / "argus-good" / "interfaces.html").read_text()
    assert _leaks(html) == [] and "secret:stripe-key" in html
    assert json.loads((b / "manifest.json").read_text())["bundle_sha256"] == public.bundle_hash_of(b)


def test_the_db_stores_no_decoy_in_a_finding_title(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager

    from auditor import persistence
    from auditor.contracts import Finding

    rows: list[Any] = []

    @contextmanager
    def session() -> Any:
        yield SimpleNamespace(execute=lambda *a, **k: None, add=rows.append)

    monkeypatch.setattr(persistence, "db_session", session)
    persistence.store_findings("r1", [Finding(id="x", type="security", severity="HIGH", repo="demo",
                                              file_path="a.py", line=1, title=f"Key {STRIPE}", description="",
                                              evidence="", recommendation="", source="llm")])
    assert len(rows) == 1 and rows[0].title == "Key <secret:stripe-key>"


# ── review fixes ─────────────────────────────────────────────────────────────

def test_a_status_note_is_redacted_in_the_history_too(tmp_path: Path) -> None:
    pack = _pack("")
    pack.apply_status("claimed", f"saw {GITHUB}")
    stored = yaml.safe_load(agent_pack.write_pack(pack, tmp_path).read_text())
    assert _leaks([stored["status_note"], stored["status_history"]]) == []
    assert "<secret:github-token>" in stored["status_history"][-1]["note"]


def test_a_long_title_is_screened_before_its_cell_cuts_it(tmp_path: Path) -> None:
    from tests.test_secret_screen import JWT

    pack = _pack("")
    pack.narrative["title"] = "Hardcoded session token in the config loader, quoted here: " + JWT
    d = agent_pack.packs_dir(tmp_path)
    d.mkdir(parents=True)
    (d / f"{pack.work_item_id}.yaml").write_text(yaml.safe_dump(pack.to_dict()))
    out = trailers.summary_markdown(tmp_path, [pack.work_item_id])
    assert "eyJ" not in out  # no part of the cut value, however short
    assert "quoted here: <secret:jwt>" in out


def test_a_draft_pr_without_the_detector_is_a_failed_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []
    _fake_forge(tmp_path, monkeypatch, sent)

    def unavailable(text: str, **kw: Any) -> str:
        raise secret_screen.ScreenUnavailable("no detector")

    monkeypatch.setattr(secret_screen, "redact", unavailable)
    res = draft_pr.create_draft_pr(tmp_path, repo_name="demo", title="t", body="b", slug="x", base_branch="dev")
    assert res.draft is None and "secret screen unavailable" in res.error
    assert not [c for c in sent if c[:3] == ["gh", "pr", "create"]] and len(sent) == 1  # only `gh --version`


def test_the_night_top_findings_hold_no_decoy() -> None:
    from conductor import wrapup

    tops = wrapup.top_findings_from_worker_results([{"repo": "demo", "findings": [
        {"severity": "HIGH", "title": f"Key {STRIPE} in settings"}]}])
    assert tops and _leaks([t.title for t in tops]) == []


def test_the_public_export_screens_markdown_before_rendering_it(wiki: Path) -> None:
    from tests.test_secret_screen import URL_PASSWORD

    page = wiki / "wiki" / "argus-good" / "interfaces.md"
    # underscores that markdown would read as emphasis and split the value
    page.write_text(page.read_text() + f"\nCache at redis://:{URL_PASSWORD}_x_y@cache:6379.\n")
    public.export(wiki, denylist_path=wiki.parent / "deny.txt", visibility=VIS.get)
    html = (wiki / "wiki_public" / "argus-good" / "interfaces.html").read_text()
    assert URL_PASSWORD not in html
    assert "&lt;secret:url-password&gt;" in html and 'href="secret:' not in html  # text, not an autolink


@pytest.mark.parametrize("bad", [f"token={GITHUB}".encode(), bytearray(b"secret"), 123, None])
def test_redact_fails_closed_on_non_string_input(bad: Any) -> None:
    """pack-ai-code-auditor-1fd60d11d9: non-str input must raise ScreenUnavailable rather than pass through unscreened."""
    with pytest.raises(secret_screen.ScreenUnavailable):
        secret_screen.redact(bad)
    assert secret_screen.redact("") == ""


def test_screen_stored_keeps_prose_redaction_sticky_under_nested_code_keys(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    tok = GITHUB
    record = {"note": {"diff": f"leaked {tok}", tok: f"val {tok}"}}
    screened, _ = secret_screen.screen_stored(record, where="t")
    assert tok not in str(screened)
    assert tok not in caplog.text
    prose_rec, _ = secret_screen.screen_stored({"diff": f"leaked {tok}", tok: f"val {tok}"}, where="t", prose=True)
    assert tok not in str(prose_rec)
    assert tok not in caplog.text


def test_no_test_file_holds_a_whole_github_token() -> None:
    """pack-ai-code-auditor-1a1dd132e0: a decoy is split or imported from ``tests/test_secret_screen.py``, never whole."""
    # Match the token shapes scanners flag, including inside a URL. secret_screen.find merges an overlapping
    # url-password over the GitHub hit, so filtering its kinds would miss that form.
    classic = re.compile(r"gh[pousr]_[A-Za-z0-9_]{36}")
    github_pat = dict(secret_screen.BUILTIN)["github-pat"]

    def holds(text: str) -> bool:
        return bool(classic.search(text) or github_pat.search(text))

    assert holds(GITHUB) and holds(GITHUB_PAT)
    assert holds(f"https://x-access-token:{GITHUB}@github.com/o/r.git")
    root = Path(__file__).resolve().parent
    hits: list[str] = []
    scanned = 0
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        scanned += 1
        hits.extend(f"{path.relative_to(root)}:{n}" for n, line in enumerate(text.splitlines(), 1) if holds(line))
    assert scanned, "no test file was read"
    assert hits == [], "build the decoy by concatenation, or import it from tests/test_secret_screen.py"
