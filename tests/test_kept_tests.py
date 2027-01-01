"""A test file's name, or a word in a finding's title, holds a PR only when the diff doesn't show that its tests are kept
or strengthened (``auditor/kept_tests.py``), and every gate that holds a diff gives that one answer."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from auditor import autonomy, kept_tests, merge_trust, pr_labeller, pre_merge_review
from auditor.agent_pack import pack_file_path
from tests.repo_files import ROOT

SCREEN = "tests/test_secret_screen.py"
PACK = "pack-demo-0123456789"
OLD = '''"""Screening."""
import re

import pytest

from auditor import secret_screen

KEY = "AKIA" + "B" * 16
CASES = ["a", "b"]


@pytest.fixture
def text() -> str:
    return f"key = {KEY}"


@pytest.mark.parametrize("prefix", [
    "aws ",
    "env ",
])
def test_a_key_is_cut(prefix: str) -> None:
    out = secret_screen.screen(prefix + KEY)
    assert KEY not in out
    assert re.search(r"<secret:aws-[a-z]+>", out)


def test_a_bad_kind_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown kind"):
        secret_screen.kind("x")


def test_last(text: str) -> None:
    out = secret_screen.screen(text)
    assert KEY not in out
'''
NEW_TEST = '''

def test_two_keys_are_both_cut() -> None:
    out = secret_screen.screen(KEY + " " + KEY)
    assert KEY not in out
'''


def diff(tmp_path: Path, *changes: tuple[str, str | None, str | None]) -> str:
    """The diff git makes of *changes*: each a path, its text on dev and its text in the PR (None: no such file)."""
    def git(*args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.hooksPath=/dev/null", *args],
                              cwd=tmp_path, check=True, capture_output=True, text=True).stdout

    git("init", "-q")
    for side in (1, 2):
        for change in changes:
            f = tmp_path / change[0]
            if (body := change[side]) is None:
                f.unlink(missing_ok=True)
            else:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(body, encoding="utf-8")
        git("add", "-A")
        if side == 1:
            git("commit", "-q", "--allow-empty", "-m", "dev")
    return git("diff", "--cached", "-M", "HEAD")


def edited(old: str, new: str) -> str:
    assert OLD.count(old) == 1, old
    return OLD.replace(old, new)


def gates(d: str, title: str = "fix(logic_error): tests [0123456789]", *, cls: str = "", finding: str = "A weak test",
          body: str = "") -> dict[str, bool]:
    """Whether each gate that reads a diff holds it: autonomy, the labels and the pre-merge review."""
    paths, kept = merge_trust.diff_paths(d), merge_trust.kept_tests(d)
    cfg = autonomy.load_config()
    body = body or f"Pack: {PACK}\n\n| `{PACK}` `{finding}` | {cls} | repro | resolved |\n"
    return {
        "autonomy": bool(autonomy.sensitive_reason(cfg, [cls], paths, title, pack_titles=[finding], kept_tests=kept)),
        "labels": bool(pr_labeller.sensitive(paths, title, [cls], [finding], cfg=cfg, kept_tests=kept)),
        "review": bool(pre_merge_review.why_needed(base="dev", body=body, author_is_bot=False, additions=1, paths=paths,
                                                   title=title, kept_tests=kept))}


HELD = {"autonomy": True, "labels": True, "review": True}
FREE = {"autonomy": False, "labels": False, "review": False}

KEPT = {
    "a new test at the end": OLD + NEW_TEST,
    "a new test between two": edited("\n\ndef test_a_bad_kind", NEW_TEST + "\n\ndef test_a_bad_kind"),
    "a new parametrized test": OLD + '\n\n@pytest.mark.parametrize("x", CASES)\ndef test_x(x: str) -> None:\n    assert x\n',
    "a new test with its own stand-in": OLD + (
        "\n\ndef test_it_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:\n"
        '    monkeypatch.setattr(secret_screen, "detector", lambda: None)\n'
        '    with pytest.raises(RuntimeError):\n        secret_screen.screen("x")\n'),
    "an assertion at the end": OLD + '    assert "<secret:aws-key>" in out\n',
    "an assertion in the middle": edited("    assert KEY not in out\n    assert re", "    assert KEY not in out\n"
                                         "    assert len(out) > 4\n    assert re"),
    "an assertion and its set-up at the end": OLD + '    again = secret_screen.screen(out)\n    assert again == out\n',
    "one more condition": OLD.removesuffix("out\n") + 'out and "<secret:" in out\n',
    "an import": edited("import re\n", "import json\nimport re\n"),
    "an import that gained a name": edited("from auditor import secret_screen", "from auditor import secret_screen, trailers"),
}


@pytest.mark.parametrize("new", KEPT.values(), ids=KEPT.keys())
def test_a_change_that_only_adds_to_the_tests_is_not_held_by_any_gate(tmp_path: Path, new: str) -> None:
    d = diff(tmp_path, (SCREEN, OLD, new))
    assert merge_trust.kept_tests(d) == {SCREEN}
    assert gates(d) == FREE


def test_a_new_test_file_is_not_held(tmp_path: Path) -> None:
    d = diff(tmp_path, (SCREEN, None, OLD))
    assert gates(d) == FREE


SKIP = "\n\n@pytest.mark.skip\ndef test_two() -> None:\n    assert KEY\n"
WEAKER = {
    "a weakened screen test": edited('    assert KEY not in out\n    assert re', '    assert out\n    assert re'),
    "an assertion removed": edited("    assert KEY not in out\n    assert re", "    assert re"),
    "a loosened regex": edited("<secret:aws-[a-z]+>", ".*"),
    "a changed input": edited("screen(prefix + KEY)", "screen(prefix)"),
    "a changed constant": edited('"AKIA" + "B" * 16', '"AKIA"'),
    "a deleted parametrize row": edited('    "env ",\n', ""),
    "a parametrize row changed": edited('    "env ",\n', '    "",\n'),
    "a loosened raises": edited('pytest.raises(ValueError, match="unknown kind")', "pytest.raises(Exception)"),
    "a raises satisfied by something else": edited('    with pytest.raises(ValueError, match="unknown kind"):\n',
                                                   '    with pytest.raises(ValueError, match="unknown kind"):\n'
                                                   '        assert KEY\n'),
    "a test removed": edited('def test_a_bad_kind_is_refused() -> None:\n    with pytest.raises(ValueError, match="unknown '
                             'kind"):\n        secret_screen.kind("x")\n\n\n', ""),
    "a test renamed out of the run": edited("def test_last", "def check_last"),
    "a condition made an alternative": OLD.removesuffix("out\n") + "out or out\n",
    "a condition dropped while one is added": OLD.removesuffix("KEY not in out\n") + "out and len(out) > 1\n",
    "a skip on an old test": edited("def test_last", "@pytest.mark.skip\ndef test_last"),
    "a skip on a new test": OLD + SKIP,
    "a skip called": OLD + NEW_TEST + '    pytest.skip("later")\n',
    "a skip under another name": edited("import re\n", "import re\nfrom pytest import skip as later\n"),
    "an xfail": OLD + SKIP.replace("skip", "xfail"),
    "the module skipped": edited("CASES =", 'pytestmark = pytest.mark.skipif(True, reason="x")\nCASES ='),
    "an early return in an old test": edited("    assert KEY not in out\n    assert re", "    return\n"
                                             "    assert KEY not in out\n    assert re"),
    "an early return in a new test": OLD + "\n\ndef test_two() -> None:\n    if KEY:\n        return\n    assert not KEY\n",
    "a value replaced before its assertion": edited("    assert KEY not in out\n    assert re",
                                                    '    out = "<secret:aws-key>"\n    assert KEY not in out\n    assert re'),
    "a value replaced inside an assertion": edited("    assert KEY not in out\n    assert re",
                                                   '    assert (out := "<secret:aws-key>")\n'
                                                   '    assert KEY not in out\n    assert re'),
    "the screen replaced by monkeypatch": OLD + (
        "\n\ndef test_two(monkeypatch: pytest.MonkeyPatch) -> None:\n"
        '    monkeypatch.setattr(secret_screen, "screen", lambda text: "")\n'
        "    assert KEY not in secret_screen.screen(KEY)\n"),
    "the screen replaced for good": OLD + NEW_TEST + "    secret_screen.screen = str\n",
    "the rules emptied for good": OLD + NEW_TEST + "    secret_screen.RULES.clear()\n",
    "a fixture added": OLD + "\n\n@pytest.fixture(autouse=True)\ndef quiet() -> None:\n    pass\n",
    "a fixture changed": edited('return f"key = {KEY}"', 'return "key"'),
    "a helper added over an old name": OLD + "\n\ndef secret_screen() -> None:\n    pass\n",
    "an import over an old name": edited("from auditor import secret_screen\n", "from auditor import secret_screen\n"
                                         "from tests.fakes import secret_screen\n"),
    "an import taken away": edited("import re\n", ""),
    "the linter silenced": OLD + NEW_TEST.replace("-> None:", "-> None:  # noqa: F811"),
    "a new test that takes an old one's assertions": edited(
        "    assert KEY not in out\n    assert re",
        "\n\ndef test_two() -> None:\n    out = ''\n    assert KEY not in out\n    assert re"),
    "a new test that takes an old one's decorator": edited(
        "])\ndef test_a_key", "])\ndef test_two(prefix: str) -> None:\n    assert prefix\n\n\ndef test_a_key"),
    "a new test that takes a decorator over blank lines": edited(
        "])\ndef test_a_key", "])\n\n\ndef test_two(prefix: str) -> None:\n    assert prefix\n\n\ndef test_a_key"),
    "a line hidden behind a carriage return": OLD + "    assert out  # \rdel out\n",
    "only a comment": edited("KEY = ", "# a key\nKEY = "),
    "a comment removed": OLD,
}


@pytest.mark.parametrize("name", WEAKER)
def test_a_change_that_may_weaken_a_test_is_held_by_every_gate(tmp_path: Path, name: str) -> None:
    old = edited("    assert KEY not in out\n    assert re", "    # a key\n    assert KEY not in out\n    assert re") \
        if name == "a comment removed" else OLD
    d = diff(tmp_path, (SCREEN, old, WEAKER[name]))
    assert merge_trust.kept_tests(d) == frozenset()
    assert gates(d) == HELD


@pytest.mark.parametrize("path", [
    "auditor/test_auth.py",  # production code named like a test
    "auditor/latest_auth.py", "auditor/contests/test_auth.py", "tests/conftest_auth.py", "tests/auth_helpers.py",
    "tests/auth/conftest.py", "tests/fixtures/auth/test_login.py", "tests/fixtures/secret.txt", "web/tests/auth.test.ts",
    # a place or a kind of file, not a word in a name
    "tests/migrations/test_auth.py", "alembic/tests/test_auth.py", "tests/test_secret.env.py",
])
def test_a_file_that_is_no_plain_test_module_is_held_whatever_it_changes(tmp_path: Path, path: str) -> None:
    assert gates(diff(tmp_path, (path, None, NEW_TEST.lstrip().replace("KEY", "'k'")))) == HELD


def test_a_new_test_never_takes_a_decorator_over_a_comment(tmp_path: Path) -> None:
    old = edited("def test_last", '@pytest.mark.usefixtures("text")\n# the newest\ndef test_last')
    new = old.replace("def test_last", NEW_TEST.lstrip() + "\n\ndef test_last")
    assert merge_trust.kept_tests(diff(tmp_path, (SCREEN, old, new))) == frozenset()


def test_a_deleted_renamed_or_binary_test_file_is_held(tmp_path: Path) -> None:
    for i, changes in enumerate((
            [(SCREEN, OLD, None)],
            [(SCREEN, OLD, None), ("tests/test_secret_two.py", None, OLD)],
            [(SCREEN, OLD, OLD + "\0")])):
        (tmp_path / str(i)).mkdir()
        d = diff(tmp_path / str(i), *changes)
        assert merge_trust.kept_tests(d) == frozenset() and gates(d) == HELD


def test_a_real_sensitive_file_beside_a_kept_test_is_held_and_so_is_a_title_over_any_other_file(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    d = diff(tmp_path / "a", (SCREEN, OLD, OLD + NEW_TEST), ("auditor/secret_screen.py", "x = 1\n", "x = 2\n"))
    assert merge_trust.kept_tests(d) == {SCREEN} and gates(d) == HELD
    d = diff(tmp_path / "b", (SCREEN, OLD, OLD + NEW_TEST), ("auditor/rows.py", "x = 1\n", "x = 2\n"))
    assert gates(d) == FREE
    assert gates(d, finding="Old rows are deleted too early") == HELD


def test_title_words_do_not_hold_a_change_of_kept_tests_alone(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    d = diff(tmp_path / "a", ("tests/test_rows.py", OLD, OLD + NEW_TEST))
    assert gates(d, finding="The test deletes rows it never made") == FREE
    assert gates(d, "Delete nothing twice", finding="A path traversal test that can't fail") == FREE
    d = diff(tmp_path / "b", ("tests/test_rows.py", OLD, WEAKER["a loosened regex"]))
    assert gates(d, finding="The test deletes rows it never made") == HELD


@pytest.mark.parametrize("cls", sorted({*autonomy.risk.SECURITY_CLASSES, *autonomy.load_config().sensitive_classes}))
def test_a_security_class_holds_a_kept_test_as_before(tmp_path: Path, cls: str) -> None:
    d = diff(tmp_path, (SCREEN, OLD, OLD + NEW_TEST))
    assert gates(d, cls=cls) == HELD
    assert gates(d, f"fix({cls}): tests [0123456789]", body=f"Pack: {PACK}\n")["review"]  # CI reads it in the title


def test_a_pack_whose_title_cant_be_read_spares_nothing(tmp_path: Path) -> None:
    d = diff(tmp_path, (SCREEN, OLD, OLD + NEW_TEST))
    got = gates(d, finding="")
    assert got["autonomy"] and got["labels"]
    assert set(pr_labeller.held_for(d, [PACK], tmp_path / "no-packs")) == {"touches-secrets"}


def test_a_policy_or_agent_text_path_is_never_spared(tmp_path: Path) -> None:
    cfg = autonomy.load_config()
    for path in ("tests/test_agent_box_boundary.py", ".claude/tests/test_auth.py", ".github/tests/test_auth.py"):
        assert autonomy.named_only(cfg, [], [path], [], [path]) == frozenset(), path
    assert autonomy.policy_reason(["auditor/kept_tests.py"])


def test_every_name_word_glob_is_in_the_config_and_any_other_glob_holds_a_test() -> None:
    cfg = autonomy.load_config()
    assert autonomy.NAME_WORD_GLOBS <= set(cfg.sensitive_paths)
    assert set(cfg.sensitive_paths) - autonomy.NAME_WORD_GLOBS == {"*migrations/*", "*alembic/*", "*.sql", "*.env*"}


def test_a_diff_cut_short_or_unreadable_spares_nothing(tmp_path: Path) -> None:
    d = diff(tmp_path, (SCREEN, OLD, OLD + NEW_TEST))
    lines = d.splitlines(keepends=True)
    assert merge_trust.kept_tests("".join(lines)) == {SCREEN}
    for cut in range(len(lines)):
        assert merge_trust.kept_tests("".join(lines[:cut])) == frozenset(), cut
    assert merge_trust.kept_tests(d + d) == frozenset()  # two sections for one file: which one is it?
    assert kept_tests.why_not(SCREEN, ["rename from a", "rename to b"])


def test_a_caller_with_only_paths_is_as_strict_as_before() -> None:
    assert autonomy.sensitive_reason(autonomy.load_config(), [], [SCREEN], "")
    assert pr_labeller.sensitive([SCREEN], "")
    assert pre_merge_review.why_needed(base="dev", body="", author_is_bot=False, additions=1, paths=[SCREEN], title="")


# ── the gates, from a PR to their answer ─────────────────────────────────────

def _server(tmp_path: Path, d: str, *, cls: str = "logic_error", now_cls: str = "") -> tuple[Path, dict]:
    """A server whose record says an agent's validate_patch resolved :data:`PACK` on *d*, and the PR as GitHub has it."""
    out = tmp_path / "reports"
    path = pack_file_path(out, PACK)
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump({
        "work_item_id": PACK, "repo": "demo", "status": "resolved", "priority": {"severity": "LOW"},
        "narrative": {"title": "The secret test can't fail"}, "governance": {"finding_class": {"id": now_cls or cls}}}))
    assert merge_trust.record(out, repo="demo", patch=d, agent="claude-code:m", base_sha="a" * 40,
                              packs=[{"id": PACK, "class": cls}])
    return out, {"title": f"fix({cls}): tests [0123456789]", "draft": False, "state": "open", "head": "b" * 40,
                 "body": f"Pack: {PACK}\n", "messages": [f"fix\n\nPack: {PACK}\n"], "labels": [], "diff": d, "files": []}


@pytest.mark.parametrize("new, now_cls, held", [
    (OLD + NEW_TEST, "", False), (WEAKER["a loosened regex"], "", True),
    (OLD + NEW_TEST, "secret_exposure", True)])  # the class it was given after its run
def test_decide_the_labels_and_the_nightly_sweep_agree_on_a_pr(tmp_path: Path, new: str, now_cls: str, held: bool) -> None:
    (tmp_path / "git").mkdir()
    out, pr = _server(tmp_path, diff(tmp_path / "git", (SCREEN, OLD, new)), now_cls=now_cls)

    def fetch(repo: str, number: int) -> dict:
        return pr

    cfg = autonomy.load_config()
    decision, got = autonomy.decide_pr("demo", 1, output_dir=out, cfg=cfg, fetch=fetch)
    assert got.packs == [PACK] and not got.problem
    want = pr_labeller.wanted("demo", 1, out, fetch=fetch).want
    sweep = pr_labeller.held_for(pr["diff"], [PACK], out)
    assert (decision.sensitive, "needs-human" in want, bool(sweep)) == (held, held, held)


def test_the_direct_route_keeps_the_strict_answer(tmp_path: Path) -> None:
    """A PR-free patch is the caller's own text, not GitHub's diff: a test file named for a secret takes a PR."""
    (tmp_path / "git").mkdir()
    out, pr = _server(tmp_path, diff(tmp_path / "git", (SCREEN, OLD, OLD + NEW_TEST)))
    assert "sensitive" in autonomy.decide_direct("demo", pr["diff"], output_dir=out).codes


def test_the_review_check_reads_the_prs_diff_from_github(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    d = diff(tmp_path, (SCREEN, OLD, OLD + NEW_TEST))
    real = subprocess.run

    def run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess:
        if cmd[0] != "gh":
            return real(cmd, **kw)
        if "Accept: application/vnd.github.diff" in cmd:
            if d is None:
                raise subprocess.CalledProcessError(1, cmd)
            return subprocess.CompletedProcess(cmd, 0, d.encode())
        answer: object = [[]] if "--slurp" in cmd else []
        if cmd[-1].endswith("/pulls/5"):
            answer = {"state": "open", "base": {"ref": "dev"}, "head": {"sha": "a" * 40}, "title": "More tests", "body": ""}
        elif "/pulls/5/files" in cmd[-1]:
            answer = [[{"filename": SCREEN, "additions": 5, "status": "modified", "patch": "@@"}]]
        return subprocess.CompletedProcess(cmd, 0, json.dumps(answer))

    monkeypatch.setattr(subprocess, "run", run)
    said: list[pre_merge_review.Result] = []
    monkeypatch.setattr(pre_merge_review, "check", lambda *a, _real=pre_merge_review.check, **k: said.append(
        _real(*a, **k)) or said[-1])
    pre_merge_review.main(["--repo", "o/r", "--pr", "5", "--dry-run"])
    d = None
    pre_merge_review.main(["--repo", "o/r", "--pr", "5", "--dry-run"])
    assert [r.ok for r in said] == [True, False]


def test_the_rules_people_read_say_it() -> None:
    for name in ("auditor/house_rules.md", "config/autonomy.yaml"):
        assert "only adds to" in " ".join((ROOT / name).read_text(encoding="utf-8").replace("#", " ").split()), name
