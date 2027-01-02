"""Packs blocked on something elsewhere (2026-12-31: 141 stood blocked, most for good): a move to the repo that owns
the fix, a block that ends, and an expiry that waits for it."""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import (
    action_log,
    blocked_packs,
    clear_packs,
    comparisons,
    model_scope,
    pack_feedback,
    pack_gc,
    pack_loop,
    pack_move,
    release_stuck,
    repo_paths,
    repo_visibility,
    suspension,
    trailers,
    triage,
    untrusted,
    work,
)
from auditor.agent_pack import (
    AgentCodingPack,
    build_pack_bundle,
    dedupe_packs,
    index_path,
    load_pack,
    merge_into_existing,
    pack_file_path,
    rebuild_index,
    update_pack_status,
    write_pack,
)
from tests.test_agent_pack import _client, _mk_pack
from tests.test_release_stuck import SLUGS, Hub

MSG = "The cited file is a pinned copy of the owner's docs."
WHY = "the file is a pinned copy of mint's docs, so mint's server has to change"
PR = "https://github.com/smk762/argus-mint/pull/7"
NOW = datetime(2026, 12, 31, tzinfo=UTC)


def _repo(root: Path, name: str, rel: str) -> Path:
    path = root / name
    (path / rel).parent.mkdir(parents=True)
    (path / rel).write_text("one\ntwo\nthree\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"]):
        subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)
    return path


@pytest.fixture(autouse=True)
def _all_public(monkeypatch) -> None:
    monkeypatch.setattr(repo_visibility, "github_visibility", lambda _repo, _token="": "public")


@pytest.fixture
def suite(tmp_path: Path) -> tuple[Path, dict[str, Path]]:
    out = tmp_path / "out"
    mirrors = {"argus-mint": _repo(tmp_path / "m", "argus-mint", "src/server.py"),
               "argus-assay": _repo(tmp_path / "m", "argus-assay", "docs/api.md")}
    for pid in ("pack-one", "pack-two"):
        write_pack(_mk_pack(pid, repo="argus-assay", kind="diff_audit", title="Drafts are readable without a token"), out)
    rebuild_index(out)
    return out, mirrors


def _move(suite, pid: str = "pack-one", **kw) -> dict:
    out, mirrors = suite
    return pack_move.move(out, pid, **{"owner_repo": "argus-mint", "reason": WHY, "path": "src/server.py:2",
                                          "mirrors": mirrors, **kw})


def _status(out: Path, pid: str) -> str:
    return str((load_pack(out, pid) or {})["status"])


def _age(out: Path, pid: str, days: float, now: datetime = NOW) -> None:
    """Rewrite *pid*'s last report as *days* old."""
    log = next((out / pack_feedback.DIR_NAME).glob(f"{pid}.jsonl"))
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    rows[-1]["at"] = (now - timedelta(days=days)).isoformat()
    log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_a_move_puts_the_finding_on_the_owners_list_and_closes_this_pack_as_its_duplicate(suite) -> None:
    out, _ = suite
    got = _move(suite)
    there = load_pack(out, got["moved_to"]) or {}
    assert there["repo"]["name"] == "argus-mint" and there["status"] == "open"
    assert there["location"]["file_path"].endswith("argus-mint/src/server.py") and there["location"]["line"] == 2
    assert "two" in there["location"]["code_snippet"] and WHY in there["narrative"]["description"]
    assert there["provenance"]["moved_from"] == "pack-one"
    here = load_pack(out, "pack-one") or {}
    assert here["status"] == "wontfix" and here["governance"]["duplicate_of"] == got["moved_to"]
    assert work.queue(out, "argus-mint")["next_up"] == [got["moved_to"]]
    assert {r["id"]: r["group"] for r in work.queue(out, "argus-assay")["rows"]}["pack-one"] == "duplicate"


def test_the_pack_left_behind_closes_when_the_owners_pack_does(suite) -> None:
    out, _ = suite
    keeper = _move(suite)["moved_to"]

    def closures() -> list[tuple[str, str]]:
        plan = pack_gc.plan(pack_gc.load_packs(out), [], {}, now=datetime.now(UTC))
        return [(c.pack_id, c.rule) for c in plan["closures"]]

    assert closures() == []
    update_pack_status(out, keeper, "resolved", override_reason="fixed and released by the owner of the repo")
    assert closures() == [("pack-one", "keeper_closed")]


def test_the_same_finding_moved_twice_is_one_pack_there(suite) -> None:
    out, _ = suite
    first, second = _move(suite), _move(suite, "pack-two")
    assert second["moved_to"] == first["moved_to"] and (first["existing"], second["existing"]) == (False, True)
    assert work.queue(out, "argus-mint")["total"] == 1


def test_a_move_that_stopped_half_way_is_finished_by_the_next(suite, monkeypatch) -> None:
    out, _ = suite
    with monkeypatch.context() as m:  # its own: undo() on the test's would drop _all_public too, and ask GitHub
        m.setattr("auditor.agent_pack.update_pack_status", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
        with pytest.raises(OSError):
            _move(suite)
    assert _status(out, "pack-one") == "open"
    keeper = _move(suite)["moved_to"]
    assert work.queue(out, "argus-mint")["total"] == 1 and _status(out, keeper) == "open"


def test_a_move_reopens_the_owners_obsolete_pack(suite) -> None:
    out, _ = suite
    keeper = _move(suite)["moved_to"]
    update_pack_status(out, keeper, "obsolete", "gc (expired)")
    assert _move(suite, "pack-two")["moved_to"] == keeper and _status(out, keeper) == "open"


@pytest.mark.parametrize("kw, why", [
    ({"owner_repo": "argus-assay", "path": ""}, "already"),
    ({"owner_repo": "python-pillow/Pillow"}, "blocked_on_repo"),
    ({"reason": "elsewhere"}, "reason must be"),
    ({"path": "src/gone.py"}, "not on argus-mint's dev"),
    ({"path": "../argus-assay/docs/api.md"}, "path must be"),
    ({"path": "src/server.py:abc"}, "path must be a repo-relative path"),
    ({"path": "src/server.py:0"}, "positive integer"),
])
def test_a_move_that_makes_no_sense_changes_nothing(suite, kw: dict, why: str) -> None:
    out, _ = suite
    before = index_path(out).read_bytes()
    with pytest.raises(pack_move.MoveRefused, match=why):
        _move(suite, **kw)
    assert index_path(out).read_bytes() == before and _status(out, "pack-one") == "open"


def test_a_closed_pack_and_a_class_pack_never_move(suite) -> None:
    out, _ = suite
    update_pack_status(out, "pack-one", "wontfix", "the finding is wrong: the caller checks it")
    write_pack(_mk_pack("pack-class-x", repo="argus-assay", kind="class_guard"), out)
    for pid, why in (("pack-one", "is wontfix"), ("pack-class-x", "class_guard")):
        with pytest.raises(pack_move.MoveRefused, match=why):
            _move(suite, pid)
    with pytest.raises(LookupError):
        _move(suite, "pack-none")


def test_the_move_route_moves_and_says_why_not(suite, monkeypatch) -> None:
    out, mirrors = suite
    client = _client(out, monkeypatch)
    monkeypatch.setattr(repo_paths, "mirror_paths", lambda *_: mirrors)
    body = {"owner_repo": "argus-mint", "reason": WHY, "path": "src/server.py"}
    assert client.post("/audit/packs/pack-none/move", json=body).status_code == 404
    assert client.post("/audit/packs/pack-one/move", json={**body, "owner_repo": "nope"}).status_code == 422
    assert client.post("/audit/packs/pack-two/move", json={**body, "path": "src/server.py:0"}).status_code == 422
    assert _status(out, "pack-two") == "open"
    got = client.post("/audit/packs/pack-one/move", json=body)
    assert got.status_code == 200 and _status(out, got.json()["moved_to"]) == "open"


def test_post_move_load_pack_runs_in_background(suite, monkeypatch) -> None:
    from auditor import agent_pack

    out, mirrors = suite
    client = _client(out, monkeypatch)
    monkeypatch.setattr(repo_paths, "mirror_paths", lambda *_: mirrors)
    real_load = agent_pack.load_pack
    real_move = pack_move.move
    after_move = False
    seen = []

    def move_then_mark(*args, **kwargs):
        nonlocal after_move
        res = real_move(*args, **kwargs)
        after_move = True
        return res

    def boom(output_dir, pid):
        if after_move:
            seen.append(pid)
            raise RuntimeError("post-move load failed")
        return real_load(output_dir, pid)

    monkeypatch.setattr(pack_move, "move", move_then_mark)
    monkeypatch.setattr(agent_pack, "load_pack", boom)
    got = client.post("/audit/packs/pack-one/move",
                      json={"owner_repo": "argus-mint", "reason": WHY, "path": "src/server.py"})
    assert got.status_code == 200
    assert seen == ["pack-one", got.json()["moved_to"]]


def test_a_report_must_name_what_it_waits_for(suite, monkeypatch) -> None:
    out, _ = suite
    client = _client(out, monkeypatch)
    body = {"category": "blocked_on_repo", "message": MSG}
    refused = client.post("/audit/packs/pack-one/feedback", json=body)
    assert refused.status_code == 422 and "/audit/packs/pack-one/move" in refused.json()["detail"]
    assert client.post("/audit/packs/pack-one/feedback", json={**body, "owner_repo": "see the docs"}).status_code == 422
    assert client.post("/audit/packs/pack-one/feedback", json={**body, "owner_repo": "python-pillow/Pillow"}).status_code == 200
    assert client.get("/audit/packs/pack-one/detail.json").json()["blocked"]["owner_repo"] == "python-pillow/Pillow"


def _api(state: str, at: str | None):
    return lambda path, jq: [{"state": state, "closed_at": at}]


def test_a_block_ends_when_the_pr_it_names_closes(suite) -> None:
    out, _ = suite
    pack_feedback.record(out, "pack-one", category="blocked_on_repo", message=MSG, blocked_on=PR)
    _age(out, "pack-one", 60)
    assert blocked_packs.refresh(out, api=_api("open", None), now=NOW)["closed"] == 0
    assert pack_feedback.blocked_on_repo(out, "pack-one", now=NOW)  # named, so age alone never ends it
    assert blocked_packs.refresh(out, api=_api("closed", "2026-12-30T00:00:00Z"), now=NOW)["closed"] == 1
    assert pack_feedback.blocked_on_repo(out, "pack-one", now=NOW) is None
    assert set(work.queue(out, "argus-assay")["next_up"]) == {"pack-one", "pack-two"}


def test_a_pr_is_read_as_a_pr_and_an_issue_as_an_issue(suite) -> None:
    out, _ = suite
    for pid, ref in (("pack-one", PR), ("pack-two", "smk762/argus-mint#9")):
        pack_feedback.record(out, pid, category="blocked_on_repo", message=MSG, blocked_on=ref)
    asked: list[str] = []
    blocked_packs.refresh(out, api=lambda path, jq: asked.append(path) or [{"state": "open"}], now=NOW)
    assert sorted(asked) == ["repos/smk762/argus-mint/issues/9", "repos/smk762/argus-mint/pulls/7"]


def test_a_ref_that_cannot_be_read_keeps_what_was_known(suite) -> None:
    out, _ = suite
    pack_feedback.record(out, "pack-one", category="blocked_on_repo", message=MSG, blocked_on=PR)
    _age(out, "pack-one", 5)

    def down(path: str, jq: str) -> list[dict]:
        raise subprocess.CalledProcessError(1, "gh")

    assert blocked_packs.refresh(out, api=down, now=NOW)["unread"] == [PR]
    assert pack_feedback.blocked_on_repo(out, "pack-one", now=NOW)
    blocked_packs.refresh(out, api=_api("closed", "2026-12-30T00:00:00Z"), now=NOW)
    blocked_packs.refresh(out, api=down, now=NOW)
    assert pack_feedback.blocked_on_repo(out, "pack-one", now=NOW) is None


@pytest.mark.parametrize("days, blocked", [(13.9, True), (14.1, False)])
def test_a_block_that_names_no_pr_ends_after_two_weeks_everywhere(suite, days: float, blocked: bool) -> None:
    out, _ = suite
    now = datetime.now(UTC)
    pack_feedback.record(out, "pack-one", category="blocked_on_repo", message=MSG)
    _age(out, "pack-one", days, now)
    assert bool(pack_feedback.blocked_on_repo(out, "pack-one")) is blocked
    assert ("pack-one" not in work.queue(out, "argus-assay")["next_up"]) is blocked
    assert ("pack-one" not in work.handoff(out, "argus-assay", ["pack-one"], base_url="http://h")["ids"]) is blocked
    assert bool(pack_feedback.refused(out, "pack-one")) is blocked  # what the loop's selection and the triage list read
    assert triage.pack_feedback is pack_loop.pack_feedback is pack_feedback


def test_a_report_left_after_the_pr_closed_stands_on_its_own_two_weeks(suite) -> None:
    entry = {"category": "blocked_on_repo", "at": (NOW - timedelta(days=1)).isoformat(), "blocked_on": PR}
    closed = {PR: NOW - timedelta(days=3)}
    assert pack_feedback.lapsed(entry, closed, now=NOW) is None
    assert pack_feedback.lapsed(entry, closed, now=NOW + timedelta(days=14)) == NOW + timedelta(days=13)
    assert pack_feedback.lapsed({**entry, "at": "not a time"}, {}, now=NOW) == NOW


def test_a_blocked_pack_does_not_expire_until_it_has_had_its_time_again(suite) -> None:
    out, _ = suite
    for pid in ("pack-one", "pack-two"):
        pack = _mk_pack(pid, repo="argus-assay", kind="diff_audit")
        pack.provenance["detected_at"] = (NOW - timedelta(days=40)).isoformat()
        write_pack(pack, out)
    rebuild_index(out)
    pack_feedback.record(out, "pack-one", category="blocked_on_repo", message=MSG)
    _age(out, "pack-one", 35)

    def expired(now: datetime) -> list[str]:
        plan = pack_gc.plan(pack_gc.load_packs(out), [], {}, now=now, expiry_from=blocked_packs.expiry_from(out, now=now))
        return [c.pack_id for c in plan["closures"] if c.rule == "expired"]

    assert expired(NOW) == ["pack-two"]  # pack-one's block ended 21 days ago: 9 days are left
    assert expired(NOW + timedelta(days=8)) == ["pack-two"]
    assert expired(NOW + timedelta(days=10)) == ["pack-one", "pack-two"]
    pack_feedback.record(out, "pack-one", category="blocked_on_repo", message=MSG, blocked_on=PR)
    assert expired(NOW + timedelta(days=100)) == ["pack-two"]  # it waits for an open PR


def test_the_nightly_gc_reads_the_blocks(suite, monkeypatch) -> None:
    out, _ = suite
    seen = {}
    monkeypatch.setattr(pack_gc, "load_scans", lambda _s: [])
    monkeypatch.setattr(pack_gc, "mirror_paths", lambda *_: {})
    monkeypatch.setattr(blocked_packs, "expiry_from", lambda o, *, now: seen.setdefault("from", {"pack-one": now}))
    real = pack_gc.plan
    monkeypatch.setattr(pack_gc, "plan", lambda *a, **k: seen.update(k) or real(*a, **k))
    pack_gc.run(out, dry_run=True, session=object())
    assert seen["expiry_from"] is seen["from"]


def test_a_failed_refresh_never_fails_the_night(tmp_path: Path, monkeypatch) -> None:
    def boom(_out: Path) -> dict:
        raise RuntimeError("no gh")

    monkeypatch.setattr(blocked_packs, "refresh", boom)
    assert blocked_packs.run_quietly(tmp_path) == {"error": "no gh"}


def _say(out: Path, pid: str, days: float, category: str = "blocked_on_repo", **kw) -> None:
    pack_feedback.record(out, pid, category=category, message=MSG, **kw)
    _age(out, pid, days)


def test_a_replaced_block_still_ends_when_its_pr_closes(suite) -> None:
    """The loop and the triage list read every report, so the PR an older one names is read each night too."""
    out, _ = suite
    _say(out, "pack-one", 5, blocked_on=PR)
    _say(out, "pack-one", 1, "unclear")
    for _ in range(2):  # and what is known of it is kept on later nights
        assert blocked_packs.refresh(out, api=_api("closed", "2026-12-29T00:00:00Z"), now=NOW)["closed"] == 1
        assert [f["category"] for f in pack_feedback.standing(out, "pack-one", now=NOW)] == ["unclear"]


def test_a_replaced_block_still_gave_the_pack_its_time_again(suite) -> None:
    out, _ = suite
    _say(out, "pack-one", 40, blocked_on=PR)
    _say(out, "pack-one", 2, "unclear")
    assert blocked_packs.expiry_from(out, now=NOW) == {"pack-one": NOW - timedelta(days=2)}


def test_a_report_with_no_readable_time_holds_no_expiry_back(suite) -> None:
    out, _ = suite
    _say(out, "pack-one", 1)
    log = out / pack_feedback.DIR_NAME / "pack-one.jsonl"
    log.write_text(json.dumps({**json.loads(log.read_text(encoding="utf-8")), "at": "not a time"}) + "\n", encoding="utf-8")
    assert blocked_packs.expiry_from(out, now=NOW) == {}


@pytest.mark.parametrize("answer", ["Not Found (HTTP 404)", "This issue was deleted (HTTP 410)"])
@pytest.mark.parametrize("days, blocked", [(5, True), (15, False)])
def test_a_block_on_a_pr_github_does_not_have_ends_by_age(suite, days: float, blocked: bool, answer: str) -> None:
    out, _ = suite
    _say(out, "pack-one", days, blocked_on=PR)

    def gone(path: str, jq: str) -> list[dict]:
        raise subprocess.CalledProcessError(1, "gh", stderr=f"gh: {answer}")

    for _ in range(2):
        assert blocked_packs.refresh(out, api=gone, now=NOW)["unread"] == [PR]
        assert bool(pack_feedback.blocked_on_repo(out, "pack-one", now=NOW)) is blocked


def test_a_move_that_names_no_line_cites_no_code(suite) -> None:
    """The file's first lines would be read as the cited ones, and GC closes a pack whose cited lines change."""
    out, _ = suite
    there = load_pack(out, _move(suite, path="src/server.py")["moved_to"]) or {}
    assert there["location"]["file_path"].endswith("src/server.py")
    assert not there["location"]["line"] and not there["location"]["code_snippet"]


@pytest.mark.parametrize("kind", ["private_import", "cortex_dedupe", "rule_fix"])
def test_a_pack_with_its_own_judge_or_for_a_person_only_never_moves(suite, kind: str) -> None:
    out, _ = suite
    write_pack(_mk_pack("pack-own", repo="argus-assay", kind=kind), out)
    with pytest.raises(pack_move.MoveRefused, match=kind):
        _move(suite, "pack-own")
    assert _status(out, "pack-own") == "open"


def test_a_move_takes_the_repo_with_its_owner_too(suite) -> None:
    got = _move(suite, owner_repo=f"{repo_visibility.OWNER}/argus-mint")
    assert got["owner_repo"] == "argus-mint" and (load_pack(suite[0], got["moved_to"]) or {})["repo"]["name"] == "argus-mint"


def test_the_loops_text_knows_a_move_ends_a_pack() -> None:
    assert "the move closed it: leave its status as it is" in pack_loop.PREAMBLE


@pytest.mark.parametrize("seen, opted, moves", [
    ({"argus-assay": "public", "argus-mint": "public"}, {"argus-assay", "argus-mint"}, True),
    ({"argus-assay": "private", "argus-mint": "private"}, {"argus-assay", "argus-mint"}, True),
    ({"argus-assay": "private", "argus-mint": "public"}, {"argus-assay", "argus-mint"}, False),
    ({"argus-assay": "private"}, {"argus-assay", "argus-mint"}, False),  # GitHub doesn't say: not taken as private
    ({"argus-assay": "private", "argus-mint": "private"}, {"argus-mint"}, False),
])
def test_a_move_never_gives_a_finding_more_readers(suite, monkeypatch, seen: dict, opted: set, moves: bool) -> None:
    out, _ = suite
    monkeypatch.setattr(repo_visibility, "github_visibility", lambda repo, _token="": seen.get(repo))
    monkeypatch.setattr(model_scope, "opted_in", lambda repo: repo in opted)
    if moves:
        assert _move(suite)["status"] == "wontfix"
        return

    def packs() -> dict[str, bytes]:
        return {str(p.relative_to(out)): p.read_bytes() for p in (out / "agent_packs").rglob("pack-*.y*ml")}

    before = packs()
    assert len(before) == 2
    with pytest.raises(pack_move.MoveRefused, match="more readers"):
        _move(suite)
    assert packs() == before and _status(out, "pack-one") == "open"


def _refusal(suite, **kw) -> str:
    with pytest.raises(pack_move.MoveRefused, match="more readers") as refused:
        _move(suite, **kw)
    return str(refused.value)


@pytest.mark.parametrize("path", ["src/server.py:2", ""])
def test_a_refused_move_points_at_the_owners_answer(suite, monkeypatch, path: str) -> None:
    out, _ = suite
    title = "Drafts are readable without a token"
    for pid, repo, said, status in (
        ("pack-answer", "argus-mint", title, "wontfix"),
        ("pack-open", "argus-mint", title, "open"),
        ("pack-other", "argus-mint", "Another finding", "wontfix"),
        ("pack-elsewhere", "argus-iris", title, "wontfix"),
    ):
        write_pack(_mk_pack(pid, repo=repo, kind="diff_audit", title=said), out)
        if status != "open":
            update_pack_status(out, pid, status, f"by design, says {pid}")
    rebuild_index(out)
    monkeypatch.setattr(model_scope, "wider", lambda _target, _source: True)
    said = _refusal(suite, path=path)
    assert "pack-answer there" in said and "by design, says pack-answer" in said and "blocked_on_repo" in said
    assert not any(pid in said for pid in ("pack-open", "pack-other", "pack-elsewhere"))
    assert untrusted.block("by design, says pack-answer") in said  # whoever closed it wrote that: data, not advice
    assert _status(out, "pack-one") == "open"  # it points, it never closes


@pytest.mark.parametrize("source, named", [("suite", False), ("heuristic", False), ("llm", True)])
def test_another_hit_of_a_scanners_rule_is_no_answer(suite, monkeypatch, source: str, named: bool) -> None:
    """A suite rule's title is its message, the same sentence on every hit, so an equal one is no sign of the same finding."""
    out, _ = suite
    for pid, repo in (("pack-hit", "argus-assay"), ("pack-other-hit", "argus-mint")):
        pack = _mk_pack(pid, repo=repo, kind="nightly", title="inter-path-join: a path passed from outside is joined")
        pack.provenance["source"] = source
        write_pack(pack, out)
    update_pack_status(out, "pack-other-hit", "wontfix", "the one caller here passes a constant")
    rebuild_index(out)
    monkeypatch.setattr(model_scope, "wider", lambda _target, _source: True)
    assert ("pack-other-hit there" in _refusal(suite, pid="pack-hit")) is named


def test_a_refused_move_with_no_answer_there_names_none(suite, monkeypatch) -> None:
    monkeypatch.setattr(model_scope, "wider", lambda _target, _source: True)
    said = _refusal(suite)
    assert "wontfix" not in said and "Send blocked_on_repo feedback" in said


def test_the_owners_answer_is_the_one_in_the_same_file_then_the_latest(suite, monkeypatch) -> None:
    out, mirrors = suite
    for pid, rel, note in (("pack-same-file", "src/server.py", "by design, the older answer"),
                           ("pack-later", "src/other.py", "by design, the later answer"),
                           ("pack-copy", "src/server.py", "Duplicate of pack-same-file: said twice")):
        pack = _mk_pack(pid, repo="argus-mint", kind="diff_audit", title="Drafts are  readable without a Token")
        pack.location["file_path"] = str(mirrors["argus-mint"] / rel)
        write_pack(pack, out)
        update_pack_status(out, pid, "wontfix", note)
    rebuild_index(out)
    monkeypatch.setattr(model_scope, "wider", lambda _target, _source: True)
    monkeypatch.setattr(repo_paths, "mirror_paths", lambda: mirrors)
    assert "pack-same-file there" in _refusal(suite)
    assert "pack-later there" in _refusal(suite, path="")


def test_every_text_that_offers_a_move_says_its_limit() -> None:
    from auditor import mcp_server, pack_awareness

    agents_md = (Path(__file__).resolve().parents[1] / "AGENTS.md").read_text(encoding="utf-8")
    for text in (pack_awareness.render_flow("argus-mint"), " ".join(work.pack_steps("https://audit.example", "argus-mint")),
                 mcp_server.pack_move.__doc__ or "", agents_md):
        assert trailers.MOVE_LIMIT in " ".join(text.split())


@pytest.mark.parametrize("titles, lines, path", [
    (("Scanner reports locked pymongo 4.9.2 affected by a CVE", "Scanner reports locked strawberry 0.316.0 affected by a CVE"),
     (0, 0), ""),
    (("Draft images are readable without a token", "Draft images are written without a token"), (2, 2), "src/server.py:2"),
    (("python.lang.security.unsafe-load", "python.lang.security.unsafe-load"), (1, 3), "src/server.py:{}"),
    (("python.lang.security.unsafe-load", "python.lang.security.unsafe-load"), (0, 0), "src/server.py"),
])
def test_two_findings_moved_to_one_place_stay_two_packs(suite, titles, lines, path: str) -> None:
    """A scan's dedupe takes a third of the title's words for a rewording: a move by it lost the second finding."""
    out, _ = suite
    for pid, title in zip(("pack-one", "pack-two"), titles, strict=True):
        write_pack(_mk_pack(pid, repo="argus-assay", kind="diff_audit", title=title), out)
    rebuild_index(out)
    got = [_move(suite, pid, path=path.format(line)) for pid, line in zip(("pack-one", "pack-two"), lines, strict=True)]
    assert got[0]["moved_to"] != got[1]["moved_to"] and not got[1]["existing"]
    assert work.queue(out, "argus-mint")["total"] == 2


@pytest.mark.parametrize("kind, there, expires", [("security", "security", False), ("ask", "ask", False),
                                                  ("nightly", "diff_audit", True), ("diff_audit", "diff_audit", True)])
def test_a_pack_that_never_expires_still_never_does_once_moved(suite, kind: str, there: str, expires: bool) -> None:
    out, _ = suite
    write_pack(_mk_pack("pack-one", repo="argus-assay", kind=kind), out)
    rebuild_index(out)
    keeper = _move(suite)["moved_to"]
    assert (load_pack(out, keeper) or {})["kind"] == there
    plan = pack_gc.plan(pack_gc.load_packs(out), [], {}, now=datetime.now(UTC) + timedelta(days=400))
    assert (keeper in {c.pack_id for c in plan["closures"]}) is expires


def test_a_finding_reported_again_after_the_owners_fix_opens_a_new_pack_there(suite) -> None:
    out, _ = suite
    seen = []
    for _ in range(3):
        got = _move(suite)
        assert got["moved_to_status"] == "open" and not got["existing"]
        seen.append(got["moved_to"])
        update_pack_status(out, seen[-1], "resolved", override_reason="fixed and released by the owner of the repo")
        update_pack_status(out, "pack-one", "open", "reported again")
    assert len(set(seen)) == 3 and all(_status(out, k) == "resolved" for k in seen)


@pytest.mark.parametrize("why", ["glob", "vendored"])
def test_a_move_onto_a_file_no_scan_reads_is_refused(suite, monkeypatch, why: str) -> None:
    """GC would close the pack there for its file, and then this one as its duplicate."""
    out, _ = suite
    if why == "glob":
        monkeypatch.setattr(pack_gc, "path_excludes", lambda *_: {"argus-mint": ("src/*",)})
    else:
        monkeypatch.setattr(pack_gc.Mirror, "vendored_why", lambda self, path: "a vendored copy of argus-x's file")
    with pytest.raises(pack_move.MoveRefused, match="source file"):
        _move(suite)
    assert _status(out, "pack-one") == "open"
    assert _move(suite, path="")["moved_to_status"] == "open"


@pytest.mark.parametrize("owner", ["argus-mint", "smk762/argus-mint"])
def test_an_agent_suspended_in_the_owners_repo_cannot_move_a_pack_there(suite, monkeypatch, owner: str) -> None:
    out, mirrors = suite
    client = _client(out, monkeypatch)
    monkeypatch.setattr(repo_paths, "mirror_paths", lambda *_: mirrors)
    monkeypatch.setattr(action_log, "agent", lambda: "claude-code:test")
    suspension.suspend(reason="regressed twice in this repo", repo="argus-mint", output_dir=out)
    got = client.post("/audit/packs/pack-one/move", json={"owner_repo": owner, "reason": WHY})
    assert got.status_code == 423 and _status(out, "pack-one") == "open"
    assert work.queue(out, "argus-mint")["total"] == 0


@pytest.mark.parametrize("stored", ["src/server.py", "/srv/old/argus-mint/src/server.py"])
def test_the_owners_pack_is_found_however_its_path_is_stored_and_the_finder_is_kept(suite, stored: str) -> None:
    out, _ = suite
    theirs = _mk_pack("pack-theirs", repo="argus-mint", kind="diff_audit", title="Drafts are readable without a token")
    theirs.location["file_path"] = stored
    write_pack(theirs, out)
    mine = _mk_pack("pack-three", repo="argus-assay", kind="diff_audit", title="Another finding")
    mine.provenance["found_by"] = {"model": "m"}
    write_pack(mine, out)
    rebuild_index(out)
    assert _move(suite)["moved_to"] == "pack-theirs"
    there = load_pack(out, _move(suite, "pack-three")["moved_to"]) or {}
    assert there["provenance"]["found_by"] == {"model": "m"}


def test_an_ended_block_no_longer_keeps_the_pack_from_the_agent_that_reported_it(suite) -> None:
    out, _ = suite
    pack_feedback.record(out, "pack-one", category="blocked_on_repo", message=MSG, agent="a", blocked_on=PR)
    now = datetime.now(UTC)
    assert clear_packs.gave_up(out, "pack-one", "a", now=now)
    blocked_packs.refresh(out, api=_api("closed", (now + timedelta(minutes=1)).isoformat()), now=now + timedelta(minutes=2))
    assert not clear_packs.gave_up(out, "pack-one", "a", now=now + timedelta(minutes=2))


def _offered(suite) -> list[bool]:
    """Whether each way an agent is given packs it didn't name offers pack-one: loop, packs_next, bundle, Work page."""
    out, mirrors = suite
    mirror = mirrors["argus-assay"]
    (mirror / "pyproject.toml").write_text("[project]\nname='assay'\n", encoding="utf-8")
    nxt = clear_packs.next_pack(out, "argus-assay", skip=["pack-two"], mirrors={"argus-assay": mirror})["pack"]
    bundle = build_pack_bundle(output_dir=out, repo="argus-assay", refused=lambda pid: pack_feedback.refused(out, pid) is not None)
    return ["pack-one" in ids for ids in (
        {p.id for p in pack_loop.select(out, checkout_map={"argus-assay": mirror})[0]}, {nxt["id"]} if nxt else set(),
        {p["work_item_id"] for p in bundle["specialists"]}, work.queue(out, "argus-assay")["next_up"])]


def _to_decide(out: Path, repo: str = "argus-assay") -> list[tuple[list[str], list[str]]]:
    return [(t["ids"], t["reported"]) for t in triage.listing(out, repo, kind="decide", base_url="http://h")["tasks"]]


@pytest.mark.parametrize("named", [True, False])
def test_an_ended_block_puts_the_pack_back_in_every_selection_and_asks_nobody(suite, monkeypatch, named: bool) -> None:
    """A block refuses the pack (one report is enough) only while it stands, and no person is asked about it: it ends by
    itself, when what it names closes or, naming nothing, after two weeks."""
    out, mirrors = suite
    monkeypatch.setattr(comparisons, "load", lambda *a, **k: [])
    now = datetime.now(UTC)
    pack_feedback.record(out, "pack-one", category="blocked_on_repo", message=MSG, **({"blocked_on": PR} if named else {}))
    _age(out, "pack-one", 10, now)
    assert _offered(suite) == [False] * 4 and _to_decide(out) == []
    assert clear_packs.next_pack(out, "argus-assay", mirrors=mirrors)["needs_decision"] == 0
    if named:
        blocked_packs.refresh(out, api=_api("closed", (now - timedelta(days=1)).isoformat()), now=now)
    else:
        _age(out, "pack-one", 15, now)
    assert _offered(suite) == [True] * 4 and _to_decide(out) == []
    # and an ended block isn't one of the two reports that make a refusal
    pack_feedback.record(out, "pack-one", category="unclear", message=MSG, agent="t:another")
    assert _offered(suite) == [True] * 4


def test_an_ended_block_leaves_the_other_refusals_standing(suite, monkeypatch) -> None:
    """Refused for a reason of its own and blocked too: the block hides it from the person while it stands, and its end
    gives the pack to them, not to the next agent, until they decide."""
    out, _ = suite
    monkeypatch.setattr(comparisons, "load", lambda *a, **k: [])
    pack_feedback.record(out, "pack-one", category="needs_human", message="drop the old route, or keep both?")
    pack_feedback.record(out, "pack-one", category="blocked_on_repo", message=MSG, blocked_on=PR)
    assert _offered(suite) == [False] * 4 and _to_decide(out) == []
    now = datetime.now(UTC) + timedelta(minutes=1)
    blocked_packs.refresh(out, api=_api("closed", now.isoformat()), now=now)
    assert _offered(suite) == [False] * 4 and _to_decide(out) == [(["pack-one"], ["needs_human"])]
    pack_feedback.record(out, "pack-one", category="decided", message="the user: keep both", by="token")
    assert _offered(suite) == [True] * 4 and _to_decide(out) == []


def test_a_block_on_the_tests_has_no_end_and_waits_for_a_person(suite, monkeypatch) -> None:
    out, _ = suite
    monkeypatch.setattr(comparisons, "load", lambda *a, **k: [])
    pack_feedback.record(out, "pack-one", category="blocked_by_env", message="the tests need a GPU this host lacks")
    _age(out, "pack-one", 60, datetime.now(UTC))
    assert _offered(suite) == [False] * 4 and _to_decide(out) == [(["pack-one"], ["blocked_by_env"])]


def test_a_refused_pack_that_was_moved_waits_for_nobody(suite, monkeypatch) -> None:
    """The move is the answer: the pack left behind stays closed and off the list, and the owner's starts clean."""
    out, _ = suite
    monkeypatch.setattr(comparisons, "load", lambda *a, **k: [])
    pack_feedback.record(out, "pack-one", category="too_big", message="the fix is the owner's: too big from here")
    assert _to_decide(out) == [(["pack-one"], ["too_big"])]
    there = _move(suite)["moved_to"]
    assert _status(out, "pack-one") == "wontfix" and _offered(suite) == [False] * 4
    assert _to_decide(out) == [] == _to_decide(out, "argus-mint")
    assert there in work.queue(out, "argus-mint")["next_up"]


def test_a_standing_block_wins_over_a_later_report(suite, monkeypatch) -> None:
    """Another agent's report after the block doesn't make it a person's question: the block still ends by itself."""
    out, _ = suite
    monkeypatch.setattr(comparisons, "load", lambda *a, **k: [])
    pack_feedback.record(out, "pack-one", category="blocked_on_repo", message=MSG, blocked_on=PR, agent="a:1")
    pack_feedback.record(out, "pack-one", category="unclear", message=MSG, agent="b:2")
    assert _offered(suite) == [False] * 4
    assert [t["ids"] for t in triage.listing(out, "argus-assay", base_url="http://h")["tasks"] if "pack-one" in t["ids"]] == []
    hand = work.handoff(out, "argus-assay", ["pack-one"], base_url="http://h")  # named by somebody: theirs to work
    assert hand["ids"] == ["pack-one"] and "Needs a decision" not in hand["prompt"]
    pack_feedback.record(out, "pack-one", category="needs_human", message="drop the old route, or keep both?")
    assert _to_decide(out) == []
    later = datetime.now(UTC) + timedelta(days=90)
    assert blocked_packs.expiry_from(out, now=later)["pack-one"] == later  # the question is still to be asked
    assert "pack-one (needs_human)" in work.handoff(out, "argus-assay", ["pack-one"], base_url="http://h")["prompt"]
    now = datetime.now(UTC) + timedelta(minutes=1)
    blocked_packs.refresh(out, api=_api("closed", now.isoformat()), now=now)
    assert _to_decide(out) == [(["pack-one"], ["needs_human"])]


@pytest.mark.parametrize("category", ["needs_human", "too_big", "blocked_by_env"])
def test_a_pack_waiting_for_a_person_does_not_expire_until_they_answer(suite, category: str) -> None:
    out, _ = suite
    now = datetime.now(UTC)
    for pid in ("pack-one", "pack-two"):
        pack = _mk_pack(pid, repo="argus-assay", kind="diff_audit")
        pack.provenance["detected_at"] = (now - timedelta(days=29)).isoformat()
        write_pack(pack, out)
    rebuild_index(out)
    pack_feedback.record(out, "pack-one", category=category, message="drop the old route, or keep both?")

    def expired(at: datetime) -> list[str]:
        plan = pack_gc.plan(pack_gc.load_packs(out), [], {}, now=at, expiry_from=blocked_packs.expiry_from(out, now=at))
        return [c.pack_id for c in plan["closures"] if c.rule == "expired"]

    assert expired(now + timedelta(days=2)) == ["pack-two"] == expired(now + timedelta(days=400))
    pack_feedback.record(out, "pack-one", category="decided", message="the user: keep both", by="token")
    assert expired(now + timedelta(days=29)) == ["pack-two"]  # its whole time again, from the answer
    assert expired(now + timedelta(days=31)) == ["pack-one", "pack-two"]


def test_a_pack_only_a_person_may_work_never_expires(suite) -> None:
    """No agent may take one, so its 30 days ran out while it waited for its person (2027-01-02: 43 within two weeks)."""
    out, _ = suite
    for pid, path in (("pack-one", "config/prompts.yaml"), ("pack-two", "docs/api.md")):
        pack = _mk_pack(pid, repo="argus-assay", kind="diff_audit")
        pack.location["file_path"] = path
        pack.provenance["detected_at"] = (NOW - timedelta(days=400)).isoformat()
        write_pack(pack, out)
    rebuild_index(out)
    gone = pack_gc.plan(pack_gc.load_packs(out), [], {}, now=NOW, expiry_from=blocked_packs.expiry_from(out, now=NOW))
    assert [(c.pack_id, c.rule) for c in gone["closures"]] == [("pack-two", "expired")]
    # and an answer on it doesn't start the clock
    pack_feedback.record(out, "pack-one", category="needs_human", message="drop the old route, or keep both?")
    pack_feedback.record(out, "pack-one", category="decided", message="the user: keep both", by="token")
    later = datetime.now(UTC) + timedelta(days=400)
    assert blocked_packs.expiry_from(out, now=later)["pack-one"] == later


def _claim(out: Path, pid: str, days: float) -> None:
    """Claim *pid*, as if *days* ago."""
    pack = update_pack_status(out, pid, "claimed", "t")
    path = pack_file_path(out, pid)
    old = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    path.write_text(path.read_text(encoding="utf-8").replace(pack["status_updated_at"], old), encoding="utf-8")
    rebuild_index(out)
    assert (load_pack(out, pid) or {})["status_updated_at"] == old


@pytest.mark.parametrize("said", [["needs_human"], ["already_fixed", "already_fixed"]])
def test_a_refused_packs_stale_claim_is_released_and_it_reaches_the_person(suite, monkeypatch, said: list[str]) -> None:
    """By the nightly step alone: it keeps what an open PR names or what records progress, and the loop can't tell."""
    out, mirrors = suite
    monkeypatch.setattr(comparisons, "load", lambda *a, **k: [])
    for i, category in enumerate(said):
        pack_feedback.record(out, "pack-one", category=category, message=MSG, agent=f"t:{i}")
        pack_feedback.record(out, "pack-two", category=category, message=MSG, agent=f"t:{i}")
    _claim(out, "pack-one", 30)
    _claim(out, "pack-two", 0.1)  # somebody is on it
    count = lambda: clear_packs.next_pack(out, "argus-assay", mirrors=mirrors)["needs_decision"]
    assert _to_decide(out) == [] and count() == 0

    by_loop: list[str] = []

    class Api:
        def release(self, pid: str, *_a: object) -> None:
            by_loop.append(pid)

    pack_loop.run(out, api=Api(), binary="claude", limit=0, budget_usd=0, per_pack_usd=1, recover_map={},
                  ci=lambda *a, **k: [], sync=lambda repo: "")
    assert by_loop == []

    hub = Hub()
    hub.add(7, message="fix\n\nPack: pack-one")  # its fix is in review: nothing to ask a person yet
    assert release_stuck.run(out, hub=hub, slugs=SLUGS, refresh=lambda _out: [], mirrors={})["released"] == [] and count() == 0
    release_stuck.run(out, hub=Hub(), slugs=SLUGS, refresh=lambda _out: [], mirrors={})
    assert _status(out, "pack-one") == "open" and _status(out, "pack-two") == "claimed"
    assert _to_decide(out) == [(["pack-one"], sorted(set(said)))] and count() == 1


def _scan(out: Path, run: str, title: str = "Drafts are readable without a token at all") -> str:
    """What a nightly scan does with a finding: a new id each run, merged into the pack that already says it."""
    pack = _mk_pack(f"pack-{run}", repo="argus-assay", kind="nightly", title=title)
    pack.provenance["run_id"] = run
    pack.location["file_path"] = "docs/api.md"
    merge_into_existing([pack], out)
    write_pack(pack, out)
    rebuild_index(out)
    return pack.work_item_id


def test_a_moved_finding_a_scan_reports_again_lands_on_the_pack_left_behind(suite) -> None:
    out, _ = suite
    first = _scan(out, "r1", "Uploads are kept after the delete call")
    keeper = _move(suite, first)["moved_to"]
    assert _scan(out, "r2", "Uploads are kept after the delete call returns") == first
    assert _status(out, first) == "wontfix" and _status(out, keeper) == "open"
    # the owner fixed it and GC closed this one: a scan that still finds it reopens it, no longer a duplicate
    update_pack_status(out, keeper, "resolved", override_reason="fixed and released by the owner of the repo")
    update_pack_status(out, first, "obsolete", "gc (keeper_closed)")
    assert _scan(out, "r3", "Uploads are kept after the delete call returns") == first
    again = load_pack(out, first) or {}
    assert again["status"] == "open" and not again["governance"].get("duplicate_of")


def test_a_duplicate_of_a_pack_in_its_own_repo_still_takes_no_repeat(suite) -> None:
    out, _ = suite
    first = _scan(out, "r1", "Uploads are kept after the delete call")
    update_pack_status(out, first, "wontfix", "Duplicate of pack-two: same cause")
    assert _scan(out, "r2", "Uploads are kept after the delete call returns") == "pack-r2"


def test_a_checkout_behind_dev_lends_the_moved_pack_no_code(suite) -> None:
    out, mirrors = suite
    (mirrors["argus-mint"] / "src/server.py").write_text("zero\none\ntwo\nthree\n", encoding="utf-8")
    there = load_pack(out, _move(suite)["moved_to"]) or {}
    assert there["location"]["line"] == 2 and not there["location"]["code_snippet"]


def test_dedupe_never_closes_a_finding_that_was_moved_away_and_back(suite) -> None:
    """The pack left behind, the owner's and the one moved back would close as each other's duplicates."""
    out, _ = suite
    first = _scan(out, "r1", "Uploads are kept after the delete call")
    there = _move(suite, first, path="")["moved_to"]
    back = _move(suite, there, owner_repo="argus-assay", path="docs/api.md:1",
                 reason="the server is right: the page here describes it wrongly")["moved_to"]
    moved = load_pack(out, back) or {}
    source = load_pack(out, first) or {}
    source["location"]["file_path"] = moved["location"]["file_path"]
    write_pack(AgentCodingPack.from_dict(source), out, preserve_status=False)
    assert back not in {d["id"] for d in dedupe_packs(out)}
    assert _status(out, back) == "open"


def test_a_moved_pack_with_no_file_closes_with_the_owners(suite) -> None:
    out, _ = suite
    pack = _mk_pack("pack-three", repo="argus-assay", kind="diff_audit", title="No page says who may read a draft")
    pack.location["file_path"] = ""
    write_pack(pack, out)
    rebuild_index(out)
    keeper = _move(suite, "pack-three")["moved_to"]
    update_pack_status(out, keeper, "resolved", override_reason="fixed and released by the owner of the repo")
    plan = pack_gc.plan(pack_gc.load_packs(out), [], {}, now=datetime.now(UTC))
    assert [(c.pack_id, c.rule) for c in plan["closures"]] == [("pack-three", "keeper_closed")]


def test_a_move_that_stopped_before_the_index_is_finished_by_the_next(suite, monkeypatch) -> None:
    out, _ = suite
    monkeypatch.setattr("auditor.agent_pack.upsert_index_entries", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        _move(suite)
    monkeypatch.undo()
    monkeypatch.setattr(repo_visibility, "github_visibility", lambda _repo, _token="": "public")
    assert work.queue(out, "argus-mint")["total"] == 0
    keeper = _move(suite)["moved_to"]
    assert work.queue(out, "argus-mint")["next_up"] == [keeper]
