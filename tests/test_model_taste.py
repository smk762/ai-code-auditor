"""The model taste (auditor/model_taste.py): fixed packs worked again on an outside model, chat only."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from auditor import model_scope, model_taste

MODEL = "openrouter/z-ai/glm-5.3:free"


def _git(cwd: Path, *args: str) -> str:
    # no inherited GIT_DIR, work tree, index or user config: each would point these commands somewhere else
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_AUTHOR_NAME="t",
               GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=env).stdout


def test_the_git_helper_ignores_an_ambient_git_dir_and_user_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    elsewhere, repo, config = tmp_path / "elsewhere", tmp_path / "repo", tmp_path / "gitconfig"
    _git(tmp_path, "init", "-q", str(elsewhere))
    config.write_text("[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = false\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_DIR", str(elsewhere / ".git"))
    _git(tmp_path, "init", "-q", str(repo))
    assert _git(repo, "rev-parse", "--absolute-git-dir").strip() == str(repo / ".git")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")


@pytest.fixture
def mirror(tmp_path: Path) -> Path:
    """A mirror whose origin/dev has: a one-pack fix, a two-pack fix and a large one-pack fix."""
    origin = tmp_path / "origin"
    _git(tmp_path, "init", "-q", "-b", "dev", str(origin))
    (origin / "m.py").write_text("def pages(n, size):\n    return n // size\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "base")
    (origin / "m.py").write_text("def pages(n, size):\n    return -(-n // size)\n")
    _git(origin, "commit", "-qam", "fix: round up\n\nPack: pack-r-small")
    (origin / "n.py").write_text("x = 1\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "fix: two\n\nPack: pack-r-a\nPack: pack-r-b")
    (origin / "o.py").write_text("y = 1\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "fix: first go\n\nPack: pack-r-twice")
    (origin / "o.py").write_text("y = 2\n")
    _git(origin, "commit", "-qam", "fix: follow-up\n\nPack: pack-r-twice")
    (origin / "big.py").write_text("".join(f"v{i} = {i}\n" for i in range(200)))
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "fix: big\n\nPack: pack-r-big")
    m = tmp_path / "mirror"
    _git(tmp_path, "clone", "-q", str(origin), str(m))
    return m


def _call(name: str, **args) -> dict:
    return {"id": f"c-{name}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class Router:
    """A scripted OpenRouter: each turn answers with the next list of tool calls, or a status code."""

    def __init__(self, *turns):
        self.turns, self.urls, self.models = list(turns), [], []

    def __call__(self, url, *, json, headers, timeout):
        self.urls.append(url)
        self.models.append(json["model"])
        turn = self.turns.pop(0) if self.turns else []
        status = turn if isinstance(turn, int) else 200

        class Resp:
            status_code = status
            text = ""

            def raise_for_status(self):
                if status >= 400:
                    import requests

                    raise requests.HTTPError(response=self)

            def json(self):
                return {"model": "z-ai/glm-5.3", "usage": {"prompt_tokens": 900, "completion_tokens": 100},
                        "choices": [{"message": {"role": "assistant", "content": "", "tool_calls": turn}}]}

        return Resp()


@pytest.fixture
def env(monkeypatch, mirror, set_limits):
    set_limits({"spend.providers.openrouter_usd": 1})  # a hosted platform's code default is 0: every call refused
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-" + "k" * 30)
    monkeypatch.setattr(model_taste, "brief", lambda out, pid: f"# {pid}\nThe last page is dropped in m.py.")
    monkeypatch.setattr(model_scope, "check", lambda repo, model, **kw: None)
    monkeypatch.setattr("auditor.fix_loop.with_retries", lambda fn, **kw: fn())
    return lambda repo: mirror


def test_cases_take_one_pack_fixes_under_the_size_cap_named_by_one_commit(mirror):
    got = model_taste.cases(["r"], lambda r: mirror, max_added=80)
    assert [c.pack_id for c in got] == ["pack-r-small"]
    assert got[0].added == 1


def test_cases_skips_a_commit_whose_git_show_fails_without_aborting_other_repos(mirror, monkeypatch):
    real_run = subprocess.run

    def flaky_run(cmd, *args, **kwargs):
        if "show" in cmd and str(mirror) in cmd and not getattr(flaky_run, "failed", False):
            flaky_run.failed = True
            raise subprocess.CalledProcessError(128, cmd, stderr="bad object")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", flaky_run)
    got = model_taste.cases(["bad", "good"], lambda _r: mirror, max_added=80)
    assert [(c.repo, c.pack_id) for c in got] == [("bad", "pack-r-small"), ("good", "pack-r-small")]


@pytest.mark.parametrize("name", ["..", "."])
def test_a_model_named_only_by_dots_keeps_its_results_in_its_own_folder(tmp_path, name):
    p = model_taste.result_path(tmp_path, name, "pack-x")
    assert p.parent.parent == tmp_path / model_taste.DIR
    assert p.parent.name not in ("..", ".")


def test_distinct_model_names_do_not_collide_on_result_path(tmp_path):
    a = model_taste.result_path(tmp_path, "org/model", "pack-x")
    b = model_taste.result_path(tmp_path, "org_model", "pack-x")
    assert a != b and a.parent != b.parent
    assert a.parent.parent == b.parent.parent == tmp_path / model_taste.DIR


def test_eligible_needs_public_and_opted_in(monkeypatch):
    monkeypatch.setattr(model_scope, "opted_in", lambda r: r != "closed")
    vis = {"pub": "public", "priv": "private", "closed": "public", "lost": None}
    assert model_taste.eligible(list(vis), visibility=vis.get) == ["pub"]


def test_a_replays_files_include_names_with_spaces_and_quoted_ones(env, mirror, tmp_path):
    # pack-ai-code-auditor-b8387952d9
    case = model_taste.cases(["r"], env)[0]
    router = Router([_call("write_file", path="page count.py", content="x = 1\n")],
                    [_call("write_file", path="caf\u00e9.py", content="x = 1\n")],
                    [_call("validate", summary="two files")])
    res = model_taste.replay(case, MODEL, output_dir=tmp_path / "out", mirror=env, post=router)
    assert res["files"]["model"] == ["caf\u00e9.py", "page count.py"] and res["files"]["fix"] == ["m.py"]


def test_replay_works_the_case_and_sends_only_the_chat(env, mirror, tmp_path):
    case = model_taste.cases(["r"], env)[0]
    router = Router([_call("read_file", path="m.py")],
                    [_call("write_file", path="m.py", content="def pages(n, size):\n    return (n + size - 1) // size\n")],
                    [_call("validate", summary="rounds the page count up")])
    refs = _git(mirror, "for-each-ref")
    res = model_taste.replay(case, MODEL, output_dir=tmp_path / "out", mirror=env, post=router)
    assert res["outcome"] == "validate" and res["usd"] == 0.0 and res["turns"] == 3
    assert set(router.urls) == {"https://openrouter.ai/api/v1/chat/completions"}
    assert set(router.models) == {"z-ai/glm-5.3:free"}  # the router's own id: the host prefix is ours
    assert res["files"]["both"] == ["m.py"] and "(n + size - 1)" in res["patch"] and "-(-n" in res["reference"]
    assert res["said"]["summary"] == "rounds the page count up"
    assert _git(mirror, "for-each-ref") == refs and not (mirror / ".git" / "worktrees").exists()
    assert json.loads(model_taste.result_path(tmp_path / "out", MODEL, case.pack_id).read_text())["outcome"] == "validate"


def test_a_refusal_stops_the_model_and_keeps_the_case_for_next_time(env, tmp_path):
    picked = model_taste.cases(["r"], env)
    out = tmp_path / "out"
    got = model_taste.run([MODEL], picked * 2, output_dir=out, mirror=env, post=Router(429))
    assert got["stopped"] and MODEL in got["stopped"]
    assert len(got["done"][MODEL]) == 1  # the second case wasn't sent
    assert not model_taste.result_path(out, MODEL, picked[0].pack_id).exists()


def test_a_repo_out_of_scope_is_skipped_unsent(env, monkeypatch, tmp_path):
    def refuse(repo, model, **kw):
        raise model_scope.OutsideModelRefused("not opted in")

    monkeypatch.setattr(model_scope, "check", refuse)
    router = Router()
    got = model_taste.run([MODEL], model_taste.cases(["r"], env), output_dir=tmp_path, mirror=env, post=router)
    assert got == {"done": {}, "stopped": {}} and router.urls == []


def test_report_sums_results(env, tmp_path):
    case = model_taste.cases(["r"], env)[0]
    model_taste.replay(case, MODEL, output_dir=tmp_path, mirror=env,
                       post=Router([_call("give_up", category="wrong_pack", message="the brief names no file")]))
    (row,) = model_taste.report(tmp_path)
    assert row["model"] == MODEL and row["outcomes"] == {"gave_up": 1} and row["same_files"] == 0


def test_a_session_without_a_seconds_figure_is_left_out_of_the_mean(env, tmp_path):
    case = model_taste.cases(["r"], env)[0]
    model_taste.replay(case, MODEL, output_dir=tmp_path, mirror=env,
                       post=Router([_call("give_up", category="wrong_pack", message="the brief names no file")]))
    timed = model_taste.result_path(tmp_path, MODEL, case.pack_id)
    res = json.loads(timed.read_text())
    res["seconds"] = 10.0
    timed.write_text(json.dumps(res))
    older = timed.with_name("older-session.json")
    res.pop("seconds")
    older.write_text(json.dumps(res))
    (row,) = model_taste.report(tmp_path)
    assert row["sessions"] == 2 and row["mean_seconds"] == 10.0


def test_every_models_session_is_charged_on_its_own(env, tmp_path):
    from auditor.spend_ledger import get_ledger

    case = model_taste.cases(["r"], env)[0]
    for model in (MODEL, "openrouter/z-ai/glm-5.3"):
        model_taste.replay(case, model, output_dir=tmp_path, mirror=env,
                           post=Router([_call("give_up", category="wrong_pack", message="the brief names no file")]))
    rows = [r for r in get_ledger().rows_since(0) if r[1] == model_taste.LANE]
    assert sorted(r[2] for r in rows) == sorted([MODEL, "openrouter/z-ai/glm-5.3"])


def test_brief_omits_resolved_status_and_earlier_attempts(tmp_path):
    packs_dir = tmp_path / "agent_packs"
    packs_dir.mkdir()
    (packs_dir / "pack-r-small.yaml").write_text(json.dumps({
        "work_item_id": "pack-r-small",
        "kind": "nightly",
        "status": "resolved",
        "repo": {"name": "r"},
        "location": {"file_path": "m.py", "line": 1},
        "narrative": {"title": "Off-by-one page count"},
        "verification": {
            "evidence": {"reason": "1 test(s) fail on dev: tests/test_m.py::test_secret_repro"},
            "attempts": [{"at": "2026-12-20T00:00:00Z", "status": "resolved", "agent": "claude-code:opus",
                          "evidence": "repro", "tool": "pytest",
                          "reason": "tests/test_m.py::test_exact_solution_name"}],
        },
        "repair": {"draft_pr_url": "https://github.com/o/r/pull/99",
                   "pack_url": "http://10.0.0.5:8765/audit/packs/pack-r-small"},
    }))
    text = model_taste.brief(tmp_path, "pack-r-small")
    assert "- **status:** open" in text
    assert "Earlier attempts" not in text
    assert "test_exact_solution_name" not in text
    assert "test_secret_repro" not in text
    assert "10.0.0.5" not in text
    assert "Full pack:" not in text


def test_replay_and_run_do_not_save_refused_or_unsent_sessions(env, monkeypatch, tmp_path):
    picked = model_taste.cases(["r"], env)
    out = tmp_path / "out"
    res = model_taste.replay(picked[0], MODEL, output_dir=out, mirror=env, post=Router(429))
    assert res["refused"] is True and res["turns"] == 0
    assert not model_taste.result_path(out, MODEL, picked[0].pack_id).exists()

    # 404 (unknown model) fails on turn 1 after chat.turns incremented; must not save and must stop the model
    got_404 = model_taste.run([MODEL], picked * 2, output_dir=out, mirror=env, post=Router(404))
    assert got_404["stopped"] and MODEL in got_404["stopped"]
    assert len(got_404["done"][MODEL]) == 1
    assert not model_taste.result_path(out, MODEL, picked[0].pack_id).exists()

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    got = model_taste.run([MODEL], picked * 2, output_dir=out, mirror=env, post=Router())
    assert got["stopped"] and MODEL in got["stopped"]
    assert len(got["done"][MODEL]) == 1
    assert not model_taste.result_path(out, MODEL, picked[0].pack_id).exists()


def test_budget_exceeded_in_hold_is_not_saved_and_stops_the_model(env, set_limits, tmp_path):
    """Remaining provider cap > 0 (passes check) but < turn-1 worst_case (fails hold) must not save a bogus result."""
    set_limits({"spend.providers.openrouter_usd": 0.001})
    paid = "openrouter/openai/gpt-5.6-terra"
    picked = model_taste.cases(["r"], env)
    out = tmp_path / "out"
    got = model_taste.run([paid], picked * 2, output_dir=out, mirror=env, post=Router())
    assert got["stopped"] and paid in got["stopped"]
    assert len(got["done"][paid]) == 1
    assert not model_taste.result_path(out, paid, picked[0].pack_id).exists()
