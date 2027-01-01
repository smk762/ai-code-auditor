"""Agent docs naming code that is gone (auditor/doc_refs.py): each kind of reference has a fixture that
resolves and the same one with its target taken away, what can't be judged is skipped, and the check's
cadence and its place outside the level are what the limits and the docstring say."""
from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import doc_refs as dr
from auditor import limits
from auditor import repo_readiness as rr
from auditor.repo_readiness import FAIL, PASS, UNKNOWN, Ctx, DictTree, Mirrors, MirrorTree

ROOT = Path(__file__).resolve().parents[1]
REPO = {
    "pyproject.toml": '[project]\nname = "demo"\n[project.scripts]\ndemo = "cli:main"\n',
    "cli.py": 'sub.add_parser("scan")\nsub.add_parser("harness-change")\n',
    ".gitignore": "reports/\n*.egg-info\nsrc/demo/_version.py\n",
    "auditor/work.py": "LIMIT = 3\n\ndef handoff():\n    pass\n\nclass Loop:\n    pass\n",
    "auditor/evidence.py": 'GATES = ["evidence.direct_resolve"]\n',
    "auditor/wiki/__init__.py": "",
    "auditor/wiki/refresh.py": "def stale_pages():\n    pass\n",
    "auditor/api.py": '@app.get("/audit/packs/{pack_id}/guard")\n@app.get("/audit/agent-flow")\ndef f(): ...\n',
    "tests/test_work.py": "def test_the_handoff_names_the_route():\n    pass\n",
    "web/src/lib/csp.ts": "export const csp = 1\n",
    "docs/guide.md": "# guide\n",
    "template/tests/test_flow.py.jinja": "def test_a(): ...\n",
}


def _assess(doc: str, files: dict[str, str | None] | None = None, *, others: dict[str, DictTree] | None = None,
            history: tuple[str, ...] = (), name: str = "AGENTS.md") -> dict:
    tree = DictTree({**REPO, **(files or {}), name: doc})
    tree.history = set(history)
    return dr.assess(tree, "demo", Mirrors(trees=dict(others or {})))


def _dead(doc: str, **kw) -> list[str]:
    return [r["text"] for r in _assess(doc, **kw)["dead"]]


# What the doc says, and the file whose loss (or edit) makes it a dead reference.
SEEDED = [
    ("Hand-offs live in `auditor/work.py`.", {"auditor/work.py": None}, "auditor/work.py"),
    ("Pages are under `auditor/wiki/`.", {"auditor/wiki/__init__.py": None, "auditor/wiki/refresh.py": None},
     "auditor/wiki/"),
    ("See `auditor/work.py:12` for the limit.", {"auditor/work.py": None}, "auditor/work.py"),
    ("Run `python -m pytest tests/test_work.py -q`.", {"tests/test_work.py": None}, "tests/test_work.py"),
    ("```bash\npytest tests/test_work.py -q\n```", {"tests/test_work.py": None}, "tests/test_work.py"),
    ("`tests/test_work.py::test_the_handoff_names_the_route` covers it.",
     {"tests/test_work.py": "def test_renamed():\n    pass\n"}, "tests/test_work.py::test_the_handoff_names_the_route"),
    ("The CSP is built in `lib/csp.ts`.", {"web/src/lib/csp.ts": None, "web/src/lib/other.ts": ""}, "lib/csp.ts"),
    ("Read [the guide](docs/guide.md#setup) first.", {"docs/guide.md": None}, "docs/guide.md"),
    ("Read [the rules](RULES.md).", {"RULES.md": None}, "RULES.md"),
    ("The text is `work.handoff`.", {"auditor/work.py": "LIMIT = 3\n"}, "work.handoff"),
    ("The cap is `auditor.work.LIMIT`.", {"auditor/work.py": "def handoff(): ...\n"}, "auditor.work.LIMIT"),
    ("`work.Loop.run()` starts it.", {"auditor/work.py": "LIMIT = 3\n"}, "work.Loop.run"),
    ("Price it with `demo scan --dry-run`.", {"cli.py": 'sub.add_parser("other")\n'}, "demo scan"),
    ("Stubs fetch `GET /audit/agent-flow`.", {"auditor/api.py": '@app.get("/audit/packs")\ndef f(): ...\n'},
     "GET /audit/agent-flow"),
]


@pytest.mark.parametrize(("doc", "loss", "dead"), SEEDED, ids=[s[2] for s in SEEDED])
def test_a_reference_resolves_until_what_it_names_is_gone(doc: str, loss: dict, dead: str) -> None:
    files = {"RULES.md": "# rules\n"}
    assert _dead(doc, files=files) == []
    kept = {k: v for k, v in {**REPO, **files, **loss}.items() if v is not None}
    tree = DictTree({**kept, "AGENTS.md": doc})
    tree.history = {k for k, v in loss.items() if v is None}
    got = dr.assess(tree, "demo", Mirrors())
    assert [r["text"] for r in got["dead"]] == [dead]
    assert got["dead"][0]["doc"] == "AGENTS.md" and got["dead"][0]["line"] >= 1


@pytest.mark.parametrize("aside", ["(see auditor/work.py.)", "(see auditor/work.py).", "(in auditor/wiki/;)",
                                   "(from work.handoff().)"])
def test_the_punctuation_that_closes_an_aside_is_not_part_of_the_reference(aside: str) -> None:
    """A full stop before the bracket was kept: ``auditor/work.py.`` names no file, so a live path was called dead."""
    got = _assess(f"```sh\n# {aside}\n```\n")
    assert got["judged"] == 1 and got["dead"] == [], got


NOT_JUDGED = [
    "Branch from `origin/dev`, never `main`.",
    "The repo is `smk762/argus-realms`; it answers `application/json`.",
    "Secrets are in `~/.config/demo/token` and `/etc/argus/suite.env`.",
    "Lint `auditor/*.py` and `tests/**/test_*.py`.",
    "Run one test: `pytest tests/test_x.py::test_name -q`.",
    "The model is at `bake/.../serve.py`.",
    "The entry point is `cli.py`; output goes to `out/`.",
    "The report is `reports/prose_rules.json` and the version is `src/demo/_version.py`.",
    "Join with `os.path.join` and read `route.would_merge`.",
    "Then `gh pr create --base dev` and `docker compose up -d`.",
    "The suite's API serves `GET /api/voice/list`.",
    "Fetch `GET /x`.",
    "Use `<repo>/docs/$NAME.md` or `{pkg}/tests/`.",
    "It is stored as `caption.refine`, and `metrics.sqlite` holds the rest.",
    "<!-- see `auditor/gone.py` -->",
    "<!-- ai-audit:agent-packs:start -->\nRead `auditor/gone.py`.\n<!-- ai-audit:agent-packs:end -->",
    "See [the site](https://example.org/docs/a.md), [mail](mailto:a@example.org) and [below](#rules).",
]


@pytest.mark.parametrize("doc", NOT_JUDGED)
def test_what_is_not_anchored_in_the_repo_is_skipped_never_failed(doc: str) -> None:
    got = _assess(doc)
    assert got["dead"] == [] and got["judged"] == 0, got


def test_a_quoted_link_target_followed_by_punctuation_is_cleaned() -> None:
    got = _assess('Read [the file]("auditor/work.py".)')
    assert got["judged"] == 1 and got["dead"] == [], got


def test_a_gate_or_key_that_shares_a_modules_name_resolves_where_the_source_writes_it_out() -> None:
    assert _dead("Counted by the `evidence.direct_resolve` gate.") == []
    assert _dead("Counted by the `evidence.gone_gate` gate.") == ["evidence.gone_gate"]


def test_a_dotted_module_a_submodule_and_a_template_copy_resolve() -> None:
    assert _dead("`auditor.wiki.refresh`, `wiki.refresh` and `wiki.refresh.stale_pages` are the refresh.") == []
    assert _dead("The generated package's `tests/test_flow.py::test_a` checks it.") == []
    # A template's copy at the path itself: the file isn't there to read for the name, so the name isn't asked.
    at_root = _assess("`tests/test_gen.py::test_a` checks it.", files={"tests/test_gen.py.jinja": "def test_a(): ...\n"})
    assert at_root["dead"] == [] and at_root["unread"] == [] and at_root["judged"] == 1
    assert _dead("`wiki.gone_page` is the refresh.") == ["wiki.gone_page"]
    # ``file.symbol`` on a path: the file is looked for, the symbol (any language) is not.
    for doc in ("The helper is `lib/csp.cspHeader`.", "The helper is `lib/gone.cspHeader`."):
        assert _dead(doc) == []


def test_a_route_is_read_up_to_its_first_parameter_and_in_the_repos_whose_api_it_is() -> None:
    assert _dead("`POST /audit/packs/pack-class-<class>/guard` and `GET /audit/packs/{id}/guard`.") == []
    auditor = DictTree({"api.py": '@app.get("/audit/house-rules")\n'})
    doc = "The rules are at `GET /audit/house-rules`."
    assert _dead(doc, others={"ai-code-auditor": auditor}) == []
    assert _dead(doc) == ["GET /audit/house-rules"]


def test_a_percent_encoded_link_target_is_unquoted_before_the_tree_is_asked() -> None:
    # Markdown writes a space or a non-ASCII character in a target percent-encoded: the file it names is the
    # decoded one, here only, and a link that names a file nothing holds is still dead.
    files = {"docs/my notes.md": "# notes\n", "docs/café.md": "# café\n"}
    doc = "Read [the notes](docs/my%20notes.md) and [the café](docs/caf%C3%A9.md)."
    assert _dead(doc, files=files) == []
    assert _dead("Read [the gone](docs/my%20gone.md).", files=files) == ["docs/my gone.md"]


def test_colon_or_bracket_inside_segment_not_treated_as_param() -> None:
    doc = "The run is at `GET /audit/runs/12345`."
    # Valid route parameter syntax: doc reference resolves
    assert _dead(doc, files={"auditor/api.py": '@app.get("/audit/runs/{run_id}")\n'}) == []
    assert _dead(doc, files={"auditor/api.py": '@app.get("/audit/runs/:run_id")\n'}) == []
    assert _dead(doc, files={"auditor/api.py": '@app.get("/audit/runs/<run_id>")\n'}) == []
    # Arbitrary colon or angle bracket inside segment: literal segment, not treated as route parameter
    assert _dead(doc, files={"auditor/api.py": '@app.get("/audit/runs/report:v2")\n'}) == ["GET /audit/runs/12345"]
    assert _dead(doc, files={"auditor/api.py": '@app.get("/audit/runs/a>b")\n'}) == ["GET /audit/runs/12345"]
    assert _dead(doc, files={"auditor/api.py": '@app.get("/audit/runs/foo{bar}")\n'}) == ["GET /audit/runs/12345"]


def test_a_path_missing_here_is_looked_for_in_the_repo_the_line_names() -> None:
    halo = DictTree({"scripts/check-cloud-init.sh": "", "docs/adr/README.md": ""})
    others = {"argus-halo": halo}
    assert _dead("argus-halo's `scripts/check-cloud-init.sh` refuses it.", files={"scripts/a.sh": ""}, others=others) == []
    assert _dead("Halo's `scripts/check-cloud-init.sh` refuses it.", files={"scripts/a.sh": ""}, others=others) == []
    # Deleted here, and no line says it is halo's: another repo having the same path doesn't save it.
    assert _dead("Decisions are in `docs/adr/README.md`.", others=others, history=("docs/adr/README.md",)) == [
        "docs/adr/README.md"]
    # Never here: it is a neighbour's file the line didn't name, or nobody's.
    assert _dead("Decisions are in `docs/adr/README.md`.", others=others) == []
    assert _dead("Decisions are in `docs/adr/gone.md`.", others=others) == ["docs/adr/gone.md"]


def test_a_path_into_another_repo_is_read_in_its_mirror_and_is_unknown_when_that_cant_be_read() -> None:
    core = DictTree({"SUITE.md": "# suite\n"})
    mirrors = Mirrors({"argus-gone": Path("/nonexistent")}, trees={"argus-core": core})
    tree = DictTree({**REPO, "CLAUDE.md": "Read `../argus-core/SUITE.md`, `../argus-core/GONE.md`, "
                                           "`../argus-gone/SUITE.md` and `../elsewhere/notes.md`.\n"})
    got = dr.assess(tree, "demo", mirrors)
    assert [r["text"] for r in got["dead"]] == ["../argus-core/GONE.md"]
    assert len(got["unread"]) == 1 and "argus-gone" in got["unread"][0]
    assert rr.check_doc_refs(tree, Ctx("demo", mirrors, None)).status == FAIL
    tree = DictTree({**REPO, "CLAUDE.md": "Read `../argus-gone/SUITE.md`.\n"})
    assert rr.check_doc_refs(tree, Ctx("demo", mirrors, None)).status == UNKNOWN
    # A neighbour that can't be read may be the one that has it: the line names it, no line does, or a route.
    for doc in ("argus-gone's `auditor/check-cloud-init.sh` refuses it.", "Run `auditor/check-cloud-init.sh`.",
                "The rules are at `GET /audit/house-rules`."):
        tree = DictTree({**REPO, "CLAUDE.md": doc + "\n"})
        got = dr.assess(tree, "demo", mirrors)
        assert got["dead"] == [] and len(got["unread"]) == 1 and "argus-gone" in got["unread"][0], doc
        assert rr.check_doc_refs(tree, Ctx("demo", mirrors, None)).status == UNKNOWN
    # What a readable one has still resolves, and what was deleted here is dead, whatever can't be read.
    tree = DictTree({**REPO, "CLAUDE.md": "Read `auditor/SUITE.md` and `auditor/old.py`.\n"})
    tree.history = {"auditor/old.py"}
    both = Mirrors({"argus-gone": Path("/nonexistent")}, trees={"argus-core": DictTree({"auditor/SUITE.md": ""})})
    got = dr.assess(tree, "demo", both)
    assert [r["text"] for r in got["dead"]] == ["auditor/old.py"] and got["unread"] == [] and got["judged"] == 2


def test_anchored_and_directory_only_gitignore_patterns_keep_git_semantics() -> None:
    files = {".gitignore": "/build\nfoo/\n", "docs/guide.md": "# guide\n"}

    # A root-anchored rule ignores only the root build directory, not same-named paths below it.
    root = _assess("Read `build/output.js`.", files=files)
    assert root["dead"] == [] and root["judged"] == 0, root
    nested = _assess("Read `docs/build/output.js`.", files=files)
    assert [r["text"] for r in nested["dead"]] == ["docs/build/output.js"]

    # A trailing slash applies to directories and their contents, not a file with that basename.
    file = _assess("Read [foo](docs/foo).", files=files, history=("docs/foo",))
    assert [r["text"] for r in file["dead"]] == ["docs/foo"]


def test_a_gitignored_path_is_skipped_from_a_nested_doc_and_by_a_nested_gitignore() -> None:
    nested = {"web/.gitignore": "dist/\n/.cache\n"}
    for doc, name in (("Copy it to `../reports/out.json`.", "web/CLAUDE.md"),
                      ("The build lands in `web/dist/index.js` and `web/.cache/build.json`.", "AGENTS.md"),
                      ("The build lands in `dist/index.js`.", "web/CLAUDE.md")):
        got = _assess(doc, files=nested, name=name)
        assert got["dead"] == [] and got["judged"] == 0, (doc, got)
    # A nested .gitignore speaks only for its own directory, and a path it doesn't name is still judged.
    assert _dead("The build lands in `docs/dist/index.js`.", files=nested) == ["docs/dist/index.js"]
    assert _dead("See `../auditor/gone.py`.", files=nested, name="web/CLAUDE.md") == ["../auditor/gone.py"]


def test_a_negated_gitignore_pattern_reincludes_what_an_earlier_one_excluded() -> None:
    """Last matching pattern wins, as git does: ``!keep.log`` after ``*.log`` puts the file back, so a doc
    that names it is judged. A later positive pattern wins again, a nested ``!`` re-includes only under its
    own directory, and a file inside an ignored directory stays ignored."""
    files = {".gitignore": "*.log\n!keep.log\n"}
    assert _dead("Read `docs/keep.log`.", files=files) == ["docs/keep.log"]
    skipped = _assess("Read `docs/noise.log`.", files=files)
    assert skipped["dead"] == [] and skipped["judged"] == 0, skipped
    # The positive pattern is last: the negation does not survive it.
    later = {".gitignore": "!keep.log\n*.log\n"}
    still = _assess("Read `docs/keep.log`.", files=later)
    assert still["dead"] == [] and still["judged"] == 0, still
    # A nested .gitignore can re-include what the root excluded, and only under its own directory.
    nested = {".gitignore": "*.log\n", "web/.gitignore": "!keep.log\n"}
    assert _dead("See `web/keep.log`.", files=nested) == ["web/keep.log"]
    held = _assess("See `docs/keep.log`.", files=nested)
    assert held["dead"] == [] and held["judged"] == 0, held
    # Nothing re-includes a file whose directory is ignored, not even a later ``!`` in that directory.
    parent = {".gitignore": "logs/\n", "logs/.gitignore": "!keep.log\n", "logs/readme.md": "x\n"}
    inside = _assess("Read `logs/keep.log`.", files=parent)
    assert inside["dead"] == [] and inside["judged"] == 0, inside


def test_every_agent_doc_is_read_and_fixture_or_vendored_ones_are_not() -> None:
    docs = {"AGENTS.md": "`auditor/a_gone.py`", "web/CLAUDE.md": "`auditor/b_gone.py` and `src/lib/csp.ts`",
            ".cursor/rules/flow.mdc": "`auditor/c_gone.py`", ".claude/commands/fix.md": "`auditor/d_gone.py`",
            ".github/copilot-instructions.md": "`auditor/e_gone.py`", "GEMINI.md": "`auditor/f_gone.py`",
            "tests/fixtures/x/AGENTS.md": "`auditor/g_gone.py`", "node_modules/p/CLAUDE.md": "`auditor/h_gone.py`",
            "docs/notes.md": "`auditor/i_gone.py`"}
    got = dr.assess(DictTree({**REPO, **docs}), "demo", Mirrors())
    assert sorted(r["text"][8] for r in got["dead"]) == list("abcdef")
    assert {r["doc"] for r in got["dead"]} == set(got["docs"])


def test_a_scripts_table_that_is_not_a_mapping_does_not_abort_the_audit() -> None:
    """project.scripts that isn't a table (an int, a list of tables) must not raise out of scripts()."""
    doc = "See `auditor/work.py` and `auditor/gone.py`.\n"
    for body in ("scripts = 1\n", 'scripts = [{name = "demo"}]\n'):
        tree = DictTree({**REPO, "pyproject.toml": f'[project]\nname = "demo"\n{body}', "AGENTS.md": doc})
        assert dr.Index(tree).scripts() == frozenset()
        got = dr.assess(tree, "demo", Mirrors())
        assert [r["text"] for r in got["dead"]] == ["auditor/gone.py"], body
        assert rr.check_doc_refs(tree, Ctx("demo", Mirrors(), None)).status == FAIL


def test_the_check_fails_on_a_dead_reference_passes_without_one_and_is_unknown_when_a_doc_cant_be_read() -> None:
    ctx = Ctx("demo", Mirrors(), None)
    r = rr.check_doc_refs(DictTree({**REPO, "AGENTS.md": "x\n\nSee `auditor/gone.py` and `auditor/work.py`.\n"}), ctx)
    assert r.status == FAIL and "1 of 2" in r.detail and "AGENTS.md:3 `auditor/gone.py`" in r.detail
    assert rr.check_doc_refs(DictTree({**REPO, "AGENTS.md": "See `auditor/work.py`.\n"}), ctx).status == PASS
    assert rr.check_doc_refs(DictTree({**REPO, "AGENTS.md": None}), ctx).status == UNKNOWN
    assert rr.check_doc_refs(DictTree(REPO), ctx).status == FAIL


def _git(cwd: Path, *a: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *a], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


def test_a_mirrors_history_says_a_missing_path_was_deleted(tmp_path: Path) -> None:
    origin, mirror = tmp_path / "origin", tmp_path / "mirror"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "dev")
    (origin / "scripts").mkdir()
    (origin / "scripts/old.py").write_text("x = 1\n")
    (origin / "scripts/kept.py").write_text("x = 1\n")
    (origin / "AGENTS.md").write_text("Run `scripts/old.py`, then `scripts/kept.py` and `scripts/never.py`.\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "one")
    _git(origin, "rm", "-q", "scripts/old.py")
    _git(origin, "commit", "-q", "-m", "two")
    _git(tmp_path, "clone", "-q", str(origin), str(mirror))
    head = _git(mirror, "rev-parse", "HEAD")
    other = DictTree({"scripts/old.py": "", "scripts/never.py": ""})
    mirrors = Mirrors({"demo": mirror}, trees={"argus-other": other})
    got = dr.assess(mirrors.tree("demo"), "demo", mirrors)
    assert [r["text"] for r in got["dead"]] == ["scripts/old.py"] and got["judged"] == 3
    assert _git(mirror, "rev-parse", "HEAD") == head and _git(mirror, "status", "--porcelain") == ""


class _Checkout(rr.Tree):
    """This checkout's tracked files, read from disk."""

    def __init__(self, root: Path):
        self.root, self.sha = root, "checkout"
        out = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True).stdout
        # -z prints raw path bytes: surrogateescape keeps a non-UTF-8 name usable as a filesystem path.
        self.files = frozenset(p for p in out.decode("utf-8", errors="surrogateescape").split("\0")
                               if p and (root / p).is_file())

    def text(self, path: str) -> str:
        return (self.root / path).read_text(encoding="utf-8", errors="replace")


def test_a_tracked_file_with_a_non_utf8_name_does_not_abort_the_checkout_read(tmp_path: Path) -> None:
    """``git ls-files -z`` prints raw bytes: one oddly named tracked file must not raise out of the reader."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    odd = "caf\udce9.py"
    (repo / odd).write_text("x = 1\n")
    (repo / "AGENTS.md").write_text("See `scripts/gone.py`.\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "one")
    tree = _Checkout(repo)
    assert odd in tree.files  # the raw name survived the decode and is still a path on disk
    tree.history = {"scripts/gone.py"}  # this checkout's history: the reference was deleted
    got = dr.assess(tree, "demo", Mirrors())
    assert [r["text"] for r in got["dead"]] == ["scripts/gone.py"]


def test_this_repos_agent_docs_name_only_what_is_here() -> None:
    got = dr.assess(_Checkout(ROOT), "ai-code-auditor", Mirrors())
    assert {"AGENTS.md", "CLAUDE.md"} <= set(got["docs"]) and got["judged"] > 40
    assert not got["dead"], "agent docs name what isn't in the repo (fix the doc, or the reader in auditor/doc_refs.py): " \
                            + ", ".join(f"{r['doc']}:{r['line']} `{r['text']}`" for r in got["dead"])


# ── cadence, and its place outside the level ──────────────────────────────────

def _check(status: str, days_old: float, now: datetime) -> dict:
    return {"id": "doc_refs", "level": 3, "label": "x", "status": status, "detail": "", "scored": False,
            "checked_at": (now - timedelta(days=days_old)).isoformat()}


def test_a_pass_stands_for_the_interval_and_a_fail_or_unknown_is_read_again_every_run(monkeypatch) -> None:
    now = datetime(2026, 12, 13, tzinfo=UTC)
    assert limits.number("readiness.doc_refs_interval_days") == 7.0
    assert list(rr.carried_checks({"checks": [_check(PASS, 6.9, now)]}, now)) == ["doc_refs"]
    for old in (_check(PASS, 7.1, now), _check(FAIL, 1, now), _check(UNKNOWN, 1, now), _check(PASS, -1, now),
                {**_check(PASS, 1, now), "checked_at": "soon"}, {**_check(PASS, 1, now), "checked_at": None}):
        assert rr.carried_checks({"checks": [old]}, now) == {}
    assert rr.carried_checks(None, now) == {} and rr.carried_checks({"checks": []}, now) == {}
    monkeypatch.setattr(limits, "number", lambda key: 0.0)
    assert rr.carried_checks({"checks": [_check(PASS, 0.01, now)]}, now) == {}


def test_only_a_check_with_a_cadence_is_ever_carried() -> None:
    now = datetime(2026, 12, 13, tzinfo=UTC)
    old = [{**_check(PASS, 1, now), "id": c.id} for c in rr.CHECKS]
    assert list(rr.carried_checks({"checks": old}, now)) == [c.id for c in rr.CHECKS if c.every_days] == ["doc_refs"]


def test_a_carried_result_is_reported_as_it_was_and_a_fresh_one_is_stamped() -> None:
    tree = DictTree({**REPO, "AGENTS.md": "See `auditor/gone.py`.\n"})
    check = next(c for c in rr.CHECKS if c.id == "doc_refs")
    kept = {"id": check.id, "level": check.level, "label": check.label, "status": PASS,
            "detail": "9 reference(s) resolve", "scored": False, "checked_at": "2026-12-10T00:00:00+00:00"}
    carried = rr.run_checks(tree, Ctx("demo", Mirrors(), None, carried={"doc_refs": kept}))
    assert next(c for c in carried if c["id"] == "doc_refs") == kept
    # Whether a level counts it is the check's own word, not the old report's.
    stale = rr.run_checks(tree, Ctx("demo", Mirrors(), None, carried={"doc_refs": {**kept, "scored": True}}))
    assert next(c for c in stale if c["id"] == "doc_refs") == kept
    before = datetime.now(UTC)
    fresh = next(c for c in rr.run_checks(tree, Ctx("demo", Mirrors(), None)) if c["id"] == "doc_refs")
    assert fresh["status"] == FAIL and fresh["scored"] is False
    checked_at = datetime.fromisoformat(fresh["checked_at"])
    assert checked_at >= before
    assert fresh["checked_at"] != kept["checked_at"]


def test_a_carried_result_takes_todays_level_and_label_not_the_old_reports() -> None:
    """A carried pass keeps status, detail and checked_at; id, level and label are today's check."""
    tree = DictTree({**REPO, "AGENTS.md": "See `auditor/gone.py`.\n"})
    check = next(c for c in rr.CHECKS if c.id == "doc_refs")
    stale = {"id": "doc_refs", "level": 1 if check.level != 1 else 2, "label": "old label", "status": PASS,
             "detail": "9 reference(s) resolve", "scored": True, "checked_at": "2026-12-10T00:00:00+00:00"}
    carried = next(c for c in rr.run_checks(tree, Ctx("demo", Mirrors(), None, carried={"doc_refs": stale}))
                   if c["id"] == "doc_refs")
    assert carried["level"] == check.level and carried["label"] == check.label
    assert carried["status"] == PASS and carried["detail"] == stale["detail"]
    assert carried["checked_at"] == stale["checked_at"] and carried.get("scored") is False


def test_the_nightly_run_carries_a_recent_pass_and_a_run_for_named_repos_reads_again(tmp_path: Path, monkeypatch) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(rr, "_mirrors_config", lambda p: ({"demo": tmp_path}, {}))
    monkeypatch.setattr(rr.Mirrors, "tree", lambda self, name: DictTree({**REPO, "AGENTS.md": "`auditor/work.py`\n"}))
    monkeypatch.setattr(rr, "assess", lambda repo, tree, ctx: calls.append(ctx.carried) or {
        "level": 0, "name": "None", "checks": [{**_check(PASS, 1, datetime.now(UTC))}], "failing": [], "next_level": []})

    def no_ci(repo: str, sha: str) -> None:
        return None

    rr.run(tmp_path, ci_status=no_ci)
    rr.run(tmp_path, ci_status=no_ci)
    rr.run(tmp_path, repos=["demo"], ci_status=no_ci)
    assert [sorted(c) for c in calls] == [[], ["doc_refs"], []]


def test_the_check_moves_no_repos_level_until_it_is_scored() -> None:
    assert next(c for c in rr.CHECKS if c.id == "doc_refs").scored is False
    base = [{"id": f"c{i}", "level": 3, "status": PASS if i else FAIL, "detail": ""} for i in range(4)]
    lower = [{"id": f"l{n}", "level": n, "status": PASS, "detail": ""} for n in (1, 2)]
    for status in (PASS, FAIL, UNKNOWN):
        mine = {"id": "doc_refs", "level": 3, "status": status, "detail": "", "scored": False}
        assert rr.level_of(lower + base + [mine])["level"] == rr.level_of(lower + base)["level"] == 2
    scored = {"id": "doc_refs", "level": 3, "status": PASS, "detail": ""}
    assert rr.level_of(lower + base + [scored])["level"] == 3  # what counting it today would do: 4 of 5 is 80%


def test_a_failing_unscored_check_is_listed_as_failing_but_not_as_what_the_next_level_needs() -> None:
    files = {**REPO, "README.md": "# demo\n", "AGENTS.md": "See `auditor/gone.py`.\n"}
    got = rr.assess("demo", DictTree(files), Ctx("demo", Mirrors(), None))
    assert "doc_refs" in [c["id"] for c in got["failing"]]
    assert "doc_refs" not in [c["id"] for c in got["next_level"]]


def test_what_only_looks_like_a_reference_is_not_a_dead_one() -> None:
    # A branch name or two choices under a top-level directory, and what a command makes.
    for doc in ("Name branches like `docs/fix-typo` or `auditor/cleanup`.", "Pick `docs/tests`.",
                "```bash\ncp docs/guide.md docs/local-notes.md\nmkdir docs/drafts/\n```"):
        assert _dead(doc) == [], doc
    assert _dead("```bash\ncp docs/gone.md docs/local-notes.md\n```") == ["docs/gone.md"]
    assert _dead("Read `docs/gone.md` and `docs/gone/`.") == ["docs/gone.md", "docs/gone/"]
    # A word after the script's name is a subcommand only where a command starts.
    assert _dead("```bash\n# demo is installed by pip\necho demo works\n```") == []
    assert _dead("```bash\n$ demo gone\nFOO=1 demo lost && demo scan\n```") == ["demo gone", "demo lost"]


def test_a_subcommand_named_by_its_function_resolves() -> None:
    click = {"cli.py": "@main.command()\ndef scan():\n    pass\n\n@main.command()\ndef harness_change():\n    pass\n"}
    assert _dead("Run `demo scan --dry-run`, then `demo harness-change add`.", files=click) == []
    assert _dead("Run `demo gone`.", files=click) == ["demo gone"]


def test_a_ref_whose_path_part_is_empty_is_not_judged_instead_of_raising(monkeypatch) -> None:
    # assess forwards a path ref's text straight to the resolver. ``::sym``, ``/`` and ``./`` leave no
    # segment; indexing parts used to raise IndexError and abort the check instead of skipping them.
    def extract(doc: str, text: str, scripts: frozenset[str] = frozenset()) -> list[dr.Ref]:
        return [dr.Ref(doc, 1, dr.PATH, "auditor/work.py"),
                dr.Ref(doc, 2, dr.PATH, "::sym"),
                dr.Ref(doc, 3, dr.PATH, "/"),
                dr.Ref(doc, 4, dr.PATH, "./")]

    monkeypatch.setattr(dr, "extract", extract)
    tree = DictTree({"AGENTS.md": "x\n", "auditor/work.py": "def handoff():\n    pass\n"})
    got = dr.assess(tree, "demo", Mirrors())
    assert got["unread"] == [] and got["dead"] == [] and got["judged"] == 1


def test_a_route_without_a_method_prefix_resolves_instead_of_raising(monkeypatch) -> None:
    # assess forwards a route ref's text straight to the resolver. A bare path has no method token; indexing
    # the split used to raise IndexError instead of judging the path.
    def extract(doc: str, text: str, scripts: frozenset[str] = frozenset()) -> list[dr.Ref]:
        return [dr.Ref(doc, 1, dr.ROUTE, "/audit/agent-flow"),
                dr.Ref(doc, 2, dr.ROUTE, "/audit/packs/{pack_id}/guard?x=1"),
                dr.Ref(doc, 3, dr.ROUTE, "/audit/cycles")]

    monkeypatch.setattr(dr, "extract", extract)
    got = dr.assess(DictTree({**REPO, "AGENTS.md": "routes\n"}), "demo", Mirrors())
    assert got["unread"] == [] and got["judged"] == 3
    assert [r["text"] for r in got["dead"]] == ["/audit/cycles"]


def test_a_route_under_a_router_prefix_or_with_an_example_value_resolves() -> None:
    mounted = {"auditor/api.py": 'router = APIRouter(prefix="/audit")\n@router.get("/agent-flow")\ndef f(): ...\n'
                                 'URL = "/audit/x"\n'}
    assert _dead("Fetch `GET /audit/agent-flow`.", files=mounted) == []
    assert _dead("Fetch `GET /audit/gone-flow`.", files=mounted) == ["GET /audit/gone-flow"]
    # The fixture route is ``/audit/packs/{pack_id}/guard``: the example has to match the whole template.
    assert _dead("```bash\ncurl -X GET /audit/packs/pack-123/guard\n```") == []
    assert _dead("```bash\ncurl -X GET /audit/gone/pack-123\n```") == ["GET /audit/gone/pack-123"]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


def test_a_mirror_grep_drops_the_skipped_files_the_fallback_drops(tmp_path: Path) -> None:
    """Vendored and generated lines must not resolve a doc reference on a mirror.

    ``check_doc_refs`` reads origin/dev through ``MirrorTree``. ``_source_lines`` used to ``git grep -h``,
    which hid paths, so a command that exists only under ``vendor/`` or ``third_party/`` counted as present.
    The fallback path already drops those via ``skipped``; the mirror must agree.
    """
    repo = tmp_path / "demo"
    files = {
        "pyproject.toml": '[project]\nname = "demo"\n[project.scripts]\ndemo = "cli:main"\n',
        "cli.py": 'sub.add_parser("keep")\n',
        "AGENTS.md": "Run `demo scan`, `demo vend`, and `demo keep`.\n",
        "vendor/hidden.py": 'sub.add_parser("scan")\n',
        "pkg/third_party/lib.py": 'sub.add_parser("vend")\n',
        "src/fixtures/gen.py": 'sub.add_parser("scan")\n',
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", "-b", "dev", str(repo))
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "x")
    _git(repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
    mirror = MirrorTree(repo)
    # Same bytes the mirror reads, so the only difference is which ``_source_lines`` backend runs.
    backed = DictTree({p: mirror.text(p) for p in mirror.files}, sha=mirror.sha)
    ctx = Ctx("demo", Mirrors(), None)
    mirror_result = rr.check_doc_refs(mirror, ctx)
    fallback_result = rr.check_doc_refs(backed, ctx)
    assert mirror_result.status == fallback_result.status == FAIL
    assert mirror_result.detail == fallback_result.detail
    assert "`demo scan`" in mirror_result.detail and "`demo vend`" in mirror_result.detail
    assert "`demo keep`" not in mirror_result.detail


def test_an_example_value_must_match_the_whole_route_template() -> None:
    # Agent docs name routes in fenced commands. assess (what check_doc_refs calls) used to accept any
    # suffix after the first digit segment when the prefix occurred in source, and a static route under
    # that prefix was enough to pass an example value.
    routes = {"auditor/api.py":
              '@app.get("/audit/runs/{run_id}")\n'
              '@app.get("/audit/runs/{run_id}/repos")\n'
              '@app.get("/audit/packs/{pack_id}/guard")\n'
              '@app.get("/audit/packs/summary.json")\n'}
    assert _dead("```bash\ncurl -X GET /audit/runs/42\n```", files=routes) == []
    assert _dead("```bash\ncurl -X GET /audit/runs/42/repos\n```", files=routes) == []
    assert _dead("```bash\ncurl -X GET /audit/packs/pack-123/guard\n```", files=routes) == []
    assert _dead("```bash\ncurl -X GET /audit/runs/42/nonexistent\n```", files=routes) == [
        "GET /audit/runs/42/nonexistent"]
    assert _dead("```bash\ncurl -X GET /audit/packs/pack-1/old-endpoint\n```", files=routes) == [
        "GET /audit/packs/pack-1/old-endpoint"]
    # ``/audit/packs/summary.json`` is the same length, but it is not a parameter where the example sits,
    # and ``/audit/packs/{pack_id}/guard`` does not match a shorter path.
    assert _dead("```bash\ncurl -X GET /audit/packs/pack-123\n```", files=routes) == [
        "GET /audit/packs/pack-123"]


def test_a_route_written_whole_in_source_counts_as_mounted() -> None:
    # ``_mounted`` only tested split points, so a literal the source writes in full (no router prefix) was
    # refused: the function is asked alone, and the route comes back dead.
    files = {"auditor/api.py": '@app.get("/audit/actions.json")\n@app.get("/audit/agent-flow")\n'}
    mounted = getattr(dr, "_" + "mounted")  # the helper this finding is about, reached by its name
    idx = getattr(dr, "_" + "index")(DictTree({**REPO, **files}), dr.Run("demo", Mirrors()))
    assert mounted(idx, "/audit/actions.json") is True
    assert mounted(idx, "/audit/agent-flow") is True
    assert mounted(idx, "/audit/gone.json") is False
    # The way in: a doc naming the route whole, through assess (what check_doc_refs calls).
    assert _dead("Fetch `GET /audit/actions.json`.", files=files) == []
    assert _dead("Fetch `GET /audit/gone.json`.", files=files) == ["GET /audit/gone.json"]


def test_a_non_numeric_example_value_still_matches_a_route_parameter() -> None:
    routes = {"auditor/api.py": '@app.get("/audit/runs/{run_id}")\n'}
    assert _dead("```bash\ncurl -X GET /audit/runs/latest\n```", files=routes) == []
    assert _dead("```bash\ncurl -X GET /audit/runs/latest/missing\n```", files=routes) == [
        "GET /audit/runs/latest/missing"]


def test_a_link_resolves_only_against_its_own_base(monkeypatch) -> None:
    # A non-absolute link resolves from the doc's directory only, never falling back to a same-named file
    # at the repository root; a leading ``/`` resolves from the repository root only, never the doc's directory.
    files = {"README.md": "# root\n", "LICENSE": "MIT\n"}
    ctx = Ctx("demo", Mirrors(), None)
    valid = "Read [the guide](guide.md) and [the root](../README.md).\n"
    assert rr.check_doc_refs(DictTree({**REPO, **files, "docs/AGENTS.md": valid}), ctx).status == PASS

    broken = "Read [readme](README.md), [license](./LICENSE) and [guide](docs/guide.md).\n"
    tree = DictTree({**REPO, **files, "docs/AGENTS.md": broken})
    assert rr.check_doc_refs(tree, ctx).status == FAIL
    assert [r["text"] for r in dr.assess(tree, "demo", Mirrors())["dead"]] == [
        "README.md", "./LICENSE", "docs/guide.md"
    ]

    def extract(doc: str, text: str, scripts: frozenset[str] = frozenset()) -> list[dr.Ref]:
        return [
            dr.Ref(doc, 1, dr.LINK, "/README.md"),
            dr.Ref(doc, 2, dr.LINK, "/docs/../README.md"),
            dr.Ref(doc, 3, dr.LINK, "/guide.md"),
            dr.Ref(doc, 4, dr.LINK, "/src/demo/_version.py"),
            dr.Ref(doc, 5, dr.LINK, "/../outside.md"),
        ]

    monkeypatch.setattr(dr, "extract", extract)
    got = dr.assess(DictTree({**REPO, **files, "docs/AGENTS.md": "links\n"}), "demo", Mirrors())
    assert got["unread"] == [] and got["judged"] == 3
    assert [r["text"] for r in got["dead"]] == ["/guide.md"]


def test_punctuation_after_a_closing_quote_leaves_the_path_whole() -> None:
    text = "```bash\ncat \"auditor/work.py\", 'auditor/evidence.py'.\n```\n"
    assert {r.text for r in dr.extract("README.md", text)} == {"auditor/work.py", "auditor/evidence.py"}


def test_a_word_that_is_also_an_extension_is_no_file_name() -> None:
    """``auditor/json`` may be a branch or two choices: only a name with an extension claims to be a file."""
    got = _assess("The branch is `auditor/json`.")
    assert got["dead"] == [] and got["judged"] == 0, got
