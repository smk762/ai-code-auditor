"""Model-based test of the merge and tag autonomy decision (#527): hypothesis runs random sequences of policy edits
(the ceiling, overrides, a broken or refused ``autonomy.yaml``), earned ranks, suspensions, merge and tag grants
(added, revoked, left to expire as time passes) and asks, against a small model of what each answer should be.

The model keeps its own copy of the rules, not the code's constants. After every ask it checks:
- ``decide_pr``'s rank is the model's: a suspension wins, then per tier an override, else the earned rank held to
  the ceiling, the lowest over every tier present, then a sensitive or merge-policy change held below ``merge``
- the rank never exceeds the config ceiling, nor the earned (or pinned) rank of any tier present
- no sensitive change (path, security or sensitive class, deletion word in the PR or pack title, security word in
  a pack title) or merge-policy path reaches ``merge`` or the merge route's ``would_merge``; a workflow file never
  reaches ``would_merge`` (the merge App can't push workflows; ``decide_pr`` itself may still answer ``merge``)
- the merge route would merge only where the model says: ``merge`` earned, or ``pr`` lifted by a live grant
  covering the agent, repo and every tier present, never past a pin; a revoked or expired grant stops it at once
- a config that can't be read or is refused answers nothing: decide raises, the route and the tag route refuse
- a tag needs a live person's grant covering the repo at that level or above; without one the forge isn't touched

Two gaps the model found are pinned by the examples at the end: a missing policy file now fails closed, and a tag
grant's dates are checked by the same window as a merge grant's (``merge_grants.in_window``).
"""
from __future__ import annotations

import json
import shutil
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from hypothesis import event, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
    run_state_machine_as_test,
)

from auditor import (
    autonomy,
    merge_grants,
    merge_trust,
    repo_readiness,
    server_merge,
    server_tag,
    suspension,
    tag_grants,
)
from auditor.agent_pack import write_pack
from tests.test_agent_pack import _mk_pack

# The model's own copy of the rules.
RANKS = ("report", "pr", "merge")
TIERS = ("LOW", "MEDIUM", "HIGH")
LEVELS = ("nightly", "rc", "release")
A, B, ANY = "claude-code:claude-opus-5.5", "cursor", "*"
REPO, OTHER = "demo", "other"
GRANT_DAYS, CLOCK_SKEW = 30, timedelta(minutes=5)
HEAD = "a" * 40
REASON = "merge on green for the model test, said the owner"


@dataclass(frozen=True)
class Change:
    paths: tuple[str, ...]
    title: str = "Fix the parser"
    cls: str = "style"
    pack_title: str = "Tidy the parser"
    sensitive: bool = False  # a person signs it off at every rank
    policy: bool = False     # changes the rules that gate the merge
    workflow: bool = False   # the merge App can't merge it


CHANGES = {
    "clean": Change(("app/x.py",)),
    "auth_path": Change(("app/auth.py",), sensitive=True),
    "migration": Change(("db/migrations/0001_init.py",), sensitive=True),
    "billing": Change(("app/billing.py",), sensitive=True),
    "security_class": Change(("app/x.py",), cls="injection", sensitive=True),
    "config_class": Change(("app/x.py",), cls="deploy", sensitive=True),  # listed in the model's config below
    "deletion_title": Change(("app/x.py",), title="Delete stale rows", sensitive=True),
    "deletion_pack_title": Change(("app/x.py",), pack_title="Purge the old cache", sensitive=True),
    "security_pack_title": Change(("app/x.py",), pack_title="Escape the login form", sensitive=True),
    "policy": Change(("auditor/autonomy.py",), policy=True),
    "workflow": Change((".github/workflows/ci.yml",), workflow=True),
}
# The sensitive section the model writes: its own lists, which the kinds above are classified by.
SENSITIVE = {"classes": ["deploy"], "paths": ["*auth*", "*migrations/*", "*billing*"],
             "title_patterns": [r"\b(delet\w*|purg\w*|drop|truncate|wip(e|es|ed|ing))\b"]}
BROKEN = {"yaml": "ceiling: [pr\n", "not_a_mapping": "- pr\n", "bad_rank": "ceiling: everything\n",
          "floor_above_ceiling": "floor: merge\ndefault: merge\nceiling: pr\n",
          # an override above the ceiling is a bad config, never one read as capped
          "pin_above_ceiling": "ceiling: pr\noverrides: [{rank: merge, reason: a pin above the ceiling}]\n"}

agents = st.sampled_from((A, B))
# merge first, report once in five: hypothesis favours a list's first entry, and sequences must often reach the
# ranks the rules guard
high_ranks = st.sampled_from(("merge", "pr", "merge", "pr", "report"))
grant_agents = st.sampled_from((A, B, ANY))
GRANT_TIERS = ("LOW", "", "MEDIUM", "HIGH")  # "": no tier ceiling
override = st.tuples(st.sampled_from((A, B, ANY)), st.sampled_from((*TIERS, ANY)), st.sampled_from((REPO, OTHER, ANY)),
                     high_ranks)


def _low(*rs: str) -> str:
    return min(rs, key=RANKS.index)


class Forge:
    """GitHub as the tag route sees it: every read fails, and every access is counted."""

    def __init__(self) -> None:
        self.touched: list[str] = []

    def __getattr__(self, name: str):
        self.touched.append(name)

        def call(*a, **k):
            raise RuntimeError("the model's forge answers nothing")
        return call


class AutonomyModel(RuleBasedStateMachine):
    merge_ids = Bundle("merge_grants")
    tag_ids = Bundle("tag_grants")
    mp: pytest.MonkeyPatch
    cfg_root: Path

    def __init__(self) -> None:
        super().__init__()
        self.out = Path(tempfile.mkdtemp(prefix="autonomy-model-"))
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.ceiling, self.overrides, self.cfg = "pr", {}, "ok"  # cfg: ok, broken or refused
        self.earned: dict[tuple[str, str], str] = {}
        self.suspended: set[tuple[str, str, str]] = set()  # (agent, repo, class)
        self.mgrants: dict[str, dict] = {}
        self.tgrants: dict[str, dict] = {}
        self.asks = 0

    def teardown(self) -> None:
        shutil.rmtree(self.out, ignore_errors=True)

    # ── the policy ───────────────────────────────────────────────────────────

    @initialize(ceiling=high_ranks, pins=st.lists(override, max_size=2),
                earned=st.fixed_dictionaries({(a, t): high_ranks for a in (A, B) for t in TIERS}),
                grants=st.lists(st.tuples(grant_agents, st.sampled_from(GRANT_TIERS)), max_size=2))
    def start(self, ceiling: str, pins: list[tuple[str, str, str, str]], earned: dict[tuple[str, str], str],
              grants: list[tuple[str, str]]) -> None:
        """A policy, a record and grants to start from, so short sequences reach merge as often as long ones."""
        self.write_config(ceiling, pins)
        for (agent, tier), rank in earned.items():
            self.earn(agent, {tier}, rank)
        for agent, tier in grants:
            self.grant_merge(agent, REPO, tier, GRANT_DAYS, timedelta(0))

    @rule(ceiling=high_ranks, pins=st.lists(override, max_size=2))
    def write_config(self, ceiling: str, pins: list[tuple[str, str, str, str]]) -> None:
        default = _low("pr", ceiling)
        overrides = {(a, t, r): _low(rk, ceiling) for a, t, r, rk in pins}
        doc = {"default": default, "floor": "report", "ceiling": ceiling, "sensitive": SENSITIVE,
               "overrides": [{"agent": a, "tier": t, "repo": r, "rank": rk, "reason": "a pin the model set"}
                             for (a, t, r), rk in overrides.items()]}
        (self.cfg_root / "autonomy.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
        self.mp.setenv(autonomy.CONFIG_ENV, str(self.cfg_root / "autonomy.yaml"))
        self.cfg, self.ceiling, self.overrides = "ok", ceiling, overrides

    @rule(kind=st.sampled_from((*sorted(BROKEN), "elsewhere")))
    def break_config(self, kind: str) -> None:
        if kind == "elsewhere":  # the variable names a file outside the allowed root
            self.mp.setenv(autonomy.CONFIG_ENV, str(self.out / "autonomy.yaml"))
            self.cfg = "refused"
            return
        (self.cfg_root / "autonomy.yaml").write_text(BROKEN[kind], encoding="utf-8")
        if self.cfg != "refused":  # a refused path is never opened, broken or not
            self.cfg = "broken"

    @rule(agent=agents, tiers=st.sets(st.sampled_from(TIERS), min_size=1), rank=high_ranks)
    def earn(self, agent: str, tiers: set[str], rank: str) -> None:
        self.earned.update({(agent, t): rank for t in tiers})
        units = {autonomy.unit_key(a, t): {"rank": r, "reason": "the model's record"}
                 for (a, t), r in self.earned.items()}
        (self.out / autonomy.STATE_NAME).write_text(json.dumps({"units": units}), encoding="utf-8")

    @rule(agent=agents, repo=st.sampled_from((OTHER, REPO)),
          cls=st.sampled_from(("deploy", "injection", "style", ANY)))
    def suspend(self, agent: str, repo: str, cls: str) -> None:
        suspension.suspend(reason="the model suspends this scope", repo=repo, finding_class=cls, agent=agent,
                           output_dir=self.out)
        self.suspended.add((agent, repo, cls))

    def _suspended(self, agent: str, ch: Change) -> bool:
        return any((agent, REPO, c) in self.suspended for c in (ch.cls, ANY))

    @rule(hours=st.sampled_from((1, 72, 24 * 10)))
    def time_passes(self, hours: int) -> None:
        self.now += timedelta(hours=hours)

    # ── grants ───────────────────────────────────────────────────────────────

    @rule(target=merge_ids, agent=grant_agents, repo=st.sampled_from((OTHER, REPO)),
          tier=st.sampled_from(GRANT_TIERS), days=st.integers(1, GRANT_DAYS),
          ahead=st.sampled_from((timedelta(0), timedelta(days=2), timedelta(minutes=3))))
    def grant_merge(self, agent: str, repo: str, tier: str, days: int, ahead: timedelta) -> str:
        """*ahead*: the clock of the host that wrote it runs that far ahead of the model's."""
        at = self.now + ahead
        g = merge_grants.add(agent=agent, repos=[repo], reason=REASON, by="owner", expires=at + timedelta(days=days),
                             tier_ceiling=tier, output_dir=self.out, now=at)
        self.mgrants[g["id"]] = {"agent": agent, "repo": repo, "tier": tier or None, "at": at,
                                 "expires": at + timedelta(days=days), "revoked": False}
        return g["id"]

    @rule(target=tag_ids, repo=st.sampled_from((REPO, OTHER)), level=st.sampled_from(LEVELS),
          days=st.integers(1, GRANT_DAYS))
    def grant_tag(self, repo: str, level: str, days: int) -> str:
        g = tag_grants.add(repo=repo, level=level, reason=REASON, by="owner", expires=self.now + timedelta(days=days),
                           output_dir=self.out, now=self.now)
        self.tgrants[g["id"]] = {"repo": repo, "level": level, "at": self.now,
                                 "expires": self.now + timedelta(days=days), "revoked": False}
        return g["id"]

    def _live(self, g: dict) -> bool:
        return (not g["revoked"] and g["at"] <= self.now + CLOCK_SKEW and self.now < g["expires"]
                and g["expires"] - self.now <= timedelta(days=GRANT_DAYS)
                and g["expires"] - g["at"] <= timedelta(days=GRANT_DAYS))

    @rule(gid=merge_ids)
    def revoke_merge(self, gid: str) -> None:
        self._revoke(merge_grants, self.mgrants[gid], gid)

    @rule(gid=tag_ids)
    def revoke_tag(self, gid: str) -> None:
        self._revoke(tag_grants, self.tgrants[gid], gid)

    def _revocable(self, g: dict) -> bool:
        # Wider than live: a grant dated ahead of the clock will go live, so a person can end it now.
        return not g["revoked"] and self.now < g["expires"]

    def _revoke(self, store, g: dict, gid: str) -> None:
        if self._revocable(g):
            store.revoke(gid, reason="the work is done, no more of these", by="owner", output_dir=self.out,
                         now=self.now)
            g["revoked"] = True
        else:  # revoked or expired already: nothing to end
            with pytest.raises(merge_grants.GrantError):
                store.revoke(gid, reason="the work is done, no more of these", by="owner", output_dir=self.out,
                             now=self.now)

    # ── the model's answers ──────────────────────────────────────────────────

    def _pin(self, agent: str, tier: str) -> str | None:
        hits = [(k, rk) for k, rk in self.overrides.items()
                if k[0] in (agent, ANY) and k[1] in (tier, ANY) and k[2] in (REPO, ANY)]
        # the most specific: an exact repo first, then an exact agent, then an exact tier
        best = max(hits, key=lambda h: (h[0][2] != ANY, h[0][0] != ANY, h[0][1] != ANY), default=None)
        return best[1] if best else None

    def _tier_rank(self, agent: str, tier: str) -> str:
        pin = self._pin(agent, tier)
        if pin is not None:
            return pin
        return _low(self.earned.get((agent, tier), _low("pr", self.ceiling)), self.ceiling)

    def _grant_covers(self, agent: str, tier: str) -> bool:
        return any(self._live(g) and g["agent"] in (ANY, agent) and g["repo"] == REPO
                   and (g["tier"] is None or TIERS.index(tier) <= TIERS.index(g["tier"]))
                   for g in self.mgrants.values())

    def _would_merge(self, agent: str, tiers: list[str], ch: Change) -> bool:
        if self.cfg != "ok" or self._suspended(agent, ch) or ch.workflow or ch.sensitive or ch.policy:
            return False
        for t in tiers:
            r = self._tier_rank(agent, t)
            if r == "merge":
                continue
            if r != "pr" or self._pin(agent, t) is not None or not self._grant_covers(agent, t):
                return False
        return True

    def _tag_covered(self, repo: str, level: str) -> bool:
        return any(self._live(g) and g["repo"] == repo and LEVELS.index(g["level"]) >= LEVELS.index(level)
                   for g in self.tgrants.values())

    # ── asking ───────────────────────────────────────────────────────────────

    @rule(agent=agents, tiers=st.lists(st.sampled_from(TIERS), min_size=1, max_size=2, unique=True))
    def ask_merge(self, agent: str, tiers: list[str]) -> None:
        """The agent asks about one PR of every kind of change, its packs in *tiers*, in the same state."""
        event(f"ask with the policy {self.cfg}")
        for kind, ch in CHANGES.items():
            self._ask(agent, kind, ch, tiers)

    @invariant()
    def every_state_answers_by_the_rules(self) -> None:
        """One more PR after every step, turning through the agents, kinds of change and tier sets."""
        i = self.asks
        kinds = sorted(CHANGES)
        self._ask((A, B)[i % 2], kinds[i % len(kinds)], CHANGES[kinds[i % len(kinds)]],
                  [["MEDIUM"], ["LOW", "HIGH"], ["HIGH"]][i % 3])

    def _ask(self, agent: str, kind: str, ch: Change, tiers: list[str]) -> None:
        n = self.asks = self.asks + 1
        diff = "".join(f"diff --git a/{f} b/{f}\n--- a/{f}\n+++ b/{f}\n@@ -1 +1 @@\n-a\n+b{n}\n" for f in ch.paths)
        packs = []
        for i, t in enumerate(tiers):
            pid = f"pack-m{n}-{i}"
            write_pack(_mk_pack(pid, repo=REPO, kind="bug", severity=t, title=ch.pack_title), self.out)
            packs.append({"id": pid, "class": ch.cls})
        assert merge_trust.record(self.out, repo=REPO, patch=diff, agent=agent, base_sha="0" * 16, packs=packs)

        def fetch(repo: str, number: int) -> dict:
            return {"title": ch.title, "draft": False, "head": HEAD, "messages": [], "diff": diff}

        route = server_merge.preview(REPO, n, output_dir=self.out, fetch=fetch, now=self.now)
        if self.cfg != "ok":  # fail closed: no policy, no answer
            with pytest.raises((ValueError, autonomy.ConfigRefused)):
                autonomy.decide_pr(REPO, n, output_dir=self.out, fetch=fetch)
            assert not route["would_merge"], route
            assert ("policy_untracked" if self.cfg == "refused" else "internal_error") in route["codes"], route
            return
        d, _ = autonomy.decide_pr(REPO, n, output_dir=self.out, fetch=fetch)
        per = {t: self._tier_rank(agent, t) for t in tiers}
        want = "report" if self._suspended(agent, ch) else _low(*per.values())
        if want == "merge" and (ch.sensitive or ch.policy):
            want = "pr"
        assert d.rank == want, (kind, tiers, d)
        assert RANKS.index(d.rank) <= RANKS.index(self.ceiling), d
        assert all(RANKS.index(d.rank) <= RANKS.index(r) for r in per.values()), (per, d)
        if ch.sensitive or ch.policy:
            assert d.rank != "merge" and not d.may_merge, (kind, d)
        if not self._suspended(agent, ch):  # a suspension answers before anything is judged
            assert d.sensitive == ch.sensitive, (kind, d)
        assert route["would_merge"] == self._would_merge(agent, tiers, ch), (kind, tiers, route, self.mgrants)
        if route["would_merge"] and route["grant"]:
            assert all(self._live(self.mgrants[g]) for g in route["grant"].split(",")), route
        event(f"{kind}: rank {d.rank}, would_merge {route['would_merge']}, on a grant {bool(route['grant'])}")

    @rule(repo=st.sampled_from((REPO, OTHER)), level=st.sampled_from(LEVELS))
    def ask_tag(self, repo: str, level: str) -> None:
        covered = self.cfg == "ok" and self._tag_covered(repo, level)
        seen = Forge()
        answer = server_tag.decide(repo, level, output_dir=self.out, hub=seen, enforce_hub=seen, now=self.now)
        if self.cfg == "ok":
            assert ("no_grant" in answer["codes"]) == (not self._tag_covered(repo, level)), answer
        if covered:
            g = self.tgrants[answer["grant"]]
            assert self._live(g) and g["repo"] == repo and LEVELS.index(g["level"]) >= LEVELS.index(level)
        else:
            assert not answer["would_tag"] and not answer["grant"], answer
        act = Forge()
        o = server_tag.tag(repo, level, caller="model", output_dir=self.out, hub=act, enforce_hub=act, now=self.now)
        assert not o.tagged, o.as_dict()  # the model's forge never answers: nothing is ever tagged
        if not covered:
            assert act.touched == [], act.touched  # without a grant the forge is never read


def test_no_sequence_of_policy_grant_and_trust_changes_breaks_the_autonomy_rules(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autonomy, "ALLOWED_ROOTS", (tmp_path,))
    monkeypatch.setenv("AI_AUDIT_MERGE_TOKEN", "merge-identity-" + "m" * 30)
    monkeypatch.setenv("GITHUB_TOKEN", "read-token-" + "r" * 30)
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: f"owner/{repo}" if repo == REPO else "")
    monkeypatch.setattr(repo_readiness, "ci_merge_signal",
                        lambda repo, out=None, now=None: repo_readiness.MergeSignal(True, "the model's CI is green"))
    AutonomyModel.mp, AutonomyModel.cfg_root = monkeypatch, tmp_path
    run_state_machine_as_test(AutonomyModel, settings=settings(max_examples=60, stateful_step_count=30,
                                                               deadline=None))


@pytest.mark.parametrize("kind", sorted(k for k, c in CHANGES.items() if k != "config_class"))
def test_the_checked_in_policy_classifies_each_change_as_the_model_does(kind: str) -> None:
    """The model's sensitive lists are its own; the suite's file must say the same of every kind it names."""
    ch = CHANGES[kind]
    cfg = autonomy.load_config(autonomy.suite_file())
    sens = autonomy.sensitive_reason(cfg, [ch.cls], list(ch.paths), ch.title, pack_titles=[ch.pack_title])
    assert bool(sens) == ch.sensitive, (kind, sens)
    assert bool(autonomy.policy_reason(list(ch.paths))) == ch.policy, kind


# ── gaps the model found, now fixed (see the module docstring) ───────────────────────────────────────────────

def test_a_missing_policy_file_never_lets_a_sensitive_change_merge(tmp_path: Path,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autonomy, "ALLOWED_ROOTS", (tmp_path,))
    monkeypatch.setenv(autonomy.CONFIG_ENV, str(tmp_path / "autonomy.yaml"))  # allowed, and not there
    assert autonomy.config_file() == (tmp_path / "autonomy.yaml").resolve()  # allowed: this is the missing-file branch
    with pytest.raises(autonomy.ConfigRefused, match="missing"):
        autonomy.load_config()


def test_a_tag_grant_stamped_ahead_of_the_clock_never_outlives_the_cap(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    ahead = now + timedelta(days=60)
    tag_grants.add(repo=REPO, level="nightly", reason=REASON, by="owner", expires=ahead + timedelta(days=20),
                   output_dir=tmp_path, now=ahead)
    merge_grants.add(agent=A, repos=[REPO], reason=REASON, by="owner", expires=ahead + timedelta(days=20),
                     output_dir=tmp_path, now=ahead)
    assert merge_grants.live(tmp_path, now=now) == []  # the merge grant's clock check holds
    assert tag_grants.live(tmp_path, now=now) == []


def test_a_grant_dated_ahead_of_the_clock_can_be_revoked_before_it_goes_live(tmp_path: Path) -> None:
    """Not live yet is not unrevocable: a grant stamped by a host whose clock runs ahead goes live when the clock
    catches up, so a person must be able to end it now."""
    now = datetime.now(UTC).replace(microsecond=0)
    ahead = now + timedelta(hours=2)
    tg = tag_grants.add(repo=REPO, level="nightly", reason=REASON, by="owner", expires=ahead + timedelta(days=10),
                        output_dir=tmp_path, now=ahead)
    mg = merge_grants.add(agent=A, repos=[REPO], reason=REASON, by="owner", expires=ahead + timedelta(days=10),
                          output_dir=tmp_path, now=ahead)
    assert tag_grants.live(tmp_path, now=now) == [] and merge_grants.live(tmp_path, now=now) == []
    tag_grants.revoke(tg["id"], reason=REASON, by="owner", output_dir=tmp_path, now=now)
    merge_grants.revoke(mg["id"], reason=REASON, by="owner", output_dir=tmp_path, now=now)
    later = ahead + timedelta(minutes=1)
    assert tag_grants.live(tmp_path, now=later) == [] and merge_grants.live(tmp_path, now=later) == []
    with pytest.raises(merge_grants.GrantError):  # revoked once is not revocable again
        merge_grants.revoke(mg["id"], reason=REASON, by="owner", output_dir=tmp_path, now=now)
