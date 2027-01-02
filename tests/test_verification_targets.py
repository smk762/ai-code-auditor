"""Verification targets (#917): each fixture repo (Python, TypeScript/JavaScript, Rust, Go) yields its state machine,
retry, lease, round-trip and money code as ranked targets with the tool for its language and the property to state;
tests, vendored, generated, UI and CRUD code never do, however strong their signals; substrings and lease-error
handling are not signals; a switch that only reads a state is no state machine; the mirror's origin/dev is read
through git and nothing is written under it; no model or network is called; and nothing that resolves, closes or gates
packs reads the report."""
from __future__ import annotations

import ast
import hashlib
import json
import re
import socket
import subprocess
from pathlib import Path
from typing import Any

import pytest

from auditor import verification_targets as vt
from auditor.repo_paths import MirrorsUnreadable
from auditor.repo_tree import DictTree

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "verification_targets"


def _files(lang: str) -> dict[str, str]:
    root = FIXTURES / lang
    return {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8") for p in sorted(root.rglob("*"))
            if p.is_file()}


def _assess(lang: str) -> dict[str, Any]:
    return vt.assess(DictTree(_files(lang)))


# ── detection and ranking, one fixture repo per language ────────────────────

EXPECTED = {
    "python": [("billing/orders.py", "Order.fire", vt.STATE_MACHINE),
               ("net/client.py", "fetch_with_retry", vt.RETRY),
               ("wire/codec.py", "encode_frame / decode_frame", vt.ROUND_TRIP)],
    "typescript": [("src/sync/connection.ts", "Connection.handle", vt.STATE_MACHINE),
                   ("src/lib/message.ts", "serializeMessage / deserializeMessage", vt.ROUND_TRIP),
                   ("src/lib/retry.mjs", "withBackoff", vt.RETRY)],
    "rust": [("src/peer.rs", "Peer.on_event", vt.STATE_MACHINE),
             ("src/lease.rs", "LeaseTable.acquire", vt.CONCURRENCY),
             ("src/token.rs", "Version: Display / FromStr", vt.ROUND_TRIP)],
    "go": [("fsm/fsm.go", "Machine.Fire", vt.STATE_MACHINE),
           ("ledger/ledger.go", "Transfer", vt.MONEY),
           ("retry/retry.go", "Do", vt.RETRY)],
}
TOOL = {"python": "hypothesis", "typescript": "fast-check", "rust": "proptest", "go": "rapid"}


@pytest.mark.parametrize("lang", sorted(EXPECTED))
def test_each_fixture_repo_yields_its_targets_ranked_strongest_first(lang: str) -> None:
    r = _assess(lang)
    got = [(t["path"], t["symbol"], t["kind"]) for t in r["targets"]]
    assert got == EXPECTED[lang]
    scores = [t["score"] for t in r["targets"]]
    assert scores == sorted(scores, reverse=True) and min(scores) >= vt.MIN_SCORE
    assert r["targets"][0]["score"] > r["targets"][-1]["score"]  # an explicit state machine outranks one signal
    for t in r["targets"]:
        assert t["signals"] and all(s["line"] >= 1 for s in t["signals"])
        assert t["tool"]["name"] in (TOOL[lang], "fast-check")


@pytest.mark.parametrize("lang", sorted(EXPECTED))
def test_a_named_state_machine_gets_a_statechart_and_a_spec_and_its_field_in_the_property(lang: str) -> None:
    sm, *rest = _assess(lang)["targets"]
    assert sm["statechart"]["helps"] is True and sm["spec"] and "TLA+" in sm["spec"]
    assert re.search(r"`(self|this|m)\.state`", sm["property"])
    assert all(t["statechart"]["helps"] is False for t in rest)
    assert all(t["spec"] is None for t in rest if t["kind"] in (vt.ROUND_TRIP, vt.MONEY))


def test_round_trip_and_money_properties_and_rust_display_fromstr() -> None:
    by = {t["kind"]: t for lang in EXPECTED for t in _assess(lang)["targets"]}
    assert _assess("python")["targets"][2]["property"].startswith("`decode_frame(encode_frame(x)) == x`")
    assert "parse::<Version>()" in _assess("rust")["targets"][2]["property"]
    assert "conserved" in by[vt.MONEY]["property"]


@pytest.mark.parametrize("lang", sorted(EXPECTED))
def test_skipped_code_never_yields_a_target_though_its_signals_are_strong(lang: str) -> None:
    files = _files(lang)
    r = vt.assess(DictTree(files))
    picked = {t["path"] for t in r["targets"]}
    skipped = {p for p, text in files.items() if (vt.language(p) or p.endswith(vt.UI_SUFFIXES))
               and (vt.skip_reason(p) or vt.generated_head(text))}
    assert skipped and not (skipped & picked)
    # each skipped copy would score as a target if it were read: the skip is what keeps it out
    strong = [p for p in skipped if vt.language(p) and max(
        (c.score for c in vt.file_candidates(p, files[p]) or []), default=0) >= vt.MIN_SCORE]
    assert strong
    assert sum(r["skipped"].values()) == len(skipped)


@pytest.mark.parametrize(("path", "why"), [
    ("tests/helpers.py", "test"), ("src/x.test.ts", "test"), ("pkg/fsm_test.go", "test"), ("benches/b.rs", "test"),
    ("src/__mocks__/api.ts", "test"), ("tests/fixtures/x/a.py", "fixture or vendored"),
    ("vendor/lib/a.go", "fixture or vendored"), ("third_party/z.c", "fixture or vendored"),
    ("proto/m_pb2.py", "generated"), ("api/zz_generated.go", "generated"), ("types/index.d.ts", "generated"),
    ("dist/app.js", "generated"), ("web/app.min.js", "generated"), ("package-lock.json", "generated"),
    ("src/components/Badge.ts", "ui"), ("src/App.tsx", "ui"), ("web/Widget.vue", "ui"), ("app/ui/panel.py", "ui"),
    ("shop/models.py", "crud"), ("shop/views.py", "crud"), ("api/routes/orders.ts", "crud"),
    ("db/migrations/0001_init.py", "crud"), ("README.md", "language"),
    ("src/sync/engine.py", ""), ("pkg/ledger/ledger.go", ""), ("src/lib.rs", ""), ("core/fsm.cpp", ""),
])
def test_skip_reason(path: str, why: str) -> None:
    assert vt.skip_reason(path) == why


def test_an_excluded_glob_skips_a_file() -> None:
    r = vt.assess(DictTree(_files("python")), exclude=["billing/**"])
    assert all(t["path"] != "billing/orders.py" for t in r["targets"]) and r["skipped"]["excluded"] == 1


def test_a_crud_setter_and_a_plain_helper_are_not_targets() -> None:
    cands = vt.file_candidates("util/text.py", _files("python")["util/text.py"])
    assert cands is not None and vt.rank(cands) == []


@pytest.mark.parametrize("src", [
    # "currency" is in "concurrency", "tax" is in "syntax", "fee" is in "feedback";
    # present as substrings, rejected because matching is token-based
    "def f(concurrency, syntax, feedback):\n    a = concurrency + syntax\n    b = feedback * 2 + a\n    return round(b)\n",
    # "lease" is in "release"; matching is token-based, and catching a lease's errors is not lease logic
    ("def f(lock, broker):\n    try:\n        broker.acquire()\n    except GpuLeaseTimeout:\n        lock.release()\n"
     "    finally:\n        lock.release()\n"),
    # "ttl" is in "settle" and "tries" is in "entries"; rejected because matching is token-based
    "def f(entries, now):\n    for e in entries:\n        settle(e)\n    return now > 3\n",
    # a status set once, or to a computed value, is no state machine
    "def f(job, status):\n    job.status = status\n    job.status = compute(job)\n    return job\n",
])
def test_substrings_error_handling_and_single_writes_are_not_signals(src: str) -> None:
    cands = vt.file_candidates("core/x.py", src)
    assert cands is not None and vt.rank(cands) == [], [c.signals for c in cands]


def test_substring_overlaps_are_present_and_matching_is_token_based() -> None:
    """The non-signal fixtures contain the signal words. They miss because matching is token-based, not because
    the letters are absent, which is the claim the comments used to make."""
    overlaps = (
        ("concurrency", "currency"), ("syntax", "tax"), ("feedback", "fee"),
        ("release", "lease"), ("settle", "ttl"), ("entries", "tries"),
    )
    for host, needle in overlaps:
        assert needle in host
    assert vt.ident_hits(" ".join(host for host, _ in overlaps),
                         vt.MONEY_WORDS | vt.CONC_WORDS | vt.EXPIRY_WORDS | vt.RETRY_WORDS) == []
    named = (("concurrency", "currency"), ("release", "lease"), ("syntax", "tax"), ("settle", "ttl"))
    src = Path(vt.__file__).read_text(encoding="utf-8")
    matcher = re.sub(r"\s+", " ", src[src.index("never a substring"):src.index("RETRY_WORDS")])
    for host, needle in named:
        assert f'"{needle}" is in "{host}"' in matcher
        assert f'"{needle}" is not in "{host}"' not in matcher
        assert f'"{needle}" not in "{host}"' not in matcher
    assert "token-based" in matcher
    own = Path(__file__).read_text(encoding="utf-8")
    at = own.index("def test_substrings_error_handling_and_single_writes_are_not_signals")
    deco = re.sub(r"\s+", " ", own[own.rindex("@pytest.mark.parametrize", 0, at):at])
    for host, needle in overlaps:
        assert f'"{needle}" is in "{host}"' in deco
        assert f'"{needle}" is not in "{host}"' not in deco
        assert f'"{needle}" not in "{host}"' not in deco
    assert "token-based" in deco


def test_a_lease_kept_in_a_map_is_strong_and_one_only_taken_is_not() -> None:
    keeps = ("class Book:\n    def grant(self, key, now, ttl):\n        if key in self.leases:\n            return None\n"
             "        self.leases[key] = now + ttl\n        return key\n")
    takes = "def run(broker):\n    lease = broker.lease('gpu')\n    work(lease)\n    return lease\n"
    assert [c.symbol for c in vt.rank(vt.file_candidates("core/book.py", keeps) or [])] == ["Book.grant"]
    assert vt.rank(vt.file_candidates("core/run.py", takes) or []) == []


def test_one_target_per_file_and_at_most_top() -> None:
    files = _files("python")
    files["billing/more.py"] = files["billing/orders.py"].replace("class Order:", "class Order2:") + \
        files["net/client.py"].replace("import time", "")
    r = vt.assess(DictTree(files), top=2)
    paths = [t["path"] for t in r["targets"]]
    assert len(paths) == 2 and len(set(paths)) == 2 and r["candidates"] > 2


def test_a_long_function_doing_everything_ranks_below_a_focused_one() -> None:
    focused = _files("python")["billing/orders.py"]
    body = "\n".join(f"    x{i} = {i}" for i in range(vt.LONG_UNIT_LINES * 2))
    sprawling = ("import time\n\ndef run(self, ledger):\n    for attempt in range(3):\n        time.sleep(1)\n"
                 "    self.leases[1] = ledger.cost + ledger.fee\n    total = ledger.amount - ledger.tax\n"
                 f"    total = round(ledger.price * total)\n{body}\n")
    cands = (vt.file_candidates("billing/orders.py", focused) or []) + (vt.file_candidates("core/run.py", sprawling)
                                                                         or [])
    assert vt.rank(cands)[0].path == "billing/orders.py"


def test_a_constructor_is_never_a_target() -> None:
    src = ("class Book:\n    def __init__(self, key, now, ttl):\n        self.leases = {}\n"
           "        self.leases[key] = now + ttl\n        self.fencing = 0\n")
    assert vt.rank(vt.file_candidates("core/book.py", src) or []) == []
    assert vt.rank(vt.file_candidates("core/book.py", src.replace("__init__", "grant")) or [])


def test_a_python_file_that_does_not_parse_is_listed_never_silently_clean() -> None:
    r = vt.assess(DictTree({"core/broken.py": "def f(:\n", "core/ok.py": "x = 1\n"}))
    assert r["unparsed"] == ["core/broken.py"] and r["targets"] == []


# ── the tool and the property follow the language and the kind ─────────────

@pytest.mark.parametrize(("lang", "name", "stateful_word"), [
    ("python", "hypothesis", "RuleBasedStateMachine"), ("typescript", "fast-check", "fc.commands"),
    ("javascript", "fast-check", "fc.commands"), ("rust", "proptest", "proptest-state-machine"),
    ("go", "rapid", "t.Repeat"), ("c", "CBMC", "sequence of"), ("cpp", "CBMC", "sequence of"),
])
def test_tool_per_language_and_kind(lang: str, name: str, stateful_word: str) -> None:
    for kind in vt.KINDS:
        t = vt.suggest(lang, kind)
        assert t["name"] == name
        assert (stateful_word in t["how"]) == (kind in vt.STATEFUL)
        # Dafny and Lean are only ever mentioned, and only for an algorithm (round trips, money)
        assert "Dafny" not in t["name"] and "Dafny" not in t["how"]
        assert any("Dafny" in a for a in t["also"]) == (kind in (vt.ROUND_TRIP, vt.MONEY))
    assert any("Kani" in a for a in vt.suggest("rust", vt.STATE_MACHINE)["also"])
    if lang == "cpp":
        assert any("rapidcheck" in a for a in vt.suggest(lang, vt.ROUND_TRIP)["also"])


def test_every_kind_has_a_one_line_property() -> None:
    for kind in vt.KINDS:
        p = vt.property_for(kind, detail={})
        assert p and "\n" not in p and len(p) < 140


def test_c_and_cpp_files_are_read() -> None:
    src = ("enum conn_state { IDLE, OPEN, CLOSED };\n\nint conn_fire(struct conn *c, int ev)\n{\n"
           "    switch (c->state) {\n    case IDLE: c->state = OPEN; break;\n    case OPEN: c->state = CLOSED; break;\n"
           "    default: break;\n    }\n    return 0;\n}\n")
    r = vt.assess(DictTree({"src/conn.c": src}))
    assert [(t["symbol"], t["kind"], t["tool"]["name"]) for t in r["targets"]] == [("conn_fire", vt.STATE_MACHINE,
                                                                                   "CBMC")]


def test_a_rust_raw_string_closes_only_with_its_own_hash_count() -> None:
    # r#"a " // b"# is one string: the inner quote must not end it early, so the // is not a comment and
    # the code after it stays code.
    src = 'let a = r#"a " // b"#; let c = 1;\n'
    code, bare = vt.views(src, "rust")
    assert "let c = 1;" in code and 'r#"a " // b"#' in code
    assert "let c = 1;" in bare
    # a raw string with no hashes still ends at its first quote
    code, bare = vt.views('let a = r"x"; let d = 2;\n', "rust")
    assert "let d = 2;" in bare


# ── the mirror: origin/dev through git, never the working tree, never a write ─

def _git(cwd: Path, *a: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


def _mirror(tmp: Path, files: dict[str, str]) -> tuple[Path, Path]:
    repo = tmp / "demo"
    for p, t in files.items():
        (repo / p).parent.mkdir(parents=True, exist_ok=True)
        (repo / p).write_text(t)
    _git(tmp, "init", "-q", "-b", "dev", str(repo))
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "x")
    _git(repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
    cfg = tmp / "mirrors.yaml"
    cfg.write_text(f"mirrors:\n  - name: demo\n    path: {repo}\n  - name: gone\n    path: {tmp}/nope\n")
    return repo, cfg


def _snapshot(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_run_reads_origin_dev_and_never_writes_the_mirror(tmp_path: Path) -> None:
    repo, cfg = _mirror(tmp_path, _files("go"))
    (repo / "fsm" / "fsm.go").unlink()  # the working tree is not what is read
    (repo / "extra").mkdir()
    (repo / "extra" / "peer.go").write_text(_files("go")["fsm/fsm.go"])
    before = _snapshot(repo)
    rep = vt.run(tmp_path / "out", mirrors_path=cfg, excludes={})
    assert _snapshot(repo) == before
    demo = rep["repos"]["demo"]
    assert demo["dev_sha"] == _git(repo, "rev-parse", "origin/dev").strip()
    assert [t["path"] for t in demo["targets"]] == [p for p, _, _ in EXPECTED["go"]]
    assert vt.load_report(tmp_path / "out") == json.loads(json.dumps(rep, default=str))
    assert "report_only" in rep


def test_an_unreadable_mirror_is_unknown_and_a_typo_is_refused(tmp_path: Path) -> None:
    repo, cfg = _mirror(tmp_path, _files("python"))
    r = vt.run(tmp_path / "out", mirrors_path=cfg, excludes={})
    assert r["repos"]["gone"]["status"] == "unknown" and "no mirror" in r["repos"]["gone"]["reason"]
    _git(repo, "update-ref", "-d", "refs/remotes/origin/dev")
    r = vt.run(tmp_path / "out", mirrors_path=cfg, excludes={}, repos=["demo"])
    assert r["repos"]["demo"]["status"] == "unknown" and "origin/dev" in r["repos"]["demo"]["reason"]
    assert r["summary"]["unknown"] == ["demo", "gone"]  # the other repo kept its last result
    with pytest.raises(ValueError, match="typo"):
        vt.run(tmp_path / "out", mirrors_path=cfg, repos=["typo"])


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*a: Any, **k: Any) -> None:
        raise AssertionError("a network connection was attempted")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def test_no_model_or_network_call(tmp_path: Path, no_network) -> None:
    _, cfg = _mirror(tmp_path, _files("rust"))
    assert vt.run(tmp_path / "out", mirrors_path=cfg, excludes={})["summary"]["targets"] == 3
    src = Path(vt.__file__).read_text(encoding="utf-8")
    assert not re.search(r"anthropic|openai|llm_client|requests|httpx|urllib|spend_ledger", src)


# ── the CLI and the API serve it; nothing that gates reads it ───────────────

def test_the_cli_prints_targets_and_json(tmp_path: Path, monkeypatch, capsys) -> None:
    import cli

    _, cfg = _mirror(tmp_path, _files("typescript"))
    real_run = vt.run
    monkeypatch.setattr(vt, "run", lambda out, **kw: real_run(out, mirrors_path=cfg, excludes={}, **kw))
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr("sys.argv", ["ai-audit", "verification-targets"])
    cli.main()
    out = capsys.readouterr().out
    assert "src/sync/connection.ts" in out and "fast-check" in out and "statechart" in out
    monkeypatch.setattr("sys.argv", ["ai-audit", "verification-targets", "--cached", "--json", "--repo", "demo"])
    cli.main()
    rep = json.loads(capsys.readouterr().out)
    assert list(rep["repos"]) == ["demo"] and len(rep["repos"]["demo"]["targets"]) == 3


def test_the_api_serves_the_report_and_one_repo(client, tmp_path: Path) -> None:
    assert client.get("/audit/verification-targets.json").status_code == 404
    (tmp_path / "m").mkdir()
    _, cfg = _mirror(tmp_path / "m", _files("python"))
    vt.run(tmp_path, mirrors_path=cfg, excludes={})
    assert set(client.get("/audit/verification-targets.json").json()["repos"]) == {"demo", "gone"}
    one = client.get("/audit/verification-targets.json", params={"repo": "demo"}).json()
    assert list(one["repos"]) == ["demo"] and one["repos"]["demo"]["targets"][0]["symbol"] == "Order.fire"
    assert client.get("/audit/verification-targets.json", params={"repo": "typo"}).status_code == 404


def test_the_api_docstring_lists_the_route() -> None:
    from auditor import audit_api

    assert "GET  /audit/verification-targets.json" in (audit_api.__doc__ or "")


def test_nothing_that_resolves_closes_gates_or_decides_autonomy_reads_it() -> None:
    root = Path(vt.__file__).resolve().parent
    allowed = {root / "verification_targets.py", root / "verification_packs.py", root / "audit_api.py"}
    for f in [*root.rglob("*.py"), *(root.parent / "conductor").rglob("*.py"), *(root.parent / "pipelines").rglob("*.py")]:
        if f in allowed:
            continue
        src = f.read_text(encoding="utf-8")
        assert not re.search(r"verification_targets|verification_packs", src), (
            f"{f} reads the verification-targets report or pack emitter"
        )
    api = (root / "audit_api.py").read_text(encoding="utf-8")
    readers = []
    for fn in ast.walk(ast.parse(api)):
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and "verification_targets" in ast.unparse(fn):
            readers.append([d.args[0].value for d in fn.decorator_list if isinstance(d, ast.Call) and d.args
                            and isinstance(d.args[0], ast.Constant)])
    assert readers == [["/audit/verification-targets.json"]]


# ── review of #943: each finding's snippet ───────────────────────────────────

def _signals(path: str, src: str, symbol: str) -> set[str]:
    cands = vt.file_candidates(path, src) or []
    return {s.signal for c in cands if c.symbol == symbol for s in c.signals}


def _symbols(path: str, src: str) -> set[str]:
    return {c.symbol for c in vt.file_candidates(path, src) or []}


def test_review_brace_on_the_signature_line_is_the_body() -> None:
    ts = ("export class Conn {\n  handle(event) {\n    const x = 1;\n    switch (this.state) {\n"
          "      case 1: this.state = S.Open; break;\n      default: this.state = S.Closed;\n    }\n  }\n\n"
          "  other() {\n    return 2;\n  }\n}\n")
    assert "switch_on_state" in _signals("src/conn.ts", ts, "Conn.handle")
    first = ("export class Conn {\n  handle(event) {\n    switch (this.state) {\n      case 1: this.state = S.Open;\n"
             "      default: this.state = S.Closed;\n    }\n    return 1;\n  }\n}\n")
    unit = next(u for u in vt.units(first, "typescript")[0] if u.name == "handle")
    assert (unit.start, unit.end) == (2, 8)  # ends at the method's own brace, not the switch's
    c = ("int conn_fire(struct conn *c, int ev) {\n    int r = 0;\n    switch (c->state) {\n"
         "    case IDLE: c->state = OPEN; break;\n    default: c->state = CLOSED;\n    }\n    return r;\n}\n")
    assert "switch_on_state" in _signals("src/conn.c", c, "conn_fire")


def test_review_a_brace_inside_the_signature_is_not_the_body() -> None:
    go = ("package fsm\n\nfunc (m *Machine) Fire(ev interface{}) error {\n\tswitch m.state {\n"
          "\tcase Stopped:\n\t\tm.state = Running\n\tdefault:\n\t\tm.state = Stopped\n\t}\n\treturn nil\n}\n")
    assert "switch_on_state" in _signals("fsm/fsm.go", go, "Machine.Fire")
    ts = ("export function apply({ a, b }: Opts) {\n  switch (state.phase) {\n    case 1: return a;\n"
          "    default: return b;\n  }\n}\n")
    assert "switch_on_state" in _signals("src/apply.ts", ts, "apply")


def test_review_an_arrow_or_a_now_parameter_is_not_an_expiry_check() -> None:
    rs = ("impl Tok {\n    pub fn valid(&self, now: u64) -> bool {\n        let e = self.expires;\n"
          "        let _ = (e, now);\n        true\n    }\n}\n")
    assert "expiry_check" not in _signals("src/tok.rs", rs, "Tok.valid")
    real = ("impl Tok {\n    pub fn valid(&self, now: u64) -> bool {\n        let ok = now < self.expires;\n"
            "        ok && !self.revoked\n    }\n}\n")
    assert "expiry_check" in _signals("src/tok.rs", real, "Tok.valid")


def test_review_a_pointer_type_is_not_arithmetic() -> None:
    go = ("package ledger\n\nfunc (l *Ledger) Record(entry *Payment, fees []Fee) error {\n"
          "\tvar last *Invoice = l.lastInvoice\n\tl.entries = append(l.entries, entry)\n\t_ = last\n\treturn nil\n}\n")
    assert "money_arithmetic" not in _signals("ledger/ledger.go", go, "Ledger.Record")


def test_a_module_level_transition_table_with_no_function_is_kept() -> None:
    src = "transitions = {\n    'idle': 'run',\n}\n"
    cands = vt.file_candidates("core/table.py", src)
    assert cands is not None and [c.symbol for c in cands] == ["transitions"]


def test_a_table_read_only_by_a_constructor_is_not_an_orphan() -> None:
    # long enough to be skipped inside the candidate loop, and too short to enter that loop at all
    bodies = (
        "TRANSITIONS = {\n    'idle': 'run',\n}\n\n"
        "class Machine:\n    def __init__(self, start):\n"
        "        self.state = TRANSITIONS.get(start, 'idle')\n"
        "        self.ready = True\n",
        "TRANSITIONS = {\n    'idle': 'run',\n}\n\n"
        "class Machine:\n    def __init__(self):\n        self.state = TRANSITIONS['idle']\n",
    )
    for body in bodies:
        assert "TRANSITIONS" not in _symbols("core/machine.py", body)
        assert "Machine.__init__" not in _symbols("core/machine.py", body)
        report = vt.assess(DictTree({"core/machine.py": body}))
        assert report["candidates"] == 0 and report["targets"] == []


def test_a_shorter_transition_table_name_is_not_referenced_by_a_longer_one() -> None:
    # `n in detail` treated transitions as read when a unit only mentioned transitions_v2, so the real table
    # never got its standalone candidate. Match the backticked name the signal actually records.
    read_by_fn = (
        "transitions = {\n    'idle': 'run',\n}\n\n"
        "transitions_v2 = {\n    'idle': 'run',\n}\n\n"
        "def advance(event, state):\n"
        "    nxt = transitions_v2.get(event)\n"
        "    return nxt or state\n"
    )
    read_by_ctor = (
        "transitions = {\n    'idle': 'run',\n}\n\n"
        "transitions_v2 = {\n    'idle': 'run',\n}\n\n"
        "class Machine:\n    def __init__(self, start):\n"
        "        self.state = transitions_v2.get(start, 'idle')\n"
        "        self.ready = True\n"
    )
    for src in (read_by_fn, read_by_ctor):
        cands = vt.file_candidates("core/machine.py", src)
        assert cands is not None
        kept = [c for c in cands if c.symbol == "transitions"]
        assert len(kept) == 1 and kept[0].signals[0].detail == "the transition table `transitions`"
        assert all(c.symbol != "transitions_v2" for c in cands)
    report = vt.assess(DictTree({"core/machine.py": read_by_ctor}))
    assert report["candidates"] == 1
    assert [t["symbol"] for t in report["targets"]] == ["transitions"]


def test_review_a_local_list_named_transitions_is_no_table() -> None:
    src = ("def log_all(events):\n    transitions = []\n    for e in events:\n        transitions.append(e)\n"
           "    return transitions\n")
    assert vt.rank(vt.file_candidates("core/log.py", src) or []) == []


def test_review_a_file_too_deep_to_parse_is_unparsed_and_the_run_finishes(tmp_path: Path) -> None:
    deep = "x = " + "+".join(["1"] * 10_000) + "\n"
    r = vt.assess(DictTree({"core/deep.py": deep, **_files("python")}))
    assert "core/deep.py" in r["unparsed"] and r["targets"]


def test_review_an_unreadable_mirrors_config_keeps_the_last_report(tmp_path: Path, monkeypatch, capsys) -> None:
    import cli

    _, cfg = _mirror(tmp_path, _files("go"))
    vt.run(tmp_path / "out", mirrors_path=cfg, excludes={})
    before = (tmp_path / "out" / vt.REPORT_NAME).read_text()
    cfg.write_text("mirrors: [unclosed\n")
    with pytest.raises(MirrorsUnreadable):
        vt.run(tmp_path / "out", mirrors_path=cfg, excludes={})
    assert (tmp_path / "out" / vt.REPORT_NAME).read_text() == before
    real_run = vt.run
    monkeypatch.setattr(vt, "run", lambda out, **kw: real_run(out, mirrors_path=cfg, excludes={}, **kw))
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr("sys.argv", ["ai-audit", "verification-targets"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code not in (0, None) and (tmp_path / "out" / vt.REPORT_NAME).read_text() == before


def test_a_single_word_all_caps_constant_is_not_lease_logic() -> None:
    # A one-word constant is still a constant: the scanner must not treat it as lease logic to check.
    for name in ("LEASE", "CAS", "SETNX", "FENCING", "_LEASE"):
        src = f"def configure(limit):\n    cap = {name}\n    return cap + limit\n"
        assert "lease_or_idempotency" not in _signals("core/cfg.py", src, "configure"), name
    real = "def configure(limit):\n    cap = lease\n    return cap + limit\n"
    assert "lease_or_idempotency" in _signals("core/cfg.py", real, "configure")


@pytest.mark.parametrize("fn", ["pg_advisory_xact_lock", "pg_try_advisory_xact_lock", "pg_advisory_lock"])
def test_review_every_postgres_advisory_lock_counts(fn: str) -> None:
    src = (f"def migrate(conn):\n    conn.execute(\"SELECT {fn}(42)\")\n    conn.execute(\"ALTER TABLE t ADD c int\")\n"
           "    return conn\n")
    assert "lease_or_idempotency" in _signals("db/migrate.py", src, "migrate")


def test_review_a_cpp_method_inside_a_class_is_read() -> None:
    src = ("class Conn {\npublic:\n    void fire(int ev) {\n        switch (state) {\n"
           "        case 0: state = OPEN; break;\n        default: state = CLOSED;\n        }\n    }\n"
           "private:\n    int state;\n};\n")
    assert "switch_on_state" in _signals("core/conn.cpp", src, "Conn.fire")


def test_review_a_go_unnamed_receiver_names_its_type() -> None:
    src = "package fsm\n\nfunc (Machine) Fire(ev int) error {\n\tx := ev\n\t_ = x\n\treturn nil\n}\n"
    assert vt.units(src, "go")[0][0].symbol == "Machine.Fire"


def test_round_trips_does_not_dedupe_unrelated_pairs_sharing_start_lines() -> None:
    us = [
        vt.Unit("encode_frame", "CodecA", 1, 4),
        vt.Unit("decode_frame", "CodecA", 5, 8),
        vt.Unit("encode_packet", "CodecB", 1, 4),
        vt.Unit("decode_packet", "CodecB", 5, 8),
    ]
    pairs = vt.round_trips(us)
    assert [(ua.symbol, ub.symbol) for ua, ub, _ in pairs] == [
        ("CodecA.encode_frame", "CodecA.decode_frame"),
        ("CodecB.encode_packet", "CodecB.decode_packet"),
    ]


def test_round_trips_pairs_every_unit_of_the_same_shape_and_verb() -> None:
    """Same owner and name twice (an overload, or two classes) must each pair, not only the first unit seen."""
    src = (
        "class Codec:\n"
        "    def encode_frame(self, data):\n"
        "        out = bytes(data)\n"
        "        return out\n"
        "\n"
        "    def encode_frame(self, data):\n"
        "        out = list(data)\n"
        "        return out\n"
        "\n"
        "    def decode_frame(self, raw):\n"
        "        out = bytes(raw)\n"
        "        return out\n"
        "\n"
        "    def decode_frame(self, raw):\n"
        "        out = list(raw)\n"
        "        return out\n"
    )
    cands = vt.file_candidates("wire/codec.py", src)
    assert cands is not None
    pairs = [c for c in cands if any(s.signal == "round_trip_pair" for s in c.signals)]
    assert [(c.line, c.symbol) for c in pairs] == [
        (2, "Codec.encode_frame / Codec.decode_frame"),
        (2, "Codec.encode_frame / Codec.decode_frame"),
        (6, "Codec.encode_frame / Codec.decode_frame"),
        (6, "Codec.encode_frame / Codec.decode_frame"),
    ]
    # a unit object listed twice is still one half: the pair is not emitted again
    encode = vt.Unit("encode_packet", "Wire", 1, 4)
    decode = vt.Unit("decode_packet", "Wire", 5, 8)
    assert [(ua.start, ub.start) for ua, ub, _ in vt.round_trips([encode, decode, encode])] == [(1, 5)]


def test_an_unnamed_state_signal_does_not_hide_a_later_field(monkeypatch) -> None:
    # file_candidates must not stop at the first switch_on_state/state_writes detail when it has no `name`.
    src = (FIXTURES / "python" / "billing" / "orders.py").read_text(encoding="utf-8")
    real = vt.unit_signals

    def leading_unnamed(u, lang, *, tables, enums):
        sig = real(u, lang, tables=tables, enums=enums)
        if u.name == "fire":
            sig.insert(0, vt.Signal("switch_on_state", vt.STATE_MACHINE, 3, u.start,
                                    "switch on a state field"))
        return sig

    monkeypatch.setattr(vt, "unit_signals", leading_unnamed)
    cands = vt.file_candidates("billing/orders.py", src) or []
    fire = next(c for c in cands if c.symbol == "Order.fire")
    first = next(s for s in fire.signals if s.signal in ("switch_on_state", "state_writes"))
    assert "`" not in first.detail
    assert fire.detail.get("field") == "self.state"
    assert "`self.state`" in fire.as_target()["property"]


# ── a switch that only reads a state is no state machine (#917) ─────────────
# The shapes are the ones the scanned repos' mirrors hold (names changed): of the four functions there that switch
# on a state, one names it for display and one dispatches on it (neither moves it), and two write it.

def _score(path: str, src: str, symbol: str) -> int:
    return max(c.score for c in vt.file_candidates(path, src) or [] if c.symbol == symbol)


READS_ONLY = {
    # a label per state, the state type in the file, and labels that spell some states' own names
    "ts label": ("src/lib/verdict.ts", "verdictLabel",
                 'export type VerdictState = "none" | "safe" | "unsafe";\n\n'
                 "export function verdictLabel(state: VerdictState): string {\n  switch (state) {\n"
                 '    case "none":\n      return "no verdict";\n    case "safe":\n      return "safe";\n'
                 '    case "unsafe":\n      return "unsafe";\n  }\n}\n'),
    # a handler per state, none of which this function moves
    "js dispatch": ("src/input/controls.js", "onMouseMove",
                    "function onMouseMove( event ) {\n\tswitch ( this.state ) {\n\t\tcase _STATE.ROTATE:\n"
                    "\t\t\tif ( this.enableRotate === false ) return;\n\t\t\tthis._handleRotate( event );\n"
                    "\t\t\tbreak;\n\t\tcase _STATE.PAN:\n\t\t\tthis._handlePan( event );\n\t\t\tbreak;\n\t}\n}\n"),
    "ts colour": ("src/lib/badge.ts", "badgeColour",
                  "export function badgeColour(props: { status: string }): string {\n  let colour = \"grey\";\n"
                  "  switch (props.status) {\n    case \"ok\":\n      colour = \"green\";\n      break;\n"
                  "    default:\n      colour = \"red\";\n  }\n  return colour;\n}\n"),
    "python label": ("core/labels.py", "label",
                     "class Status(Enum):\n    NEW = 1\n    PAID = 2\n\n\n"
                     "def label(status: Status = Status.NEW) -> str:\n    match status:\n        case Status.NEW:\n"
                     "            return \"new\"\n        case Status.PAID:\n            return \"paid\"\n"
                     "    return \"?\"\n"),
    "go label": ("fsm/label.go", "label",
                 "package fsm\n\ntype State int\n\nfunc label(state State) string {\n\tswitch state {\n"
                 "\tcase Stopped:\n\t\treturn \"stopped\"\n\tcase Running:\n\t\treturn \"running\"\n\t}\n"
                 "\treturn \"\"\n}\n"),
    "rust label": ("src/label.rs", "Peer.label",
                   "pub enum PeerState { Idle, Open }\n\nimpl Peer {\n    pub fn label(&self) -> &'static str {\n"
                   "        match self.state {\n            PeerState::Idle => \"idle\",\n"
                   "            PeerState::Open => \"open\",\n        }\n    }\n}\n"),
    "c name": ("src/conn_name.c", "state_name",
               "enum conn_state { IDLE, OPEN };\n\nconst char *state_name(enum conn_state state)\n{\n"
               "    switch (state) {\n    case IDLE: return \"idle\";\n    case OPEN: return \"open\";\n"
               "    default: return \"?\";\n    }\n}\n"),
}


@pytest.mark.parametrize("case", sorted(READS_ONLY))
def test_a_switch_that_only_reads_a_state_is_not_a_target(case: str) -> None:
    path, symbol, src = READS_ONLY[case]
    assert "switch_on_state" in _signals(path, src, symbol)  # seen, and weighed as a read
    assert _score(path, src, symbol) < vt.MIN_SCORE
    assert vt.assess(DictTree({path: src}))["targets"] == []


MOVES = {
    # the handler that puts the state back in its default branch
    "js reset": ("src/input/controls.js", "onTouchMove",
                 "function onTouchMove( event ) {\n\tswitch ( this.state ) {\n\t\tcase _STATE.TOUCH_ROTATE:\n"
                 "\t\t\tthis._handleTouchRotate( event );\n\t\t\tbreak;\n\t\tdefault:\n"
                 "\t\t\tthis.state = _STATE.NONE;\n\t}\n}\n"),
    "ts write of a computed state": ("src/sync/conn.ts", "Conn.handle",
                                     "export class Conn {\n  handle(event) {\n    switch (this.state) {\n"
                                     "      case 1:\n        this.state = this.after(event);\n        break;\n"
                                     "    }\n  }\n}\n"),
    "ts returns the next state": ("src/sync/next.ts", "next",
                                  'export type JobState = "idle" | "running" | "done";\n\n'
                                  "export function next(state: JobState, ok: boolean): JobState {\n"
                                  '  switch (state) {\n    case "idle":\n      return "running";\n'
                                  '    case "running":\n      return ok ? "done" : "idle";\n'
                                  '    default:\n      return state;\n  }\n}\n'),
    "ts arrow returns the next state": ("src/sync/step.ts", "step",
                                        "export const step = (state: JobState, ok: boolean): JobState => {\n"
                                        '  switch (state) {\n    case "idle":\n      return "running";\n'
                                        '    default:\n      return state;\n  }\n};\n'),
    "ts returns a new record": ("src/sync/reduce.ts", "reduce",
                                "export function reduce(job: Job, ok: boolean): Job {\n  switch (job.status) {\n"
                                '    case "queued":\n      return { ...job, status: "running" };\n'
                                '    default:\n      return job;\n  }\n}\n'),
    "js returns an enum member": ("src/sync/next.js", "next",
                                  "function next(state, ok) {\n  switch (state) {\n    case JobState.Idle:\n"
                                  "      return JobState.Running;\n    default:\n      return state;\n  }\n}\n"),
    "python returns the next status": ("core/flow.py", "advance",
                                       "def advance(\n    status: Status,\n    paid: bool,\n) -> Status:\n"
                                       "    match status:\n        case Status.NEW:\n"
                                       "            return Status.PAID if paid else status\n"
                                       "        case _:\n            return status\n"),
    "python keyword write": ("core/order_flow.py", "advance",
                             "def advance(order, paid):\n    match order.status:\n        case \"new\":\n"
                             "            return replace(order, status=\"paid\")\n        case _:\n"
                             "            return order\n"),
    "go returns the next state": ("fsm/next.go", "Machine.next",
                                  "package fsm\n\nfunc (m *Machine) next(ev Event) (State, error) {\n"
                                  "\tswitch m.state {\n\tcase Stopped:\n\t\treturn Running, nil\n\t}\n"
                                  "\treturn m.state, nil\n}\n"),
    "rust returns the next state": ("src/next.rs", "Peer.next",
                                    "impl Peer {\n    fn next(&self, ev: Event) -> PeerState {\n"
                                    "        match self.state {\n            PeerState::Idle => PeerState::Open,\n"
                                    "            other => other,\n        }\n    }\n}\n"),
    "rust struct literal": ("src/step.rs", "Peer.step",
                            "impl Peer {\n    fn step(self, ev: Event) -> Peer {\n        match self.state {\n"
                            "            PeerState::Idle => Peer { state: PeerState::Open, ..self },\n"
                            "            _ => self,\n        }\n    }\n}\n"),
    "c returns the next state": ("src/conn_next.c", "conn_next",
                                 "enum conn_state conn_next(enum conn_state state, int ev)\n{\n"
                                 "    switch (state) {\n    case IDLE: return OPEN;\n    default: return state;\n"
                                 "    }\n}\n"),
}


@pytest.mark.parametrize("case", sorted(MOVES))
def test_a_switch_beside_a_write_or_a_returned_state_is_still_a_target(case: str) -> None:
    path, symbol, src = MOVES[case]
    r = vt.assess(DictTree({path: src}))
    assert [(t["symbol"], t["kind"]) for t in r["targets"]] == [(symbol, vt.STATE_MACHINE)]


@pytest.mark.parametrize("header", [
    "def advance(status: Status, paid: bool) -> Status:  # the next one",
    "def advance(\n    status:\n        Status,\n    paid: bool,\n) -> Status:",  # a colon ends a line in the parameters
    "async def advance(\n    status: Status,\n    limits: Annotated[slice, x[1:\n        2]],\n) -> Status:",
    "def advance[T: (int, str)](status: Status, paid: T) -> Status:",
    "def advance(status: Status, paid: bool) -> tuple[\n    Status,\n    bool,\n]:",
])
def test_a_python_return_type_is_read_from_the_whole_signature(header: str) -> None:
    # the body names no state it returns, so only the declared return type says the state moves
    body = "\n    match status:\n        case 1:\n            return after(status)\n    return status\n"
    assert _score("core/flow.py", header + body, "advance") >= vt.MIN_SCORE
    # the same signature returning something else only reads the state
    before, _, _ = header.rpartition("->")
    assert _score("core/flow.py", before + "-> str:" + body, "advance") < vt.MIN_SCORE


BRACED_TYPE_PARAMS = {
    "go": ("fsm/next.go", "package fsm\n\nfunc next[T interface{ Close() error }](ev T) (State, error) {\n"
                          "\tswitch state {\n\tcase Stopped:\n\t\treturn after(ev)\n\t}\n\treturn state, nil\n}\n"),
    "typescript": ("src/next.ts", "export function next<T extends { at: number }>(ev: T): JobState {\n"
                                  "  switch (job.state) {\n    case \"new\":\n      return after(ev);\n  }\n"
                                  "  return job.state;\n}\n"),
}


@pytest.mark.parametrize("lang", sorted(BRACED_TYPE_PARAMS))
def test_a_brace_in_the_type_parameters_leaves_the_return_type_readable(lang: str) -> None:
    path, src = BRACED_TYPE_PARAMS[lang]
    assert _score(path, src, "next") >= vt.MIN_SCORE
    # the same signature returning something else only reads the state
    reads = src.replace("(State, error)", "(string, error)").replace("): JobState", "): string")
    assert _score(path, reads, "next") < vt.MIN_SCORE


def test_a_cpp_method_under_nested_scopes_is_read_and_its_scopes_are_no_return_type() -> None:
    body = " {\n  switch (state) {\n    case Idle:\n      %s\n    default: break;\n  }\n%s}\n"
    moves = "void app::net::Conn::fire(int ev)" + body % ("state = Open;\n      break;", "")
    assert _score("core/conn.cpp", moves, "app::net::Conn.fire") >= vt.MIN_SCORE
    # JobState is a scope here, not what the method returns: it only reads the state
    reads = "const char* app::JobState::Label::text(State state)" + body % ('return "idle";', '  return "?";\n')
    assert "switch_on_state" in _signals("core/label.cpp", reads, "app::JobState::Label.text")
    assert _score("core/label.cpp", reads, "app::JobState::Label.text") < vt.MIN_SCORE


@pytest.mark.parametrize("tail", ["const -> ConnState", "const noexcept(noexcept(peer->up())) -> ConnState",
                                  "->\n    std::optional<ConnState>"])
def test_a_cpp_trailing_return_type_is_the_return_type(tail: str) -> None:
    src = (f"auto Conn::next(int ev) {tail} {{\n  switch (state) {{\n    case Idle: return opened(ev);\n"
           "    default: return state;\n  }\n}\n")
    assert _score("core/next.cpp", src, "Conn.next") >= vt.MIN_SCORE
    reads = src.replace("ConnState", "const char*")
    assert _score("core/next.cpp", reads, "Conn.next") < vt.MIN_SCORE


def test_a_switch_that_reads_a_transition_table_is_still_a_target() -> None:
    src = ("TRANSITIONS = {\"new\": [\"paid\"], \"paid\": []}\n\n\ndef allowed(order, to):\n    match order.status:\n"
           "        case \"void\":\n            return False\n    return to in TRANSITIONS[order.status]\n")
    assert _score("core/allowed.py", src, "allowed") >= vt.MIN_SCORE


def test_an_event_switch_beside_a_state_that_is_only_read_is_not_a_target() -> None:
    src = ("function describe(event) {\n  switch (this.state) {\n    case 1:\n      switch (event.type) {\n"
           "        case \"a\": return \"one\";\n      }\n  }\n  return \"\";\n}\n")
    assert _score("src/describe.js", src, "describe") < vt.MIN_SCORE


@pytest.mark.parametrize("top", [0, -1])
def test_a_top_of_zero_or_less_picks_no_target(top: int) -> None:
    """pack-ai-code-auditor-83c4df9c68: `verification-targets --top 0` still listed one target, because the limit was
    checked only after a candidate was added. The tree has candidates that score, or the empty list would show nothing."""
    r = vt.assess(DictTree(_files("python")), top=top)
    assert r["candidates"] > 0
    assert r["targets"] == []
