"""The server-side tags (#608 task 1): POST /audit/autonomy/tag tags a repo nightly, rc or release only on a person's
live tag grant and when every condition of the level holds on the forge and in the server's records at that moment;
it refuses with a code and a reason otherwise, and never merges. GitHub is faked throughout: no network, no real
tag."""
from __future__ import annotations

import ast
import inspect
import json
import re
import types
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from auditor import (agent_tokens, audit_api, autonomy, merge_app, merge_enforcement, merge_grants, merge_trust,
                     profile, server_merge, server_tag, tag_grants, trust_status)

SHARED = "shared-" + "s" * 30
MERGE_SECRET = "merge-identity-" + "m" * 30
READ_SECRET = "read-token-" + "r" * 30
REAL_LOAD_CONFIG = autonomy.load_config  # the fixture replaces it; the policy-file tests need the real loader
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
DEV_TIP = "d" * 40
AGED = "a" * 40  # what nightly-2026-12-05 tags (4 nights old)
YOUNG = "y" * 40  # what nightly-2026-12-08 tags (1 night old)
MAIN_TIP = "m" * 40
OLD_RC = "0" * 40
REAL_HUB = server_tag.GitHubTagHub  # the fixture swaps the module's for a fake
GREEN = {"statusCheckRollup": {"state": "SUCCESS", "contexts": {"nodes": []}}}
RED = {"statusCheckRollup": {"state": "FAILURE", "contexts": {"nodes": []}}}


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


class FakeTagHub:
    """GitHub as the tag route sees it. ``calls`` names every method called; ``created`` every tag made."""

    def __init__(self) -> None:
        self.branches = {"dev": DEV_TIP, "main": MAIN_TIP}
        # name -> the commit it tags and when it was tagged
        self.refs: dict[str, dict[str, str]] = {
            "v0.3.0": {"commit": OLD_RC, "at": "2026-11-20T10:00:00Z"},
            "nightly-2026-12-05": {"commit": AGED, "at": "2026-12-05T03:00:00Z"},
            "nightly-2026-12-08": {"commit": YOUNG, "at": "2026-12-08T03:00:00Z"},
        }
        self.ci: object = GREEN
        self.commit_prs: dict[str, list[int]] = {MAIN_TIP: [50]}
        self.prs: dict[int, dict] = {50: {"number": 50, "merged": True, "base": "main", "head_ref": "dev",
                                          "head_sha": AGED, "head_repo": "owner/demo", "merge_commit_sha": MAIN_TIP,
                                          "merged_by": "smk762", "merged_by_type": "User"}}
        # when each commit was committed: the release heads (harm_in_release judges from the head's date)
        self.dates: dict[str, str] = {AGED: "2026-12-05T02:00:00Z", DEV_TIP: _iso(NOW - timedelta(hours=1))}
        self.created: list[dict] = []
        self.calls: list[str] = []
        self.create_error: Exception | None = None
        self.broken: set[str] = set()
        self.history: set[tuple[str, str]] = set()  # (head, base): head has base in its history

    def _call(self, name: str) -> None:
        self.calls.append(name)
        if name in self.broken:
            raise urllib.error.URLError("GitHub is down")

    def branch_tip(self, slug: str, branch: str) -> str:
        self._call("branch_tip")
        return self.branches[branch]

    def tags(self, slug: str, prefix: str) -> list[dict[str, str]]:
        self._call("tags")
        return [{"name": n, "sha": n, "type": "tag"} for n in sorted(self.refs) if n.startswith(prefix)]

    def peel(self, slug: str, ref: dict[str, str]) -> dict[str, str]:
        self._call("peel")
        return dict(self.refs[ref["name"]])

    def rollup(self, slug: str, sha: str) -> object:
        self._call("rollup")
        return self.ci

    def commit_date(self, slug: str, sha: str) -> str:
        self._call("commit_date")
        return self.dates.get(sha, "")

    def pulls_for_commit(self, slug: str, sha: str) -> list[int]:
        self._call("pulls_for_commit")
        return list(self.commit_prs.get(sha, []))

    def pull(self, slug: str, number: int) -> dict:
        self._call("pull")
        return dict(self.prs[number])

    def contains(self, slug: str, head: str, base: str) -> bool:
        self._call("contains")
        return head == base or (head, base) in self.history

    def create_tag(self, slug: str, name: str, sha: str, message: str) -> dict[str, str]:
        self._call("create_tag")
        if self.create_error:
            raise self.create_error
        self.created.append({"slug": slug, "name": name, "sha": sha, "message": message})
        self.refs[name] = {"commit": sha, "at": _iso(NOW)}
        return {"ref": f"refs/tags/{name}", "tag_object": "f" * 40}


def _trust(out: Path, prs: list[dict], at: datetime | None = NOW - timedelta(minutes=10),
           prs_at: datetime | None | str = "at") -> None:
    """The trust report the tag route judges harm from, computed *at* (None: a report that doesn't say when) from
    agent PRs listed *prs_at* (by default, when it was computed)."""
    prs_at = at if prs_at == "at" else prs_at
    report = {"by_unit": {"cc/LOW": {"prs": prs}}, **({"generated_at": at.isoformat()} if at else {}),
              **({"prs_fetched_at": prs_at.isoformat()} if isinstance(prs_at, datetime) else {})}
    (out / autonomy.TRUST_REPORT_NAME).write_text(json.dumps(report))


def _pr(n: int, merged_at: str, **kw) -> dict:
    return {"url": f"https://github.com/owner/demo/pull/{n}", "repo": "demo", "number": n, "merged_at": merged_at,
            "reverts": [], "fixes": [], "fix_commits": [], "came_back": [], **kw}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Repo demo with every condition of every level holding: grants are added per test. Each test breaks one
    thing."""
    hub = FakeTagHub()
    w = {"hub": hub, "out": tmp_path, "dev": merge_enforcement.RESTRICTED, "tags": merge_enforcement.RESTRICTED}
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    monkeypatch.setenv("AI_AUDIT_MERGE_TOKEN", MERGE_SECRET)
    monkeypatch.setenv("GITHUB_TOKEN", READ_SECRET)
    monkeypatch.setenv("AI_AUDIT_MERGE_IDENTITY", "audit-merge[bot]")
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: "owner/demo" if repo == "demo" else "")
    w["sources"] = []
    monkeypatch.setattr(server_tag, "GitHubTagHub", lambda cred: w["sources"].append(cred) or hub)
    monkeypatch.setattr(merge_enforcement, "check_repo",
                        lambda name, slug, h: {"status": w["dev"], "detail": f"dev is {w['dev']}"})
    monkeypatch.setattr(merge_enforcement, "check_tags",
                        lambda name, slug, h: {"status": w["tags"], "detail": f"tags are {w['tags']}"})
    w["cfg"] = autonomy.Config(**{**autonomy.load_config().__dict__, "tag_rc_age_nights": 3,
                                  "tag_next_version": {"demo": "0.4.0"}})
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: w["cfg"])
    _trust(tmp_path, [_pr(1, "2026-12-01T10:00:00Z")])
    w["token"] = agent_tokens.add("claude-code:claude-opus-5.5", "work", note="test")
    w["client"] = TestClient(audit_api.app)
    return w


def _grant(w: dict, level: str = "release", **kw) -> dict:
    args = {"repo": "demo", "level": level, "reason": "tagging levels for ai-code-auditor, said the owner",
            "by": "owner", "expires": NOW + timedelta(days=7), "output_dir": w["out"], "now": NOW, **kw}
    return tag_grants.add(**args)


def _tag(w: dict, level: str, repo: str = "demo") -> server_tag.Outcome:
    return server_tag.tag(repo, level, caller="test", output_dir=w["out"], now=NOW)


def _refused(w: dict, level: str, code: str, repo: str = "demo") -> server_tag.Outcome:
    o = _tag(w, level, repo)
    assert not o.tagged and code in o.codes, o.as_dict()
    assert w["hub"].created == [], "a refused call must never create a tag"
    assert "create_tag" not in w["hub"].calls
    return o


# ── each level's tag ─────────────────────────────────────────────────────────

def test_nightly_tags_devs_tip_with_the_utc_date(world) -> None:
    _grant(world, "nightly")
    o = _tag(world, "nightly")
    assert o.tagged, o.as_dict()
    assert world["hub"].created == [{"slug": "owner/demo", "name": "nightly-2026-12-09", "sha": DEV_TIP,
                                     "message": world["hub"].created[0]["message"]}]
    assert world["hub"].created[0]["message"].startswith("demo nightly 2026-12-09\n\n")
    assert world["sources"] == [MERGE_SECRET], "the act uses the server's own credential, never the read token"
    row = json.loads(server_tag.log_path(world["out"]).read_text().splitlines()[-1])
    assert (row["outcome"], row["tag"], row["sha"], row["level"], row["caller"]) == (
        "tagged", "nightly-2026-12-09", DEV_TIP, "nightly", "test")


def test_rc_tags_the_newest_aged_nightly_with_the_next_unused_number(world) -> None:
    _grant(world, "rc")
    o = _tag(world, "rc")
    assert o.tagged and (o.tag, o.sha) == ("v0.4.0-rc.1", AGED), o.as_dict()
    assert o.facts["nightly"] == "nightly-2026-12-05"
    assert world["hub"].created[0]["message"].startswith("demo v0.4.0-rc.1\n\n")
    world["hub"].refs = {k: v for k, v in world["hub"].refs.items() if k != "v0.4.0-rc.1"}
    world["hub"].refs["v0.4.0-rc.1"] = {"commit": OLD_RC, "at": "2026-12-01T03:00:00Z"}
    world["hub"].refs["v0.4.0-rc.2"] = {"commit": "1" * 40, "at": "2026-12-02T03:00:00Z"}
    world["hub"].created.clear()
    o = _tag(world, "rc")
    assert o.tagged and o.tag == "v0.4.0-rc.3", o.as_dict()


def test_release_tags_mains_merge_commit_of_a_person_merged_dev_to_main_pr(world) -> None:
    world["hub"].refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-08T03:00:00Z"}
    _grant(world, "release")
    o = _tag(world, "release")
    assert o.tagged and (o.tag, o.sha) == ("v0.4.0", MAIN_TIP), o.as_dict()
    assert o.facts["pr"] == 50 and o.facts["merged_by"] == "smk762" and o.facts["rc"] == "v0.4.0-rc.1"
    assert world["hub"].created[0]["message"].startswith("demo v0.4.0\n\n"), "as v0.3.0 was made by hand"


def test_a_level_includes_those_below_it_and_never_those_above(world) -> None:
    _grant(world, "rc")
    assert _tag(world, "nightly").tagged
    world["hub"].created.clear()
    world["hub"].calls.clear()
    _refused(world, "release", "no_grant")


# ── refusals, one per code ───────────────────────────────────────────────────

def test_suite_only_in_a_profile(world, monkeypatch) -> None:
    _grant(world, "release")
    monkeypatch.setattr(profile, "active", lambda: types.SimpleNamespace(name="other"))
    _refused(world, "nightly", "suite_only")
    assert world["hub"].calls == []
    assert server_tag.decide("demo", "nightly", output_dir=world["out"], now=NOW)["codes"] == ["suite_only"]


def test_unknown_level(world) -> None:
    _grant(world, "release")
    _refused(world, "weekly", "unknown_level")


@pytest.mark.parametrize("how", ["none", "expired", "revoked", "other_repo"])
def test_no_grant_means_no_tag_and_no_forge_call(world, how: str) -> None:
    if how == "expired":
        _grant(world, now=NOW - timedelta(days=10), expires=NOW - timedelta(days=1))
    elif how == "revoked":
        g = _grant(world)
        tag_grants.revoke(g["id"], reason="the release freeze starts today", by="owner", output_dir=world["out"],
                          now=NOW)
    elif how == "other_repo":
        _grant(world, repo="argus-cortex")
    for level in tag_grants.LEVELS:
        _refused(world, level, "no_grant")
    assert world["hub"].calls == [] and world["sources"] == [], "without a grant nothing is minted or read"


def test_no_credential(world, monkeypatch) -> None:
    _grant(world)
    monkeypatch.delenv("AI_AUDIT_MERGE_TOKEN")
    _refused(world, "nightly", "no_credential")
    assert world["sources"] == [], "the read token is never used to tag"


def test_credential_misconfigured(world, monkeypatch) -> None:
    _grant(world)
    monkeypatch.setenv(merge_app.APP_ID_ENV, "12345")
    _refused(world, "nightly", "credential_misconfigured")


def test_credential_failed_never_falls_back(world, monkeypatch, tmp_path) -> None:
    _grant(world)
    monkeypatch.delenv("AI_AUDIT_MERGE_TOKEN")
    monkeypatch.setenv(merge_app.APP_ID_ENV, "12345")
    monkeypatch.setenv(merge_app.APP_KEY_FILE_ENV, str(tmp_path / "key.pem"))

    class Tokens:
        def token(self, slug: str) -> str:
            raise merge_app.MintError("not_installed")

    monkeypatch.setattr(merge_app, "tokens_for", lambda settings: Tokens())
    _refused(world, "nightly", "credential_failed")
    assert world["sources"] == []


def test_no_github_mirror(world) -> None:
    _grant(world, repo="elsewhere")
    _refused(world, "nightly", "no_github_mirror", repo="elsewhere")


def test_forge_unreadable(world) -> None:
    _grant(world)
    world["hub"].broken.add("branch_tip")
    _refused(world, "nightly", "forge_unreadable")


def test_already_tagged_one_nightly_a_day(world) -> None:
    _grant(world)
    world["hub"].refs["nightly-2026-12-09"] = {"commit": YOUNG, "at": "2026-12-09T03:00:00Z"}
    _refused(world, "nightly", "already_tagged")


def test_already_tagged_a_new_rc_needs_a_commit_no_rc_of_the_version_tags(world) -> None:
    _grant(world)
    world["hub"].refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    _refused(world, "rc", "already_tagged")


def test_already_tagged_one_release(world) -> None:
    _grant(world)
    world["hub"].refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    world["hub"].refs["v0.4.0"] = {"commit": MAIN_TIP, "at": "2026-12-09T03:00:00Z"}
    _refused(world, "release", "already_tagged")


@pytest.mark.parametrize("ci", [RED, None, {"statusCheckRollup": {"state": "PENDING"}}])
def test_ci_not_green(world, ci) -> None:
    _grant(world)
    world["hub"].ci = ci
    _refused(world, "nightly", "ci_not_green")


def test_a_nightly_without_devs_tip_is_refused(world) -> None:
    # pack-ai-code-auditor-fb25eecd2b: an empty tip skipped the CI check and tagged an empty sha
    _grant(world)
    world["hub"].branches["dev"] = ""
    o = _refused(world, "nightly", "forge_unreadable")
    assert not o.sha


@pytest.mark.parametrize("status", [merge_enforcement.OPEN, merge_enforcement.UNKNOWN])
def test_dev_not_restricted(world, status: str) -> None:
    _grant(world)
    world["dev"] = status
    _refused(world, "nightly", "dev_not_restricted")


def test_no_harm_record(world) -> None:
    _grant(world)
    (world["out"] / autonomy.TRUST_REPORT_NAME).unlink()
    _refused(world, "nightly", "no_harm_record")
    _refused(world, "rc", "no_harm_record")


def test_harm_record_stale_refuses_on_a_report_older_than_the_limit(world) -> None:
    """#641: harm judged on a trust report hours old misses a revert since. Older than tag.trust_max_age_hours (1h by
    default), undated or dated ahead: nightly and rc refuse with the reason; a fresh one leaves the answer unchanged."""
    _grant(world)
    world["hub"].refs["v0.4.0-rc.1"] = {"commit": OLD_RC, "at": "2026-12-01T03:00:00Z"}
    fresh = {level: server_tag.decide("demo", level, output_dir=world["out"], now=NOW) for level in ("nightly", "rc")}
    assert all(d["would_tag"] for d in fresh.values()), fresh
    assert fresh["nightly"]["facts"]["trust_age_minutes"] == 10.0
    for at, said in ((NOW - timedelta(hours=5, minutes=48), "5.8h ago"), (None, "doesn't say when"),
                     (NOW + timedelta(hours=2), "ahead of now")):
        _trust(world["out"], [_pr(1, "2026-12-01T10:00:00Z")], at=at)
        for level in ("nightly", "rc"):
            # a preview answers for after the recompute the nightly unit runs first, and says so (#825)
            d = server_tag.decide("demo", level, output_dir=world["out"], now=NOW)
            assert d["would_tag"] and d["codes"] == [] and d["facts"]["harm_record_stale"] is True, d
            note = d["not_checked"]["harm_record_stale"]
            assert said in note and "tag.trust_max_age_hours" in note and "refused until" in note, note
            assert "an admin's command" in note and note in d["text"] and note.endswith("harm since the report")
            assert d["how"].endswith(server_tag.STALE_HOW), d["how"]  # the would_tag is for after the recompute
            rows = {r["level"]: r for r in trust_status.tag_forecast(world["out"], now=NOW)["repos"][0]["levels"]}
            assert rows[level]["not_checked"] == {"harm_record_stale": note}, rows[level]  # the trust page's forecast
        o = _refused(world, "nightly", "harm_record_stale")  # the act refuses, with the same age
        assert said in o.reasons[0] and "tag.trust_max_age_hours" in o.reasons[0] and o.notes == {}, o.reasons
    _trust(world["out"], [_pr(1, "2026-12-01T10:00:00Z")], at=NOW - timedelta(minutes=59))
    fresh_again = server_tag.decide("demo", "nightly", output_dir=world["out"], now=NOW)
    assert "harm_record_stale" not in fresh_again["not_checked"] and "Not checked" not in fresh_again["text"]
    assert server_tag.STALE_HOW not in fresh_again["how"]
    assert server_tag.decide("demo", "nightly", output_dir=world["out"], now=NOW)["would_tag"]
    assert _tag(world, "nightly").tagged


def test_harm_record_stale_a_fresh_report_built_on_an_old_pr_list(world) -> None:
    """#641: a trust build whose GitHub listing failed keeps the cached PR list and still stamps generated_at now;
    the PRs merged (and reverted) since that list are missing from by_unit. The list's own age counts, and a report
    that doesn't say when its list was fetched is refused."""
    _grant(world)
    world["hub"].refs["v0.4.0-rc.1"] = {"commit": OLD_RC, "at": "2026-12-01T03:00:00Z"}
    for prs_at, said in ((NOW - timedelta(hours=7), "agent PR list"), (None, "agent PR list"),
                         (NOW + timedelta(hours=2), "agent PR list")):
        _trust(world["out"], [_pr(1, "2026-12-01T10:00:00Z")], at=NOW - timedelta(minutes=5), prs_at=prs_at)
        for level in ("nightly", "rc"):
            d = server_tag.decide("demo", level, output_dir=world["out"], now=NOW)
            assert d["would_tag"] and said in d["not_checked"]["harm_record_stale"], d  # a preview notes it (#825)
            # these are the longest notes: whole to their last word, not cut at a reason's length
            assert d["not_checked"]["harm_record_stale"].endswith("harm since the report"), d["not_checked"]
        assert said in _refused(world, "nightly", "harm_record_stale").reasons[0]
    _trust(world["out"], [_pr(1, "2026-12-01T10:00:00Z")], at=NOW - timedelta(minutes=5),
           prs_at=NOW - timedelta(minutes=6))
    assert _tag(world, "nightly").tagged


def test_harm_record_stale_follows_the_limit_in_the_merge_policy(world) -> None:
    """The limit is a threshold of the tag gate: it lives in config/autonomy.yaml, a merge-policy path, as does the
    recompute the tags wait on, so neither changes without a person (#825)."""
    from auditor import limits

    _grant(world)
    _trust(world["out"], [_pr(1, "2026-12-01T10:00:00Z")], at=NOW - timedelta(hours=3))
    _refused(world, "nightly", "harm_record_stale")
    world["cfg"] = autonomy.Config(**{**world["cfg"].__dict__, "tag_trust_max_age_hours": 4.0})
    assert _tag(world, "nightly").tagged
    assert "tag.trust_max_age_hours" not in limits.SPEC
    root = Path(__file__).resolve().parents[1]
    assert "trust_max_age_hours" not in (root / "config/limits.yaml").read_text()
    for path in ("config/autonomy.yaml", "auditor/trust_recompute.py", "auditor/server_tag.py"):
        assert autonomy.policy_reason([path]), path


BACK = {"pack": "p1", "kind": "regressed", "source": "link", "at": "2026-12-08T09:00:00Z"}
UNLABELLED = {"sha": "9" * 40, "at": "2026-12-08T10:00:00Z"}


def test_harm_open_a_recent_revert_or_a_harmful_fix_forward(world) -> None:
    _grant(world)
    rev = "e" * 40
    world["hub"].dates[rev] = "2026-12-08T09:00:00Z"
    _trust(world["out"], [_pr(1, "2026-12-01T10:00:00Z", reverts=[rev])])
    o = _refused(world, "nightly", "harm_open")
    assert "reverted" in o.reasons[-1] and "confirmed" in o.reasons[-1]
    world["hub"].dates.pop(rev)  # a revert whose time can't be read counts as recent
    _refused(world, "nightly", "harm_open")
    world["hub"].dates[rev] = "2026-11-01T09:00:00Z"  # outside the aging period: no longer open
    assert _tag(world, "nightly").tagged


def test_harm_open_a_fix_forward_a_person_labelled_harmful(world) -> None:
    from auditor import harm_labels

    _grant(world)
    pr = _pr(2, "2026-12-01T10:00:00Z", fix_commits=[UNLABELLED])
    _trust(world["out"], [pr])
    harm_labels.add(harm_labels.candidate_id(pr["url"], UNLABELLED["sha"]), "harmful", by="owner",
                    output_dir=world["out"])
    o = _refused(world, "nightly", "harm_open")
    assert "confirmed" in o.reasons[-1]


@pytest.mark.parametrize("kind", ["came_back", "unlabelled"])
def test_harm_open_a_came_back_pack_or_an_unlabelled_fix_forward_is_shown_and_never_blocks(world, kind: str) -> None:
    _grant(world)
    harm = {"came_back": [BACK]} if kind == "came_back" else {"fix_commits": [UNLABELLED]}
    _trust(world["out"], [_pr(1, "2026-12-01T10:00:00Z", **harm), _pr(2, "2026-12-02T10:00:00Z", **harm)])
    d = server_tag.decide("demo", "nightly", output_dir=world["out"], now=NOW)
    assert d["would_tag"], d
    assert d["facts"]["harm"][kind] == 2 and d["facts"]["harm"]["blocking_kinds"] == ["revert", "harmful"]
    words = {"came_back": "2 pack(s) that came back", "unlabelled": "2 fix-forward(s) waiting for a person's harm label"}
    where = {"came_back": "/ui/trust/gates#recur", "unlabelled": "/ui/harm-labels"}
    assert words[kind] in d["text"] and "Not blocking" in d["text"] and where[kind] in d["text"], d["text"]
    assert "pull/1" not in d["text"], "a count and where to look, not every event"
    o = _tag(world, "nightly")
    assert o.tagged and o.facts["harm"][kind] == 2


def test_a_pr_row_with_no_url_or_number_keeps_its_own_harm_events(world) -> None:
    """A trust report row naming neither a PR url nor a number has no identity to dedup on: two such rows must not
    share the one key "None" (the second's reverts would be silently dropped), and the events must name the row
    rather than report a `pr` of None."""
    _grant(world, "nightly")
    rev = "e" * 40
    world["hub"].dates[rev] = "2026-12-08T09:00:00Z"
    rows = [{"repo": "demo", "url": None, "number": None, "merged_at": "2026-12-01T10:00:00Z", "reverts": [rev]},
            {"repo": "demo", "url": "", "number": None, "merged_at": "2026-12-02T10:00:00Z", "reverts": [rev]}]
    _trust(world["out"], rows)
    o = _refused(world, "nightly", "harm_open")
    assert "2 confirmed harm event(s)" in o.reasons[-1], o.reasons
    assert "None:" not in o.reasons[-1], o.reasons
    events = server_tag.harm_events("demo", world["out"], world["cfg"], lambda sha: "2026-12-08T09:00:00Z")
    assert [e["merged_at"] for e in events] == ["2026-12-01T10:00:00Z", "2026-12-02T10:00:00Z"], events
    assert all(e["pr"] and "none" not in str(e["pr"]).lower() for e in events), events
    assert len({e["pr"] for e in events}) == 2, events


def test_every_harm_where_path_is_a_current_web_page() -> None:
    """Every /ui/... path and #fragment in HARM_WHERE names a current page in web/routes.mjs and an anchor on it (#1072)."""
    web = Path(__file__).resolve().parents[1] / "web"
    if not web.is_dir():
        pytest.skip("web/ not present")
    routes = (web / "routes.mjs").read_text(encoding="utf-8")
    static = set(re.findall(r'"(/[^"]*)"', routes.split("export const STATIC = [")[1].split("]")[0]))
    assert len(static) > 20
    assert set(server_tag.HARM_WHERE) == set(server_tag.SHOWN_HARM)
    for key, text in server_tag.HARM_WHERE.items():
        paths = re.findall(r"/ui/[^\s),;\"']+", text)
        assert paths, f"HARM_WHERE[{key!r}] names no /ui/... path: {text!r}"
        for full in paths:
            page, _, frag = full.partition("#")
            assert page in static, f"HARM_WHERE[{key!r}] points at {full!r}, not a current page in web/routes.mjs"
            if frag:
                page_dir = web / "src" / "app" / page.lstrip("/")
                assert page_dir.is_dir(), f"HARM_WHERE[{key!r}] points at {full!r}, but {page_dir} is missing"
                sources = "\n".join(p.read_text(encoding="utf-8") for p in sorted(page_dir.rglob("*.tsx")))
                assert f'id="{frag}"' in sources or f"id='{frag}'" in sources, (
                    f"HARM_WHERE[{key!r}] anchor #{frag} not found in {page_dir}"
                )


def test_with_no_harm_the_answer_says_nothing_of_it(world) -> None:
    _grant(world)
    d = server_tag.decide("demo", "nightly", output_dir=world["out"], now=NOW)
    assert d["would_tag"] and "Not blocking" not in d["text"] and d["facts"]["harm"]["note"] == ""


def test_no_next_version(world) -> None:
    _grant(world)
    world["cfg"] = autonomy.Config(**{**world["cfg"].__dict__, "tag_next_version": {}})
    _refused(world, "rc", "no_next_version")
    _refused(world, "release", "no_next_version")


def test_version_not_next(world) -> None:
    _grant(world)
    world["hub"].refs["v0.5.0"] = {"commit": OLD_RC, "at": "2026-12-01T03:00:00Z"}
    _refused(world, "rc", "version_not_next")
    _refused(world, "release", "version_not_next")


def test_no_aged_nightly(world) -> None:
    _grant(world)
    del world["hub"].refs["nightly-2026-12-05"]
    assert "nightly-2026-12-08" in world["hub"].refs  # one night old: there is a nightly, and it is too young
    _refused(world, "rc", "no_aged_nightly")


@pytest.mark.parametrize("kind", ["harmful", "revert"])
def test_harm_in_nightly_found_after_it_on_a_pr_it_holds(world, kind: str) -> None:
    from auditor import harm_labels

    _grant(world)
    rev, fix = "e" * 40, {"sha": "9" * 40, "at": "2026-12-07T09:00:00Z"}
    world["hub"].dates[rev] = "2026-12-07T09:00:00Z"
    harm = {"fix_commits": [fix]} if kind == "harmful" else {"reverts": [rev]}
    if kind == "harmful":
        _trust(world["out"], [_pr(1, "2026-12-04T10:00:00Z", **harm)])
        harm_labels.add(harm_labels.candidate_id(_pr(1, "")["url"], fix["sha"]), "harmful", by="owner",
                        output_dir=world["out"])
    _trust(world["out"], [_pr(1, "2026-12-04T10:00:00Z", **harm)])
    _refused(world, "rc", "harm_in_nightly")
    _trust(world["out"], [_pr(1, "", **harm)])  # a merge time that can't be read counts as in the nightly
    _refused(world, "rc", "harm_in_nightly")
    # merged after the nightly: not in it
    _trust(world["out"], [_pr(1, "2026-12-06T10:00:00Z", **harm)])
    assert _tag(world, "rc").tagged


@pytest.mark.parametrize("kind", ["came_back", "unlabelled"])
def test_harm_in_nightly_shows_a_came_back_pack_or_an_unlabelled_fix_forward_and_tags(world, kind: str) -> None:
    _grant(world)
    harm = ({"came_back": [{**BACK, "at": "2026-12-07T09:00:00Z"}]} if kind == "came_back"
            else {"fix_commits": [{**UNLABELLED, "at": "2026-12-07T09:00:00Z"}]})
    _trust(world["out"], [_pr(1, "2026-12-04T10:00:00Z", **harm)])
    d = server_tag.decide("demo", "rc", output_dir=world["out"], now=NOW)
    assert d["would_tag"] and d["facts"]["harm"][kind] == 1 and "Not blocking" in d["text"], d
    assert _tag(world, "rc").tagged


@pytest.mark.parametrize("breaks", ["no_pr", "not_merged", "base_dev", "head_not_dev", "other_merge_commit",
                                    "fork_head", "deleted_fork_head"])
def test_main_not_release_merge(world, breaks: str) -> None:
    world["hub"].refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    _grant(world)
    pr = world["hub"].prs[50]
    if breaks == "no_pr":
        world["hub"].commit_prs = {}
    elif breaks == "not_merged":
        pr["merged"] = False
    elif breaks == "base_dev":
        pr["base"] = "dev"
    elif breaks == "head_not_dev":
        pr["head_ref"] = "feat/x"
    elif breaks == "other_merge_commit":
        pr["merge_commit_sha"] = "7" * 40
    elif breaks == "fork_head":
        pr["head_repo"] = "someone/demo"
    else:
        pr["head_repo"] = ""  # what GitHubTagHub.pull reads when GitHub answers head.repo null
    _refused(world, "release", "main_not_release_merge")


@pytest.mark.parametrize("who,kind", [("audit-merge[bot]", "Bot"), ("other-app[bot]", "Bot"), ("", "")])
def test_merged_by_server_or_unnamed(world, who: str, kind: str) -> None:
    world["hub"].refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    _grant(world)
    world["hub"].prs[50].update(merged_by=who, merged_by_type=kind)
    _refused(world, "release", "merged_by_server")


def test_head_not_rc(world) -> None:
    _grant(world)
    world["hub"].refs["v0.4.0-rc.1"] = {"commit": YOUNG, "at": "2026-12-06T03:00:00Z"}
    _refused(world, "release", "head_not_rc")
    world["hub"].refs["v0.3.0-rc.1"] = {"commit": AGED, "at": "2026-11-06T03:00:00Z"}  # another version's rc
    _refused(world, "release", "head_not_rc")


def test_a_head_past_its_rc_releases_and_names_the_rc(world) -> None:
    """dev keeps merging while an rc ages: a release PR whose head contains an rc of the version releases it."""
    _grant(world)
    hub = world["hub"]
    hub.prs[50]["head_sha"] = DEV_TIP
    hub.refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    _refused(world, "release", "head_not_rc")  # the head doesn't contain it
    hub.history.add((DEV_TIP, AGED))
    o = _tag(world, "release")
    assert o.tagged and o.tag == "v0.4.0" and o.sha == MAIN_TIP, o.as_dict()
    assert o.facts["rc"] == "v0.4.0-rc.1" and o.facts["past_rc"] is True
    assert hub.created[0]["name"] == "v0.4.0"


def test_the_newest_contained_rc_is_named_and_another_versions_rc_never_counts(world) -> None:
    _grant(world)
    hub = world["hub"]
    hub.prs[50]["head_sha"] = DEV_TIP
    # newer than both v0.4.0 candidates and contained in the head: a picker that ignored the version
    # and took the newest contained rc by timestamp would name this, and must not
    hub.refs["v0.3.0-rc.9"] = {"commit": OLD_RC, "at": "2026-12-10T03:00:00Z"}
    hub.history.add((DEV_TIP, OLD_RC))
    _refused(world, "release", "head_not_rc")
    hub.refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    hub.refs["v0.4.0-rc.2"] = {"commit": YOUNG, "at": "2026-12-09T03:00:00Z"}
    hub.history |= {(DEV_TIP, OLD_RC), (DEV_TIP, AGED), (DEV_TIP, YOUNG)}
    o = _tag(world, "release")
    assert o.tagged and o.facts["rc"] == "v0.4.0-rc.2", o.as_dict()


@pytest.mark.parametrize("kind", ["harmful", "revert"])
def test_harm_in_release_found_after_the_head_on_a_pr_it_holds(world, kind: str) -> None:
    """A head past its rc holds PRs no rc judged: confirmed harm found after the head on one it holds refuses."""
    from auditor import harm_labels

    _grant(world)
    hub = world["hub"]
    hub.prs[50]["head_sha"] = DEV_TIP  # committed NOW - 1h, past rc.1 (AGED)
    hub.refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    hub.history.add((DEV_TIP, AGED))
    rev, fix = "e" * 40, {"sha": "9" * 40, "at": _iso(NOW - timedelta(minutes=30))}
    hub.dates[rev] = _iso(NOW - timedelta(minutes=30))
    harm = {"fix_commits": [fix]} if kind == "harmful" else {"reverts": [rev]}
    after_rc = _iso(NOW - timedelta(days=2))  # merged after the rc's nightly, before the head
    _trust(world["out"], [_pr(1, after_rc, **harm)])
    if kind == "harmful":
        harm_labels.add(harm_labels.candidate_id(_pr(1, "")["url"], fix["sha"]), "harmful", by="owner",
                        output_dir=world["out"])
    o = _refused(world, "release", "harm_in_release")
    assert "confirmed" in o.reasons[-1] and DEV_TIP[:12] in o.reasons[-1]
    _trust(world["out"], [_pr(1, "", **harm)])  # a merge time that can't be read counts as in the head
    _refused(world, "release", "harm_in_release")
    # the head is that PR's own merge commit, dated a second before GitHub's merged_at: it is in the release
    _trust(world["out"], [_pr(1, _iso(NOW - timedelta(hours=1) + timedelta(seconds=1)), **harm)])
    _refused(world, "release", "harm_in_release")
    # merged after the head: not in the release
    _trust(world["out"], [_pr(1, _iso(NOW - timedelta(minutes=45)), **harm)])
    assert _tag(world, "release").tagged


def test_harm_found_before_the_head_is_in_it_already(world) -> None:
    """A revert committed before the release head is in the release: the harm it undid doesn't ship."""
    _grant(world)
    hub = world["hub"]
    hub.prs[50]["head_sha"] = DEV_TIP
    hub.refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    hub.history.add((DEV_TIP, AGED))
    rev = "e" * 40
    hub.dates[rev] = _iso(NOW - timedelta(hours=5))
    hub.history.add((DEV_TIP, rev))
    _trust(world["out"], [_pr(1, _iso(NOW - timedelta(days=2)), reverts=[rev])])
    assert _tag(world, "release").tagged
    # a clock that ran ahead, or a date that can't be read: the head holds the revert, so it is in the release
    for date in (_iso(NOW - timedelta(minutes=10)), ""):
        del hub.refs["v0.4.0"]
        hub.dates[rev] = date
        assert _tag(world, "release").tagged, date


def test_harm_dated_before_the_head_but_not_in_it_refuses_the_release(world) -> None:
    """A merge keeps its branch's commit dates: a revert made before the head but merged after it isn't in the
    release, so the harm it undoes ships. Whether the head holds it decides, not its date."""
    _grant(world)
    hub = world["hub"]
    hub.prs[50]["head_sha"] = DEV_TIP
    hub.refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    hub.history.add((DEV_TIP, AGED))
    rev = "e" * 40
    hub.dates[rev] = _iso(NOW - timedelta(hours=5))  # made before the head, merged into dev after it
    _trust(world["out"], [_pr(1, _iso(NOW - timedelta(days=2)), reverts=[rev])])
    o = _refused(world, "release", "harm_in_release")
    assert DEV_TIP[:12] in o.reasons[-1]
    hub.broken.add("contains")
    _refused(world, "release", "forge_unreadable")


def test_a_head_past_its_rc_needs_green_ci_on_the_head(world) -> None:
    """A head past its rc holds commits no nightly read CI on: the head's own CI must be green."""
    _grant(world)
    hub = world["hub"]
    hub.prs[50]["head_sha"] = DEV_TIP
    hub.refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    hub.history.add((DEV_TIP, AGED))
    hub.ci = RED
    _refused(world, "release", "ci_not_green")
    hub.broken.add("rollup")
    _refused(world, "release", "ci_not_green")
    hub.broken.discard("rollup")
    hub.ci = GREEN
    assert _tag(world, "release").tagged


def test_the_release_harm_check_needs_the_heads_date_and_a_fresh_trust_report(world) -> None:
    _grant(world)
    hub = world["hub"]
    hub.prs[50]["head_sha"] = DEV_TIP
    hub.refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    hub.history.add((DEV_TIP, AGED))
    hub.dates[DEV_TIP] = ""
    _refused(world, "release", "forge_unreadable")
    hub.dates[DEV_TIP] = _iso(NOW - timedelta(hours=1))
    _trust(world["out"], [_pr(1, "2026-12-01T10:00:00Z")], at=NOW - timedelta(hours=3))
    _refused(world, "release", "harm_record_stale")
    (world["out"] / autonomy.TRUST_REPORT_NAME).unlink()
    _refused(world, "release", "no_harm_record")


def test_an_unreadable_compare_refuses_the_release(world) -> None:
    _grant(world)
    hub = world["hub"]
    hub.prs[50]["head_sha"] = DEV_TIP
    hub.refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    hub.history.add((DEV_TIP, AGED))
    hub.broken.add("contains")
    _refused(world, "release", "forge_unreadable")


def test_tag_refused(world) -> None:
    _grant(world)
    world["hub"].create_error = urllib.error.HTTPError("u", 422, "Reference already exists", {}, None)
    o = _tag(world, "nightly")
    assert not o.tagged and o.codes == ["tag_refused"] and o.outcome == "refused"


def test_tag_error_is_recorded_as_error(world) -> None:
    _grant(world)
    world["hub"].create_error = TimeoutError("read timed out")
    o = _tag(world, "nightly")
    assert o.outcome == "error" and o.codes == ["tag_error"]
    assert json.loads(server_tag.log_path(world["out"]).read_text().splitlines()[-1])["outcome"] == "error"


def test_a_server_error_on_the_tag_call_is_error_not_a_refusal(world) -> None:
    _grant(world)
    world["hub"].create_error = urllib.error.HTTPError("u", 502, "Bad Gateway", {}, None)
    o = _tag(world, "nightly")
    assert o.outcome == "error" and o.codes == ["tag_error"]


def test_unreadable_harm_labels_refuse_the_tag(world, monkeypatch) -> None:
    """An existing label file that can't be read would read every harmful label as none: no tag."""
    from auditor import harm_labels

    _grant(world)

    def unreadable(*_a: object, **_k: object) -> dict:
        raise PermissionError("denied")

    monkeypatch.setattr(harm_labels, "load", unreadable)
    o = _tag(world, "nightly")
    assert not o.tagged and "no_harm_record" in o.codes


def test_an_untracked_policy_file_refuses_the_tag_and_decide_fails_closed(world, tmp_path: Path, monkeypatch) -> None:
    _grant(world, "nightly")
    monkeypatch.setattr(autonomy, "load_config", REAL_LOAD_CONFIG)
    outside = tmp_path / "elsewhere.yaml"
    outside.write_text("tag: {rc_age_nights: 1}\n")
    monkeypatch.setenv("AI_AUDIT_AUTONOMY_CONFIG", str(outside))
    o = _refused(world, "nightly", "policy_untracked")
    assert o.codes == ["policy_untracked"] and "AI_AUDIT_AUTONOMY_CONFIG" in o.reasons[0]
    d = server_tag.decide("demo", "nightly", output_dir=world["out"], now=NOW)
    assert d["would_tag"] is False and d["codes"] == ["policy_untracked"], d


def test_internal_error_refuses(world, monkeypatch) -> None:
    _grant(world)

    def boom(*a, **k):
        raise KeyError("x")

    monkeypatch.setattr(server_tag, "_evaluate", boom)
    _refused(world, "nightly", "internal_error")


def _refusal_codes(source: str) -> set[str]:
    """Extract Outcome refusal codes, rejecting calls whose code is not literal."""
    used: set[str] = set()

    class Refusals(ast.NodeVisitor):
        def visit_Call(self, node: ast.Call) -> None:
            if isinstance(node.func, ast.Attribute) and node.func.attr == "refuse":
                # profile.refuse is a separate, non-Outcome refusal and has no code.
                if not (isinstance(node.func.value, ast.Name) and node.func.value.id == "profile"):
                    if not node.args or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
                        raise AssertionError(f"refuse() must have a literal code at line {node.lineno}")
                    used.add(node.args[0].value)
            self.generic_visit(node)

    Refusals().visit(ast.parse(source))
    return used


def test_refusal_code_extraction_rejects_nonliteral_and_accepts_string_forms() -> None:
    assert _refusal_codes("o.refuse('code-7', 'reason'); o.refuse(\"other\", 'reason')") == {"code-7", "other"}
    with pytest.raises(AssertionError, match="literal code"):
        _refusal_codes("o.refuse(code, 'reason')")


def test_every_refusal_code_is_a_listed_condition() -> None:
    used = _refusal_codes(inspect.getsource(server_tag))
    assert used and used <= set(server_tag.CONDITIONS), used - set(server_tag.CONDITIONS)
    assert set(server_tag.CONDITIONS) <= used, "a listed condition no code path gives"
    tested = {m for m in re.findall(r'"([a-z_]+)"', Path(__file__).read_text()) if m in server_tag.CONDITIONS}
    assert set(server_tag.CONDITIONS) <= tested, set(server_tag.CONDITIONS) - tested


# ── the invariants ───────────────────────────────────────────────────────────

def test_a_tag_is_never_created_without_a_live_grant_at_that_level(world) -> None:
    """INVARIANTS: every level, with a grant only below it (or none), creates nothing and reads nothing."""
    world["hub"].refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    for i, level in enumerate(tag_grants.LEVELS):
        out = world["out"] / f"n-{level}"
        out.mkdir()
        (out / autonomy.TRUST_REPORT_NAME).write_text((world["out"] / autonomy.TRUST_REPORT_NAME).read_text())
        o = server_tag.tag("demo", level, output_dir=out, now=NOW)
        assert o.codes == ["no_grant"], o.as_dict()

        for below in tag_grants.LEVELS[:i]:
            out = world["out"] / f"g-{level}-{below}"
            out.mkdir()
            (out / autonomy.TRUST_REPORT_NAME).write_text((world["out"] / autonomy.TRUST_REPORT_NAME).read_text())
            tag_grants.add(repo="demo", level=below, reason="only the lower level, said the owner", by="owner",
                           expires=NOW + timedelta(days=3), output_dir=out, now=NOW)
            o = server_tag.tag("demo", level, output_dir=out, now=NOW)
            assert o.codes == ["no_grant"], o.as_dict()
    assert world["hub"].created == [] and world["hub"].calls == []
    assert tag_grants.covering("demo", "rc", output_dir=world["out"], now=NOW) is None


def test_release_never_tags_unless_mains_tip_is_a_merged_dev_to_main_prs_merge_commit(world) -> None:
    """INVARIANTS: the merge commit is checked against main's tip as read now, not the PR's word alone."""
    world["hub"].refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    _grant(world)
    world["hub"].branches["main"] = "6" * 40  # main moved on past the release merge
    world["hub"].commit_prs = {"6" * 40: [50]}
    _refused(world, "release", "main_not_release_merge")


class _Router:
    """GitHub's REST answers for GitHubTagHub's own requests: every (method, path) is recorded."""

    def __init__(self, names: list[str]) -> None:
        self.seen: list[tuple[str, str]] = []
        self.names = names

    def __call__(self, token, method, path, body, accept):
        self.seen.append((method, path))
        tag_obj = {"object": {"sha": AGED, "type": "commit"}, "tagger": {"date": "2026-12-05T03:00:00Z"}}
        if path.startswith("/repos/owner/demo/git/ref/heads/"):
            return {"object": {"sha": DEV_TIP if path.endswith("/dev") else MAIN_TIP}}
        if "/git/matching-refs/tags/" in path:
            prefix = path.split("/git/matching-refs/tags/")[1].split("?")[0]
            return [{"ref": f"refs/tags/{n}", "object": {"sha": "t" * 40, "type": "tag"}} for n in self.names
                    if n.startswith(prefix)]
        if "/git/tags/" in path and method == "GET":
            return tag_obj
        if "/git/commits/" in path:
            return {"committer": {"date": "2026-12-01T00:00:00Z"}}
        if path.endswith("/pulls?per_page=100"):
            return [{"number": 50}]
        if path == "/repos/owner/demo/pulls/50":
            return {"merged": True, "base": {"ref": "main"}, "head": {"ref": "dev", "sha": AGED,
                                                                       "repo": {"full_name": "owner/demo"}},
                    "merge_commit_sha": MAIN_TIP, "merged_by": {"login": "smk762", "type": "User"}}
        if path == "/repos/owner/demo/git/tags" and method == "POST":
            return {"sha": "f" * 40}
        if path == "/repos/owner/demo/git/refs" and method == "POST":
            return {"ref": body["ref"]}
        raise AssertionError(f"unexpected {method} {path}")


@pytest.mark.parametrize("level", list(tag_grants.LEVELS))
def test_the_tag_code_path_calls_no_merge_api(world, monkeypatch, level: str) -> None:
    """INVARIANTS: the real hub, each level through to the tag: no merge endpoint, and the only writes are a tag
    object and its ref."""
    router = _Router(["v0.3.0", "nightly-2026-12-05"] + (["v0.4.0-rc.1"] if level == "release" else []))
    gh = REAL_HUB(MERGE_SECRET)
    monkeypatch.setattr(gh, "_send", router)
    monkeypatch.setattr(gh, "rollup", lambda slug, sha: GREEN)
    _grant(world, level)
    o = server_tag.tag("demo", level, output_dir=world["out"], hub=gh, now=NOW)
    assert o.tagged, o.as_dict()
    assert not [p for _, p in router.seen if "merge" in p.split("?")[0].rsplit("/", 1)[-1] or "/merges" in p]
    writes = [(m, p) for m, p in router.seen if m != "GET"]
    assert writes == [("POST", "/repos/owner/demo/git/tags"), ("POST", "/repos/owner/demo/git/refs")]
    assert not hasattr(REAL_HUB, "merge") and not hasattr(REAL_HUB, "pull_state")
    assert "PUT" not in {m for m, _ in router.seen}


@pytest.mark.parametrize("status,want", [("ahead", True), ("identical", True), ("behind", False),
                                         ("diverged", False), ("", None)])
def test_the_real_hub_reads_containment_from_the_compare_status(monkeypatch, status: str, want) -> None:
    """The real hub's contains: compare rc...head, one commit a page; ahead or identical contains, behind or diverged
    doesn't, and no status raises (the route refuses it as forge_unreadable)."""
    seen: list[str] = []
    gh = REAL_HUB(READ_SECRET)
    monkeypatch.setattr(gh, "_send", lambda token, method, path, body, accept: seen.append(path) or
                        ({"status": status} if status else {}))
    if want is None:
        with pytest.raises(ValueError):
            gh.contains("owner/demo", DEV_TIP, AGED)
    else:
        assert gh.contains("owner/demo", DEV_TIP, AGED) is want
    assert seen == [f"/repos/owner/demo/compare/{AGED}...{DEV_TIP}?per_page=1"]


def test_the_tag_route_holds_no_merge_call_in_its_source() -> None:
    src = Path(server_tag.__file__).read_text(encoding="utf-8")
    assert "/merge" not in src and ".merge(" not in src and "GitHubMergeHub" not in src


def test_the_app_permissions_are_unchanged() -> None:
    assert merge_app.PERMISSIONS == {"contents": "write", "pull_requests": "read", "checks": "read",
                                     "statuses": "read", "metadata": "read"}


# ── decide ───────────────────────────────────────────────────────────────────

def test_decide_answers_as_the_act_would_reading_with_the_read_token_and_creating_nothing(world) -> None:
    _grant(world, "nightly")
    d = server_tag.decide("demo", "nightly", output_dir=world["out"], now=NOW)
    assert d["would_tag"] and d["tag"] == "nightly-2026-12-09" and d["sha"] == DEV_TIP, d
    assert world["sources"] == [READ_SECRET], "decide reads with the read token and mints nothing"
    assert set(d["not_checked"]) == {"credential_failed", "tag_refused"}
    assert d["text"].startswith("Would tag demo nightly-2026-12-09")
    world["hub"].ci = RED
    d = server_tag.decide("demo", "rc", output_dir=world["out"], now=NOW)
    assert not d["would_tag"] and d["codes"] == ["no_grant"], d  # rc's own conditions hold; the grant doesn't
    assert world["hub"].created == [] and not server_tag.log_path(world["out"]).exists()


def test_decide_route_and_the_act_route(world) -> None:
    c = world["client"]
    real_now = datetime.now(UTC)
    _trust(world["out"], [_pr(1, "2026-12-01T10:00:00Z")], at=real_now)  # fresh on the routes' real clock
    r = c.get("/audit/autonomy/tag/decide", params={"repo": "demo", "level": "nightly"})
    assert r.status_code == 200 and r.json()["codes"] == ["no_grant"]
    assert c.post("/audit/autonomy/tag", json={"repo": "demo", "level": "nightly"}).status_code == 401
    r = c.post("/audit/autonomy/tag", json={"repo": "demo", "level": "nightly"},
               headers={"X-API-Token": world["token"]})
    assert r.status_code == 409 and r.json()["detail"]["codes"] == ["no_grant"]
    _grant(world, "nightly", now=real_now, expires=real_now + timedelta(days=7))
    # the route reads the real clock (it takes no `now`), so its tag names today's UTC date, not NOW's
    before = f"nightly-{datetime.now(UTC).date().isoformat()}"
    r = c.post("/audit/autonomy/tag", json={"repo": "demo", "level": "nightly"},
               headers={"X-API-Token": world["token"]})
    after = f"nightly-{datetime.now(UTC).date().isoformat()}"
    assert r.status_code == 200 and r.json()["tag"] in {before, after}, r.text
    assert r.json()["caller"] == "claude-code:claude-opus-5.5"
    world["hub"].refs.pop(r.json()["tag"])
    r = c.post("/audit/autonomy/tag", json={"repo": "demo", "level": "nightly"}, headers={"X-API-Token": SHARED})
    assert r.status_code == 200, "a person's credential may ask too: the grant scopes it, not the caller"


# ── grants ───────────────────────────────────────────────────────────────────

def test_a_tag_grant_needs_a_reason_a_person_an_expiry_within_30_days_one_repo_and_a_level(tmp_path) -> None:
    ok = {"repo": "demo", "level": "nightly", "reason": "tagging levels, said the owner", "by": "owner",
          "expires": NOW + timedelta(days=3), "output_dir": tmp_path, "now": NOW}
    for bad in ({"reason": "short"}, {"by": ""}, {"expires": NOW - timedelta(days=1)},
                {"expires": NOW + timedelta(days=31)}, {"repo": "*"}, {"repo": "owner/demo"}, {"level": "weekly"}):
        with pytest.raises(tag_grants.GrantError):
            tag_grants.add(**{**ok, **bad})
    g = tag_grants.add(**ok)
    assert g["id"].startswith("tg-") and tag_grants.live(tmp_path, now=NOW) == [g]


def test_live_tag_grants_are_oldest_first_when_an_id_is_rerecorded(tmp_path: Path) -> None:
    """A grant line that reuses an id, or a log not written in time order, still comes back oldest first."""
    reason = "tagging levels, said the owner"

    def line(gid: str, at: datetime, level: str = "nightly") -> str:
        return json.dumps({"action": "grant", "id": gid, "at": at.isoformat(timespec="seconds"), "repo": "demo",
                            "level": level, "reason": reason, "by": "owner", "recorded_by": "cli",
                            "expires": (NOW + timedelta(days=10)).isoformat(timespec="seconds")})

    # The log is the record live folds. Re-recording an id without a revoke must sort by the new line's at.
    (tmp_path / tag_grants.LOG_NAME).write_text("\n".join([
        line("tg-early", NOW - timedelta(days=5)),
        line("tg-mid", NOW - timedelta(days=2)),
        line("tg-early", NOW - timedelta(hours=1), "rc"),
    ]) + "\n")
    live = tag_grants.live(tmp_path, now=NOW)
    assert [g["id"] for g in live] == ["tg-mid", "tg-early"]
    assert live[1]["at"] == (NOW - timedelta(hours=1)).isoformat(timespec="seconds")
    assert live[1]["level"] == "rc"

    # A later line with an earlier date must not stay behind the line written first.
    other = tmp_path / "other"
    other.mkdir()
    (other / tag_grants.LOG_NAME).write_text("\n".join([
        line("tg-late", NOW - timedelta(days=1)),
        line("tg-soon", NOW - timedelta(days=4)),
    ]) + "\n")
    assert [g["id"] for g in tag_grants.live(other, now=NOW)] == ["tg-soon", "tg-late"]


def test_live_merge_grants_are_oldest_first_when_an_id_is_rerecorded(tmp_path: Path) -> None:
    """pack-ai-code-auditor-3056d3568c: a grant line that reuses an id, or a log not written in time order, still
    comes back oldest first, as the docstring says (the tag grants already did)."""
    reason = "merge on green for epic 546"

    def line(gid: str, at: datetime, tier: str | None = "HIGH") -> str:
        return json.dumps({"action": "grant", "id": gid, "at": at.isoformat(timespec="seconds"), "agent": "*",
                            "repos": ["demo"], "tier_ceiling": tier, "reason": reason, "by": "owner",
                            "recorded_by": "cli", "expires": (NOW + timedelta(days=10)).isoformat(timespec="seconds")})

    # Re-recording an id without a revoke must sort by the new line's at, not keep the id's first slot.
    (tmp_path / merge_grants.LOG_NAME).write_text("\n".join([
        line("mg-early", NOW - timedelta(days=5)),
        line("mg-mid", NOW - timedelta(days=2)),
        line("mg-early", NOW - timedelta(hours=1), "LOW"),
    ]) + "\n")
    live = merge_grants.live(tmp_path, now=NOW)
    assert [g["id"] for g in live] == ["mg-mid", "mg-early"]
    assert live[1]["at"] == (NOW - timedelta(hours=1)).isoformat(timespec="seconds")
    assert live[1]["tier_ceiling"] == "LOW"

    # A later line with an earlier date must not stay behind the line written first.
    other = tmp_path / "other"
    other.mkdir()
    (other / merge_grants.LOG_NAME).write_text("\n".join([
        line("mg-late", NOW - timedelta(days=1)),
        line("mg-soon", NOW - timedelta(days=4)),
    ]) + "\n")
    assert [g["id"] for g in merge_grants.live(other, now=NOW)] == ["mg-soon", "mg-late"]


def test_only_a_person_can_add_or_revoke_a_tag_grant_never_an_agent_token(world) -> None:
    c, out = world["client"], world["out"]
    body = {"repo": "demo", "level": "nightly", "reason": "tagging levels, said the owner", "by": "owner",
            "expires": (datetime.now(UTC) + timedelta(days=3)).isoformat()}
    admin = agent_tokens.add("ops-bot", "admin", note="test")
    for tok in (world["token"], admin):
        assert c.post("/audit/autonomy/tag-grants", json=body, headers={"X-API-Token": tok}).status_code == 403
    assert c.post("/audit/autonomy/tag-grants", json=body).status_code == 401
    late = {**body, "expires": (datetime.now(UTC) + timedelta(days=31)).isoformat()}
    assert c.post("/audit/autonomy/tag-grants", json=late, headers={"X-API-Token": SHARED}).status_code == 422
    assert tag_grants.live(out) == []
    r = c.post("/audit/autonomy/tag-grants", json=body, headers={"X-API-Token": SHARED})
    assert r.status_code == 200, r.text
    gid = r.json()["id"]
    listed = c.get("/audit/autonomy/tag-grants.json").json()["grants"]
    assert [g["id"] for g in listed] == [gid] and "would_tag" in listed[0]["decide"]
    # The empty live set after revoke only means something if this grant was live first, and still live after
    # every forbidden revoke: a 200 that never persisted, or a 403 that revoked anyway, must fail here.
    assert [g["id"] for g in tag_grants.live(out)] == [gid]
    rv = {"reason": "the release freeze starts today", "by": "owner"}
    for tok in (world["token"], admin):
        assert c.post(f"/audit/autonomy/tag-grants/{gid}/revoke", json=rv,
                      headers={"X-API-Token": tok}).status_code == 403
        assert [g["id"] for g in tag_grants.live(out)] == [gid]
    assert c.post(f"/audit/autonomy/tag-grants/{gid}/revoke", json=rv,
                  headers={"X-API-Token": SHARED}).status_code == 200
    assert tag_grants.live(out) == []


def _admin_jwt(monkeypatch, sub: str) -> str:
    import time

    import jwt

    from auditor import auth
    from auditor.settings import get_settings

    monkeypatch.setenv("JWT_SECRET", "j" * 40)
    monkeypatch.setattr(auth, "audit_auth_event", lambda *a, **k: None)
    s = get_settings()
    claims = {"sub": sub, "iss": s.jwt_issuer, "aud": s.jwt_audience, "exp": int(time.time()) + 600,
              "roles": ["admin"]}
    return "Bearer " + jwt.encode(claims, s.jwt_secret, algorithm=s.jwt_algorithm)


def test_a_grant_is_recorded_in_the_authenticated_persons_name_never_the_bodys(world, monkeypatch) -> None:
    from auditor import merge_grants

    c, out = world["client"], world["out"]
    alice = {"Authorization": _admin_jwt(monkeypatch, "alice")}
    exp = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    tag = {"repo": "demo", "level": "nightly", "reason": "tagging levels, said the owner", "expires": exp}
    merge = {"agent": "*", "repos": ["demo"], "reason": "merging on green, said the owner", "expires": exp}
    assert c.post("/audit/autonomy/tag-grants", json={**tag, "by": "owner"}, headers=alice).status_code == 403
    assert c.post("/audit/autonomy/grants", json={**merge, "by": "owner"}, headers=alice).status_code == 403
    assert tag_grants.live(out) == [] and merge_grants.live(out) == []
    r = c.post("/audit/autonomy/tag-grants", json={**tag, "by": "alice"}, headers=alice)
    assert r.status_code == 200, r.text
    assert (r.json()["by"], r.json()["recorded_by"]) == ("alice", "jwt:alice")
    rv = {"reason": "the release freeze starts today", "by": "owner"}
    assert c.post(f"/audit/autonomy/tag-grants/{r.json()['id']}/revoke", json=rv, headers=alice).status_code == 403
    r = c.post("/audit/autonomy/tag-grants", json={**tag, "by": "owner"}, headers={"X-API-Token": SHARED})
    assert (r.status_code, r.json()["recorded_by"]) == (200, "token"), "the shared token names nobody: its by stands"


def test_a_malformed_tag_grant_reusing_an_id_does_not_cancel_the_valid_one(tmp_path) -> None:
    """pack-ai-code-auditor-87691788d8: a later row with a valid grant's id but no level is not a grant, so it must
    leave the earlier one standing instead of taking its id and then being dropped."""
    import json

    from auditor import merge_grants

    now = datetime.now(UTC)
    g = tag_grants.add(repo="demo", level="nightly", reason="tagging levels, said the owner", by="owner",
                       expires=now + timedelta(days=7), output_dir=tmp_path, now=now)
    bad = {**g, "level": "not-a-level"}
    with (tmp_path / tag_grants.LOG_NAME).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(bad) + "\n")
    assert [x["id"] for x in tag_grants.live(tmp_path, now=now)] == [g["id"]]
    assert merge_grants.live(tmp_path, now=now) == []


def test_merge_grants_are_untouched_by_tag_grants(world) -> None:
    from auditor import merge_grants

    _grant(world)
    assert merge_grants.live(world["out"]) == []
    assert not (world["out"] / merge_grants.LOG_NAME).exists()


# ── config, policy page, MCP, scopes ─────────────────────────────────────────

def test_the_tag_config_is_validated(tmp_path) -> None:
    base = (Path(__file__).resolve().parents[1] / "config" / "autonomy.yaml").read_text()
    cfg = autonomy.load_config()
    assert cfg.tag_rc_age_nights >= 1 and all(re.fullmatch(r"\d+\.\d+\.\d+", v) for v in cfg.tag_next_version.values())
    assert cfg.tag_trust_max_age_hours == autonomy.DEFAULT_TRUST_MAX_AGE_HOURS == 1.0
    # trust_max_age_hours: nothing, or so long the check means nothing (or overflows a timedelta).
    # Each case names the tag validator's own wording: tmp_path is derived from the test name, so it always contains
    # "tag" (…/test_the_tag_config_is_validated0/a.yaml) and a bare match="tag" passes on any ValueError that quotes
    # the path - a parse error, an empty file - with the tag section never looked at.
    hours = "tag.trust_max_age_hours: must be a number above 0"
    large_hours = "tag: {trust_max_age_hours: 1.0e+12}"
    assert isinstance(yaml.safe_load(large_hours)["tag"]["trust_max_age_hours"], float)
    for bad, why in (("tag: {rc_age_nights: 0}", "tag.rc_age_nights: must be a positive integer"),
                     ("tag: {next_version: {demo: v1.2.3}}", "tag.next_version.demo: 'v1.2.3' must be a version X.Y.Z"),
                     ("tag: {next_version: {demo: 1.2}}", "tag.next_version.demo: 1.2 must be a version X.Y.Z"),
                     ("tag: {next_version: [1]}", "tag.next_version: must be a mapping of repo name to X.Y.Z"),
                     ("tag: {other: 1}", "tag.other: unknown key"),
                     ("tag: 3", "tag: must be a mapping"),
                     ("tag: {trust_max_age_hours: 0}", hours),
                     ("tag: {trust_max_age_hours: -1}", hours),
                     ("tag: {trust_max_age_hours: 25}", hours),
                     ("tag: {trust_max_age_hours: 1.0e+12}", hours),
                     ("tag: {trust_max_age_hours: .nan}", hours),
                     ("tag: {trust_max_age_hours: .inf}", hours),
                     ("tag: {trust_max_age_hours: true}", hours),
                     ("tag: {trust_max_age_hours: soon}", hours)):
        p = tmp_path / "a.yaml"
        p.write_text(re.sub(r"\ntag:\n(  .*\n?)*", "\n", base) + "\n" + bad + "\n")
        with pytest.raises(ValueError, match=re.escape(why)) as exc:
            autonomy.load_config(p)
        assert why in str(exc.value)
    # Why the wording above and not match="tag": tmp_path is derived from the test name, so it holds "tag" itself.
    # A config yaml.load can't parse raises a ValueError quoting that path - no tag validation ever ran - which a bare
    # match="tag" would accept, and this is the ValueError the assertions above must not confuse with a tag one.
    broken = tmp_path / "a.yaml"
    assert "tag" in str(broken)
    broken.write_text("tag: [unclosed\n")
    with pytest.raises(ValueError) as path_only:
        autonomy.load_config(broken)
    assert str(broken) in str(path_only.value) and "must be a positive integer" not in str(path_only.value)
    p.write_text(re.sub(r"\ntag:\n(  .*\n?)*", "\n", base) + "\ntag: {trust_max_age_hours: 4}\n")
    assert autonomy.load_config(p).tag_trust_max_age_hours == 4.0


def test_the_policy_page_lists_the_tag_route_and_grants(world) -> None:
    from auditor import trust_policy

    real_now = datetime.now(UTC)
    g = _grant(world, now=real_now, expires=real_now + timedelta(days=7))
    p = trust_policy.build(world["out"])
    assert [x["id"] for x in p["overrides"]["tag_grants"]["live"]] == [g["id"]]
    assert {c["code"] for c in p["unlocks"]["tag_route"]["conditions"]} == set(server_tag.CONDITIONS)


def test_the_work_scope_gains_the_tag_route_and_no_grant_route() -> None:
    assert ("POST", "/audit/autonomy/tag") in agent_tokens.WORK_ROUTES
    assert not [r for r in agent_tokens.WORK_ROUTES if "grant" in r[1]]


@pytest.mark.parametrize("path", ["auditor/server_tag.py", "auditor/tag_grants.py"])
def test_policy_paths_cover_the_tag_route_and_its_grants(path: str) -> None:
    assert autonomy.policy_reason([path]) and Path(path).is_file()


def test_the_mcp_tools_are_registered_and_in_the_tool_reference() -> None:
    from auditor import mcp_server

    assert mcp_server.TOOLS["tag_decide"] == "read" and mcp_server.TOOLS["tag_repo"] == "write"
    doc = (Path(__file__).resolve().parents[1] / "docs" / "mcp.md").read_text(encoding="utf-8")
    assert "### `tag_decide(repo, level)`" in doc and "### `tag_repo(repo, level)`" in doc


def test_no_secret_in_the_log_or_a_reason(world) -> None:
    _grant(world)
    world["hub"].broken.add("branch_tip")
    world["hub"].branches["dev"] = MERGE_SECRET  # never reached: the read raises
    _tag(world, "nightly")
    text = server_tag.log_path(world["out"]).read_text()
    assert MERGE_SECRET not in text and READ_SECRET not in text


def test_the_server_merge_hub_keeps_its_calls(monkeypatch) -> None:
    """The shared REST base moved out of GitHubMergeHub: the merge hub still has every call, the tag hub none."""
    assert {"pull_state", "rollup", "change_at", "merge"} <= set(dir(server_merge.GitHubMergeHub))
    assert server_merge.GitHubMergeHub.USER_AGENT == "ai-code-auditor-merge-route"


# ── the forge's tag rule (#608 task 3) ───────────────────────────────────────

@pytest.mark.parametrize("status", [merge_enforcement.OPEN, merge_enforcement.UNKNOWN])
@pytest.mark.parametrize("level", list(tag_grants.LEVELS))
def test_tags_not_restricted(world, status: str, level: str) -> None:
    world["hub"].refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-08T03:00:00Z"}  # release's own rc
    _grant(world)
    world["tags"] = status
    o = _refused(world, level, "tags_not_restricted")
    assert o.facts["tags"] == status
    assert not server_tag.decide("demo", level, output_dir=world["out"], now=NOW)["would_tag"]


class TagRulesHub:
    """GitHub's ruleset reads for one repo, owner/demo: ``rulesets`` the list, each with its detail."""

    def __init__(self, rulesets: list[dict] | None, unread: set[int] = frozenset()) -> None:
        self.rulesets, self.unread, self.paths = rulesets, set(unread), []

    def get(self, path: str):
        self.paths.append(path)
        if path.startswith("/repos/owner/demo/rulesets?"):
            assert "targets=tag" in path
            return (200, [{k: r[k] for k in ("id", "name", "target", "enforcement")} for r in self.rulesets]) \
                if self.rulesets is not None else (403, {})
        for r in self.rulesets or []:
            if path.startswith(f"/repos/owner/demo/rulesets/{r['id']}"):
                return (404, {}) if r["id"] in self.unread else (200, r)
        return 404, {}


APP_ID = 6127379


def _tag_ruleset(rid: int = 1, include=("refs/tags/nightly-*", "refs/tags/v*"), rules=("creation", "update", "deletion"),
                 bypass=({"actor_id": APP_ID, "actor_type": "Integration", "bypass_mode": "always"},
                         {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}),
                 enforcement: str = "active", exclude=()) -> dict:
    return {"id": rid, "name": f"tags{rid}", "target": "tag", "enforcement": enforcement,
            "conditions": {"ref_name": {"include": list(include), "exclude": list(exclude)}},
            "rules": [{"type": t} for t in rules], "bypass_actors": [dict(b) for b in bypass]}


def test_the_tag_check_reads_tags_as_restricted_open_or_unknown() -> None:
    ok = TagRulesHub([_tag_ruleset()])
    r = merge_enforcement.check_tags("demo", "owner/demo", ok)
    assert r["status"] == "restricted" and r["missing"] == [] and r["others"] == [] and r["warning"] is None, r
    assert r["ruleset_apps"] == [APP_ID] and merge_enforcement.tag_app_bypass(r, APP_ID) is True
    assert merge_enforcement.tag_app_bypass(r, 42) is False
    assert [a["text"] for a in r["bypass"]] == ["GitHub App #6127379 (always)", "Repository admin role (always)"]
    assert all(p.startswith("/repos/owner/demo/rulesets") for p in ok.paths)  # reads only, rulesets only
    # ~ALL covers every tag; a pattern under another name doesn't
    assert merge_enforcement.check_tags("demo", "owner/demo", TagRulesHub([_tag_ruleset(include=("~ALL",))]))[
        "status"] == "restricted"
    for hub, what in [
        (TagRulesHub([]), "no tag ruleset"),
        (TagRulesHub([_tag_ruleset(include=("refs/tags/nightly-*",))]), "v* tags: nothing restricts creating"),
        (TagRulesHub([_tag_ruleset(rules=("creation", "update"))]), "deleting"),
        (TagRulesHub([_tag_ruleset(exclude=("refs/tags/v*-rc.*",))]), "v* tags"),
        (TagRulesHub([_tag_ruleset(include=("refs/tags/release-*",))]), "nightly-* tags"),
    ]:
        r = merge_enforcement.check_tags("demo", "owner/demo", hub)
        assert r["status"] == "open" and what in r["detail"], (what, r)
    # evaluate mode does not enforce. "no" is a substring of "nothing" (and of "not", "known", …), so it
    # matched almost any open detail; the clause and the ruleset record are the reason it is open.
    r = merge_enforcement.check_tags("demo", "owner/demo", TagRulesHub([_tag_ruleset(enforcement="evaluate")]))
    assert r["status"] == "open", r
    assert "nothing restricts creating, moving, deleting them" in r["detail"], r
    assert "no tag ruleset" not in r["detail"], r
    assert r["rulesets"] == [{"id": 1, "name": "tags1", "enforcement": "evaluate", "counted": False}], r
    # two rulesets together cover both
    two = TagRulesHub([_tag_ruleset(1, include=("refs/tags/nightly-*",)), _tag_ruleset(2, include=("refs/tags/v*",))])
    assert merge_enforcement.check_tags("demo", "owner/demo", two)["status"] == "restricted"
    # unread: the list, or the one ruleset that would cover them
    assert merge_enforcement.check_tags("demo", "owner/demo", TagRulesHub(None))["status"] == "unknown"
    r = merge_enforcement.check_tags("demo", "owner/demo", TagRulesHub([_tag_ruleset()], unread={1}))
    assert r["status"] == "unknown" and "ruleset 1" in r["detail"] and r["ruleset_apps"] is None
    # anyone but the App and the admin role on the bypass list is named
    loose = _tag_ruleset(bypass=({"actor_id": APP_ID, "actor_type": "Integration", "bypass_mode": "always"},
                                 {"actor_id": 4, "actor_type": "RepositoryRole", "bypass_mode": "always"}))
    r = merge_enforcement.check_tags("demo", "owner/demo", TagRulesHub([loose]))
    assert r["status"] == "restricted" and r["others"] == ["Write role (always)"] and "Write role" in r["warning"]


def test_the_check_reports_tags_on_granted_repos_or_every_repo_with_the_flag(tmp_path, monkeypatch) -> None:
    from tests.test_server_merge import ReadHub

    branch = {"/repos/owner/demo/branches/dev": (200, {"protected": False}),
              "/repos/owner/demo/rules/branches/dev": (200, []),
              "/repos/owner/other/branches/dev": (200, {"protected": False}),
              "/repos/owner/other/rules/branches/dev": (200, [])}
    hub = ReadHub({**branch, "/repos/owner/demo/rulesets?": (200, [])})
    targets = [("demo", "owner/demo"), ("other", "owner/other")]
    monkeypatch.setattr(tag_grants, "live", lambda out=None, **kw: [])
    rep = merge_enforcement.check(hub=hub, output_dir=tmp_path, targets=targets)
    assert [r["tags"] for r in rep["repos"]] == [None, None] and rep["tag_counts"] == {}
    assert not any("rulesets" in p for p in hub.paths), "no grant, no tag ruleset read"
    monkeypatch.setattr(tag_grants, "live", lambda out=None, **kw: [{"repo": "demo", "level": "nightly"}])
    rep = merge_enforcement.check(hub=hub, output_dir=tmp_path, targets=targets)
    assert rep["repos"][0]["tags"]["status"] == "open" and rep["repos"][1]["tags"] is None
    rep = merge_enforcement.check(hub=hub, output_dir=tmp_path, targets=targets, all_tags=True)
    assert [r["tags"]["status"] for r in rep["repos"]] == ["open", "unknown"]
    assert rep["tags_for"] == "every repo"


# ── the nightly step (#608 task 2) ───────────────────────────────────────────

def test_the_nightly_step_with_no_grant_asks_nothing_and_reads_nothing(world, monkeypatch) -> None:
    seen = []
    monkeypatch.setattr(merge_enforcement, "check_tags", lambda *a: seen.append(a))
    rep = server_tag.nightly(world["out"], now=NOW, cfg=world["cfg"])
    assert rep["calls"] == [] and not rep["failed"] and "no live tag grant" in rep["note"]
    assert world["hub"].calls == [] and world["sources"] == [] and seen == []
    assert not server_tag.log_path(world["out"]).exists()
    assert json.loads((world["out"] / server_tag.NIGHTLY_REPORT).read_text())["calls"] == []


def test_the_nightly_step_asks_every_granted_level_lowest_first_and_a_refusal_is_not_a_failure(world) -> None:
    _grant(world, "rc")
    _grant(world, "nightly", repo="argus-cortex")  # no GitHub mirror: refused, never a failure
    rep = server_tag.nightly(world["out"], now=NOW, cfg=world["cfg"])
    got = [(c["repo"], c["level"], c["outcome"]) for c in rep["calls"]]
    assert got == [("argus-cortex", "nightly", "refused"), ("demo", "nightly", "tagged"), ("demo", "rc", "tagged")]
    assert rep["calls"][0]["codes"] == ["no_github_mirror"] and not rep["failed"]
    assert [c["name"] for c in world["hub"].created] == ["nightly-2026-12-09", "v0.4.0-rc.1"]
    logged = server_tag.read_log(world["out"])
    assert [(r["repo"], r["level"], r["caller"]) for r in logged] == [
        ("argus-cortex", "nightly", "nightly"), ("demo", "nightly", "nightly"), ("demo", "rc", "nightly")]
    assert rep["date"] == "2026-12-09"
    # the next night's run the same day: the nightly is there already, refused, still not a failure
    again = server_tag.nightly(world["out"], now=NOW, cfg=world["cfg"], repos=["demo"])
    assert [c["codes"] for c in again["calls"]][0] == ["already_tagged"] and not again["failed"]


def test_the_nightly_tag_date_is_utc(world) -> None:
    _grant(world, "nightly")
    late = datetime(2026, 12, 9, 23, 30, tzinfo=UTC).astimezone(__import__("zoneinfo").ZoneInfo("Australia/Perth"))
    _trust(world["out"], [_pr(1, "2026-12-01T10:00:00Z")], at=late - timedelta(minutes=5))
    rep = server_tag.nightly(world["out"], now=late, cfg=world["cfg"])
    assert rep["date"] == "2026-12-09" and world["hub"].created[0]["name"] == "nightly-2026-12-09"


def test_the_nightly_step_fails_only_on_a_tag_error(world) -> None:
    _grant(world, "nightly")
    world["hub"].create_error = RuntimeError("connection reset")
    rep = server_tag.nightly(world["out"], now=NOW, cfg=world["cfg"])
    assert rep["calls"][0]["outcome"] == "error" and rep["failed"] is True
    world["hub"].create_error = None
    rep = server_tag.nightly(world["out"], now=NOW, cfg=world["cfg"])
    assert rep["calls"][0]["outcome"] == "tagged" and rep["failed"] is False


def test_the_nightly_dry_run_decides_only(world) -> None:
    _grant(world, "release")
    rep = server_tag.nightly(world["out"], dry_run=True, now=NOW, cfg=world["cfg"])
    assert [(c["level"], c["outcome"]) for c in rep["calls"]] == [
        ("nightly", "would_tag"), ("rc", "would_tag"), ("release", "would_not")]
    assert "head_not_rc" in rep["calls"][2]["codes"]
    assert world["hub"].created == [] and "create_tag" not in world["hub"].calls
    assert world["sources"] == [READ_SECRET] * 3, "decide reads with the read token and mints nothing"
    assert not server_tag.log_path(world["out"]).exists() and not (world["out"] / server_tag.NIGHTLY_REPORT).exists()


def test_the_nightly_cli_and_its_admin_gate(world, monkeypatch, capsys) -> None:
    import cli

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(world["out"]))
    monkeypatch.setattr(server_tag, "nightly", lambda out, **kw: {
        "date": "2026-12-09", "dry_run": kw["dry_run"], "note": None, "repos": ["demo"], "counts": {"refused": 1},
        "calls": [{"repo": "demo", "level": "nightly", "outcome": "refused", "codes": ["ci_not_green"],
                   "text": "Would not tag"}], "failed": False, "seen": kw})
    monkeypatch.setattr("sys.argv", ["ai-audit", "tag", "nightly", "--dry-run"])
    cli.main()
    out = capsys.readouterr().out
    assert "demo nightly: refused [ci_not_green]" in out and "--dry-run" in out
    monkeypatch.setattr("sys.argv", ["ai-audit", "tag", "decide", "--repo", "demo"])
    with pytest.raises(SystemExit, match="--level are required"):
        cli.main()


def test_the_nightly_timer_runs_after_the_pack_loop_and_is_installed() -> None:
    root = Path(__file__).resolve().parents[1]
    units = root / "contrib" / "systemd" / "user"
    timer = (units / "ai-audit-tag-nightly.timer").read_text()
    assert "OnCalendar=*-*-* 09:30:00" in timer
    service = (units / "ai-audit-tag-nightly.service").read_text()
    assert "ExecStart=%h/ai-code-auditor/.venv/bin/ai-audit tag nightly\n" in service
    loop = (units / "ai-audit-pack-loop.service").read_text()
    until = re.search(r"pack-loop --nightly --until (\d\d):(\d\d)", loop)
    assert until and (int(until[1]), int(until[2])) < (9, 30), "the tags run after the pack loop's last session start"


def test_an_already_tagged_rc_stops_before_the_harm_read(world) -> None:
    """A commit that already has this rc stops there, even when a later harm read would also refuse."""
    from auditor import harm_labels

    _grant(world)
    world["hub"].refs["v0.4.0-rc.1"] = {"commit": AGED, "at": "2026-12-06T03:00:00Z"}
    fix = {"sha": "9" * 40, "at": "2026-12-07T09:00:00Z"}
    _trust(world["out"], [_pr(1, "2026-12-04T10:00:00Z", fix_commits=[fix])])
    harm_labels.add(harm_labels.candidate_id(_pr(1, "")["url"], fix["sha"]), "harmful", by="owner",
                    output_dir=world["out"])
    o = _tag(world, "rc")
    assert o.codes == ["already_tagged"] and not o.tagged


def test_a_commit_with_two_rc_tags_is_named_by_the_newest(world) -> None:
    """pack-ai-code-auditor-2b9b77fab0: GitHub lists rc.10 before rc.2, and the tag read last won."""
    for n in (2, 10):
        world["hub"].refs[f"v0.4.0-rc.{n}"] = {"commit": AGED, "at": "2026-12-08T03:00:00Z"}
    _grant(world, "release")
    o = _tag(world, "release")
    assert o.tagged and o.facts["rc"] == "v0.4.0-rc.10", o.as_dict()
