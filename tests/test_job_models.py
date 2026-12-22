"""Model mixes and the job map (#1636): the deal is frozen, an outside model never gets a closed repo's unit, and an
env var that pins one model switches the mix off and says so."""
from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

import cli
from auditor import comparisons, hash_deal, job_models, model_registry
from auditor.contracts import CodeUnit
from auditor.llm_cache import review_key, unit_key
from auditor.model_registry import Mix, MixArm, load

O55, O56, S55, S56 = "claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5", "claude-sonnet-5-6"
GROK, NEON, HELIUM = "grok-4.7", "gemini-4-neon", "gemini-helium"
# The owner's shares, 2026-12-22, and the salt. A change here re-deals units in the middle of the comparison.
SHARES = {O55: 30, O56: 15, GROK: 15, NEON: 15, HELIUM: 15, S55: 5, S56: 5}
SALT = "finders-2026-12"
FINDERS = model_registry.REGISTRY.mixes["finders"]
IDS = [f"unit-{i}" for i in range(4000)]
# Read off the deal once: the literal answers, so a change to the hash or the bands can't agree with itself.
FROZEN = {  # id: (its model, its model when the repo is closed to outside models)
    "unit-0": (NEON, O55), "unit-1": (O56, O56), "unit-2": (HELIUM, O55), "unit-3": (NEON, S56),
    "unit-4": (GROK, O55), "unit-5": (O55, O55), "unit-7": (O55, O55), "unit-8": (O56, O56),
    "unit-12": (HELIUM, O55), "unit-13": (GROK, O55), "unit-18": (S55, S55), "unit-23": (S55, S55),
    "unit-25": (S56, S56), "unit-37": (S56, S56),
}


def _unit(raw: str = "def f():\n    return 1\n", repo: str = "r", symbol: str = "f") -> CodeUnit:
    return CodeUnit(id="u", repo=repo, file_path="/m/r/a.py", symbol=symbol, kind="function", language="python",
                    start_line=1, end_line=2, raw_text=raw)


def _oracle(key: str, shares: dict[str, float], salt: str, scale: float = 100.0) -> str:
    p = int(hashlib.sha256(f"{salt}:{key}".encode()).hexdigest(), 16) % 10000 / 100 * scale / 100
    edge = 0.0
    for model, share in shares.items():
        edge += share
        if p < edge:
            return model
    raise AssertionError(p)


def _outside_blocked(model: str) -> str:
    return "" if model.startswith("claude") else job_models.NOT_OPTED_IN


def test_the_finders_mix_is_the_owners_shares() -> None:
    assert FINDERS.salt == SALT and {a.model: a.share_pct for a in FINDERS.arms} == SHARES
    assert list(FINDERS.models) == list(SHARES)


def test_the_deal_is_frozen_by_literal_and_by_an_independent_hash() -> None:
    got = {k: job_models.deal(FINDERS, k) for k in IDS}
    assert {k: (got[k].model, job_models.deal(FINDERS, k, _outside_blocked).model) for k in FROZEN} == FROZEN
    assert {k: d.model for k, d in got.items()} == {k: _oracle(k, SHARES, SALT) for k in IDS}
    n = Counter(d.model for d in got.values())
    assert all(abs(n[m] / len(IDS) * 100 - share) < 2.5 for m, share in SHARES.items()), n


def test_a_unit_an_outside_model_may_not_see_is_dealt_again_between_the_claude_models() -> None:
    claude = {m: s for m, s in SHARES.items() if m.startswith("claude")}
    moved = 0
    for k in IDS:
        plain, d = job_models.deal(FINDERS, k), job_models.deal(FINDERS, k, _outside_blocked)
        assert d.first == plain.model
        if d.first in claude:
            assert d == plain  # a Claude model's own units don't move
            continue
        moved += 1
        assert d.reason == job_models.NOT_OPTED_IN and d.model == _oracle(k, claude, f"{SALT}:may-see", 55)
    assert abs(moved / len(IDS) - 0.45) < 0.03
    with pytest.raises(ValueError, match="no model of the x mix may see"):
        job_models.deal(Mix("x", "s", (MixArm(GROK, 50), MixArm(NEON, 50))), "k", _outside_blocked)


def test_the_repo_opt_in_decides_what_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import model_scope

    monkeypatch.setattr(model_scope, "opted_in", lambda repo, **_: repo == "open")
    assert [job_models.repo_block("open")(m) for m in SHARES] == [""] * 7
    assert {m for m in SHARES if job_models.repo_block("closed")(m)} == {GROK, NEON, HELIUM}


def test_a_units_id_holds_through_layout_model_effort_and_prompt_changes() -> None:
    a, b = _unit(), _unit("def f():\n\n  return 1   \n")
    assert unit_key(a, "/m/r") == unit_key(b, "/m/r") != unit_key(_unit("def f():\n    return 2\n"), "/m/r")
    assert len({unit_key(u, "/m/r") for u in (a, _unit(repo="s"), _unit(symbol="g"), replace(a, file_path="/m/r/b.py"))}) == 4
    keys = {review_key(provider="anthropic", model=m, effort=e, instructions=i, unit=a)
            for m in (O55, O56) for e in ("low", "medium") for i in ("x", "y")}
    assert len(keys) == 8 and unit_key(a, "/m/r") not in keys


def test_a_units_id_is_the_same_in_every_checkout_and_is_frozen() -> None:
    """The id holds the path in the repo, not where the repo is: a moved mirror would deal every unit again."""
    ids = {unit_key(replace(_unit(), file_path=f"{root}/pkg/a.py"), root) for root in ("/m/r", "/other/host/r", "/r/r", "r")}
    assert ids == {"0125b5301b0602fef5fa5cfb925ab559bed6b0f03c944e1189775b72a8f5bd64"}  # a change here re-deals every unit in the middle of the comparison
    assert unit_key(replace(_unit(), file_path="/m/r/x/../pkg/a.py"), "/m/r") in ids


def test_the_pack_comparisons_and_the_mixes_deal_from_one_implementation() -> None:
    assert comparisons.hash_int is hash_deal.hash_int and comparisons.point is hash_deal.point
    assert comparisons.band is hash_deal.band
    assert hash_deal.band([10, 20], 9.99) == 0 and hash_deal.band([10, 20], 10.0) == 1
    assert hash_deal.band([10, 20], 30.0) is None


# ── what a job runs ──────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _no_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for job in model_registry.JOB_SPECS:
        for var in job_models.env_names(job):
            monkeypatch.delenv(var, raising=False)


def test_both_jobs_run_the_finders_mix_and_no_timer_pins_one_model() -> None:
    for job in model_registry.JOB_SPECS:
        assert (p := job_models.plan(job)).mix is FINDERS and p.effort == "medium", job
    units = Path(__file__).parents[1] / "contrib/systemd/user"
    for unit in ("ai-audit-batch-review.service", "ai-audit-hunt-weekly.service"):
        run = [x for x in (units / unit).read_text(encoding="utf-8").splitlines() if x.startswith("ExecStart=")]
        assert len(run) == 1 and "--model" not in run[0] and "--effort" not in run[0], unit
    # another profile's repos aren't part of the comparison: its timer keeps its one model
    assert f"--batch --model {O55} --effort medium" in (units / "ai-audit-profile@.service").read_text(encoding="utf-8")


def test_the_callers_model_then_the_env_then_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    assert job_models.plan("weekly_hunt").source == "config/models.yaml: jobs.weekly_hunt"
    monkeypatch.setenv("AI_AUDIT_WEEKLY_HUNT_MODEL", O55)
    monkeypatch.setenv("AI_AUDIT_WEEKLY_HUNT_EFFORT", "high")
    p = job_models.plan("weekly_hunt")
    off = " (the finders mix is off)"
    assert (p.models, p.effort, p.source) == ((O55,), "high", "AI_AUDIT_WEEKLY_HUNT_MODEL" + off)
    p = job_models.plan("weekly_hunt", model=S55, effort="low")
    assert (p.models, p.effort, p.source) == ((S55,), "low", "--model" + off)


def test_an_env_var_that_pins_one_model_switches_the_mix_off_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    p = job_models.plan("batch_review")
    assert p.mix is FINDERS and p.models == tuple(SHARES) and p.model == ""
    monkeypatch.setenv("AI_AUDIT_BATCH_REVIEW_MODEL", O56)
    p = job_models.plan("batch_review")
    assert p.mix is None and p.models == (O56,)
    assert p.source == "AI_AUDIT_BATCH_REVIEW_MODEL (the finders mix is off)" and p.source in str(p)


@pytest.mark.parametrize(("edit", "names"), [
    (lambda d: d["mixes"]["finders"]["arms"][0].update(share_pct=29), "mixes.finders.arms: the shares total 99"),
    (lambda d: d["mixes"]["finders"]["arms"][0].update(share_pct=31), "mixes.finders.arms: the shares total 101"),
    (lambda d: d["mixes"]["finders"]["arms"][0].update(share_pct=0), "arms[0].share_pct: must be above 0"),
    (lambda d: d["mixes"]["finders"]["arms"][0].update(share_pct=29.999), "arms[0].share_pct: at most two decimals"),
    (lambda d: d["mixes"]["finders"]["arms"][0].update(model="claude-opus-9"), "'claude-opus-9' has no entry under"),
    (lambda d: d["mixes"]["finders"]["arms"][0].update(model=O56), "mixes.finders.arms: a model is listed twice"),
    (lambda d: d["mixes"]["finders"]["arms"][0].update(agent="x"), "arms[0]: unknown key 'agent'"),
    (lambda d: d["mixes"]["finders"].update(salt=" "), "mixes.finders.salt: must be text"),
    (lambda d: d["mixes"]["finders"].update(arms=[{"model": O55, "share_pct": 100}]), "two or more models"),
    (lambda d: d["jobs"].pop("weekly_hunt"), "jobs: 'weekly_hunt' is missing"),
    (lambda d: d["jobs"].update(wiki={"model": O55, "effort": "low"}), "jobs: unknown key 'wiki'"),
    (lambda d: d["jobs"].update(weekly_hunt={"model": O55}), "jobs.weekly_hunt: 'effort' is missing"),
    (lambda d: d["jobs"]["weekly_hunt"].update(effort="max"), "jobs.weekly_hunt.effort: must be one of"),
    (lambda d: d["jobs"]["weekly_hunt"].update(mix="finders"), "must name either a model or a mix"),
    (lambda d: d["jobs"]["weekly_hunt"].pop("model"), "must name either a model or a mix"),
    (lambda d: d["jobs"]["weekly_hunt"].update(model="claude-opus-9"), "'claude-opus-9' has no entry under prices"),
    (lambda d: d["jobs"]["weekly_hunt"].update(model=GROK), "needs a Claude model for the repos"),
    (lambda d: d["jobs"]["weekly_hunt"].update(keep_reviews_by=["claude-opus-9"]), "keep_reviews_by: must be a list of"),
    (lambda d: d["jobs"].update(weekly_hunt={"mix": "finder", "effort": "low"}), "no mix 'finder' under mixes"),
])
def test_a_bad_mix_or_job_is_refused_by_name(tmp_path: Path, edit, names: str) -> None:
    doc = yaml.safe_load(model_registry.PATH.read_text(encoding="utf-8"))
    doc["jobs"]["weekly_hunt"] = {"model": O56, "effort": "medium"}
    edit(doc)
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(model_registry.ModelsError) as err:
        load(path)
    assert names in str(err.value)


def test_a_mix_is_checked_against_what_its_job_can_call(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    doc = yaml.safe_load(model_registry.PATH.read_text(encoding="utf-8"))
    doc["jobs"]["weekly_hunt"] = {"mix": "finders", "effort": "medium"}
    path = tmp_path / "models.yaml"

    def tried(doc: dict, *providers: str) -> model_registry.Registry:
        path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        monkeypatch.setitem(model_registry.JOB_SPECS, "weekly_hunt", model_registry.JobSpec(providers))
        return load(path)

    assert tried(doc, "anthropic", "xai", "gemini").jobs["weekly_hunt"].mix == FINDERS
    with pytest.raises(model_registry.ModelsError, match="can't run 'gemini-4-neon'"):
        tried(doc, "anthropic", "xai")
    doc["mixes"]["finders"]["arms"] = [{"model": GROK, "share_pct": 50}, {"model": NEON, "share_pct": 50}]
    with pytest.raises(model_registry.ModelsError, match="needs a Claude model for the repos"):
        tried(doc, "anthropic", "xai", "gemini")


def test_the_cli_shows_where_each_unit_falls_and_why(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                     capsys: pytest.CaptureFixture[str]) -> None:
    from types import SimpleNamespace

    from auditor import model_scope, repo_resolver

    (tmp_path / "a.py").write_text("".join(f"def f{i}():\n    return {i}\n\n\n" for i in range(30)), encoding="utf-8")
    monkeypatch.setattr(cli, "load_ecosystem_config", lambda: SimpleNamespace(repos=[SimpleNamespace(name="r")]))
    monkeypatch.setattr(repo_resolver, "resolve_scan_root", lambda repo: tmp_path)
    monkeypatch.setattr(model_scope, "opted_in", lambda repo, **_: False)
    def run(*a: str) -> None:
        cli._run_mix(cli._build_parser().parse_args(["mix", *a]))

    run("assign", "finders", "r", "a.py")
    out = capsys.readouterr().out
    assert "'s band, " in out and "has not opted in to outside models" in out and "gemini-helium's band, 75 to 90" in out
    assert not any(line.endswith((GROK, NEON, HELIUM)) for line in out.splitlines() if not line.startswith(" "))
    run("show")
    assert "batch_review: mix finders, medium effort (config/models.yaml: jobs.batch_review)" in capsys.readouterr().out
    for bad in (("assign", "nope", "r", "a.py"), ("assign", "finders", "x", "a.py"), ("assign", "finders", "r", "../x")):
        with pytest.raises(SystemExit, match="ai-audit mix assign: no "):
            run(*bad)


def test_a_model_that_is_out_hands_over_by_the_others_shares_and_by_the_hash_alone() -> None:
    mix = model_registry.REGISTRY.jobs["batch_review"].mix
    keys = [f"u{i}" for i in range(20000)]
    out = {"grok-4.7", "claude-sonnet-5-6"}
    got = [job_models.delegate(mix, k, lambda m: m not in out) for k in keys]
    shares = {a.model: a.share_pct for a in mix.arms if a.model not in out}
    for m, share in shares.items():
        assert got.count(m) / len(keys) == pytest.approx(share / sum(shares.values()), abs=0.015), m
    assert set(got) == set(shares)
    assert got == [job_models.delegate(mix, k, lambda m: m not in out) for k in keys]
    # its own hash: the units of one model don't all go the way their first deal points
    first = [job_models.deal(mix, k).point for k in keys]
    opus = [p for p, m in zip(first, got, strict=True) if m == "claude-opus-5-5"]
    assert min(opus) < 5 and max(opus) > 95
    assert job_models.delegate(mix, "u1", lambda m: False) is None


def test_turns_stay_even_with_closed_repos_whatever_the_run_ids() -> None:
    """A closed repo dealt last could find every Claude model a turn ahead already."""
    mix = model_registry.REGISTRY.jobs["weekly_hunt"].mix

    def shut(m: str) -> str:
        return "" if m.startswith("claude") else "not_opted_in"

    for seed in range(300):
        turns: Counter[str] = Counter()
        for week in range(7):
            closed = {(seed + week * 5 + j) % 6 for j in range(seed % 3 + 1)}
            keys = [(f"{seed}:{week}:{i}", shut if i in closed else lambda m: "") for i in range(6)]
            dealt = job_models.deal_in_turn(mix, keys, turns)
            assert all(dealt[i].model.startswith("claude") for i in closed)  # the answer is in the tasks' order
            turns.update(d.model for d in dealt)
            assert max(turns[m] for m in mix.models) - min(turns[m] for m in mix.models) <= 1, (seed, week, turns)
