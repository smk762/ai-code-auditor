"""A repo the pack loop skipped because its mirror fetch failed is visible and actionable (follow-up to #837): the
night page, the run's summary and a ``notice`` to the status webhooks name the repo, the classified cause, the packs
skipped and what to do. git's own output (it can hold the remote's URL with a token in it, or host paths) never
leaves the server log."""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import conductor.mirrors as cm
from auditor import pack_loop, ui_night

# git's output as a failed fetch prints it, with a credential in the remote's URL and a host path planted
TOKEN = "ghp_PLANTEDtoken0123456789abcdefABCDEF"
STDERR = (f"fatal: unable to access 'https://x-access-token:{TOKEN}@github.com/o/b.git/': "
          "Could not resolve host: github.com\nerror: in /home/someone/mirrors/b/.git")


@pytest.mark.parametrize(("output", "cause"), [
    ("error: cannot lock ref 'refs/remotes/origin/dev': Unable to create '/m/.git/refs/remotes/origin/dev.lock': "
     "File exists.", "lock_file"),
    ("fatal: Unable to create '/m/.git/shallow.lock': File exists.", "lock_file"),
    ("remote: Invalid username or password.\nfatal: Authentication failed for 'https://github.com/o/r.git/'", "auth"),
    ("fatal: could not read Username for 'https://github.com': terminal prompts disabled", "auth"),
    ("git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.", "auth"),
    ("fatal: unable to access 'https://github.com/o/r.git/': The requested URL returned error: 403", "auth"),
    ("fatal: unable to access 'https://github.com/o/r.git/': Could not resolve host: github.com", "network"),
    ("ssh: connect to host github.com port 22: Connection timed out", "network"),
    ("error: RPC failed; curl 56 GnuTLS recv error (-9)\nfatal: early EOF", "network"),
    ("remote: Repository not found.\nfatal: repository 'https://github.com/o/gone.git/' not found", "no_repo"),
    ("fatal: '/srv/gone.git' does not appear to be a git repository", "no_repo"),
    ("error: some new failure git never printed before", "other"),
    # "cannot lock ref" without a left lock file: there's nothing to remove
    ("error: cannot lock ref 'refs/remotes/origin/dev': is at 1111111 but expected 2222222", "other"),
    ("error: cannot lock ref 'refs/remotes/origin/a/b': 'refs/remotes/origin/a' exists; cannot create "
     "'refs/remotes/origin/a/b'", "other"),
    ("error: refs/remotes/origin/x.lock is odd\nwarning: the file exists elsewhere", "other"),
])
def test_each_cause_is_classified_and_maps_to_its_action(output: str, cause: str) -> None:
    assert cm.fetch_failure_cause(output) == cause
    action = cm.FETCH_FAILURE_ACTIONS[cause]
    assert action and pack_loop.mirror_sync_reason(cause).startswith(f"mirror_sync: {cause}: ")
    assert action in pack_loop.mirror_sync_reason(cause)


def test_the_action_for_each_cause_says_what_to_do() -> None:
    a = cm.FETCH_FAILURE_ACTIONS
    assert set(a) == {"lock_file", "auth", "network", "no_repo", "other"}
    assert "lock file" in a["lock_file"] and "remove it" in a["lock_file"]
    assert "credentials" in a["auth"] and "token" in a["auth"]
    assert "network" in a["network"] and "timed out" in a["network"]
    assert "no repo" in a["no_repo"] and "repo_mirrors.yaml" in a["no_repo"]
    assert "server log" in a["other"]


def test_a_timeout_is_a_network_cause() -> None:
    assert cm.fetch_failure_cause(exc=subprocess.TimeoutExpired(["git", "fetch"], 600)) == "network"
    assert cm.fetch_failure_cause(exc=OSError("No space left on device")) == "other"


def _run_with_one_failing_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> pack_loop.Report:
    out = tmp_path / "out"
    (out / "agent_packs").mkdir(parents=True)
    packs = [{"id": pid, "repo": repo, "kind": "nightly", "status": "open", "severity": "MEDIUM", "score": score,
              "file_path": f"/host/{repo}/pkg/m.py"} for pid, repo, score in
             (("a0", "r", 0.9), ("b0", "b", 0.8), ("b1", "b", 0.7))]
    (out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": packs}))
    cos = {}
    for repo in ("r", "b"):
        (tmp_path / repo / "pkg").mkdir(parents=True)
        (tmp_path / repo / "pyproject.toml").write_text("")
        cos[repo] = tmp_path / repo
    monkeypatch.setattr(pack_loop, "checkouts", lambda: cos)
    monkeypatch.setattr(cm, "fetch_repo", lambda name, config_path=None: cm.MirrorSyncResult(
        name=name, path="", ok=name == "r", action="fetch" if name == "r" else "fetch-failed",
        error="" if name == "r" else STDERR, cause="" if name == "r" else cm.fetch_failure_cause(STDERR)))

    def work(pick, **_kw):
        return pack_loop.Outcome(pick=pick, started_at="2026-12-13T02:00:00+00:00", cost_usd=1.0,
                                 status_after="resolved")

    return pack_loop.run(out, api=pack_loop.Api("http://x", "t"), binary="claude", limit=None, budget_usd=100,
                         per_pack_usd=5, ci=lambda *_a, **_k: [], worker=work, holds=lambda *_a: "")


def _no_secret(text: str) -> None:
    assert TOKEN not in text and "x-access-token" not in text and "/home/someone" not in text
    assert "Could not resolve host" not in text and "github.com/o/b" not in text


def test_a_failed_fetch_reaches_the_night_page_summary_and_webhook_without_gits_output(tmp_path, monkeypatch,
                                                                                         caplog) -> None:
    sent: list[dict] = []
    monkeypatch.setattr("conductor.webhook.notify_extra_targets", lambda status: sent.append(status) or [])
    with caplog.at_level("WARNING", logger="auditor.pack_loop"):
        rep = _run_with_one_failing_repo(tmp_path, monkeypatch)
    # git's output is in the server log, and only there, with the URL's credentials taken out
    assert "Could not resolve host" in caplog.text and TOKEN not in caplog.text
    want = [{"repo": "b", "cause": "network", "packs_skipped": 2, "action": cm.FETCH_FAILURE_ACTIONS["network"]}]
    assert rep.mirror_sync == want

    # the run's own summary and LATEST.json
    text = pack_loop.render(rep)
    assert "mirror sync failed for 1 repo, 2 packs skipped (b)" in text and cm.FETCH_FAILURE_ACTIONS["network"] in text
    _no_secret(text)
    latest = (tmp_path / "out" / "pack_loop" / "LATEST.json").read_text()
    assert json.loads(latest)["mirror_sync"] == want
    _no_secret(latest)
    _no_secret(json.dumps(pack_loop.status(tmp_path / "out")))  # the work page's panel

    # the webhook: a notice with the one-liner
    assert len(sent) == 1 and sent[0]["severity"] == "notice" and sent[0]["mirror_sync"] == want
    assert sent[0]["summary_one_liner"] == "Pack loop: mirror sync failed for 1 repo, 2 packs skipped (b)"
    assert len(sent[0]["summary_one_liner"]) <= 120
    _no_secret(json.dumps(sent[0]))

    # the night page: a session that started before the loop lists the repo, its cause, the count and the action
    started = rep.started_at.replace("-", "").replace(":", "")[:15]
    run_id = f"rest-{started[:9]}000000-abc123"  # the same day, at midnight: before the loop began
    (tmp_path / "out" / "conductor" / run_id).mkdir(parents=True)
    s = ui_night.night_data(tmp_path / "out")["session"]
    mirror = [p for p in s["problems"] if p["kind"] == "mirror_sync"]
    assert [(p["repo"], p["cause"], p["packs_skipped"], p["severity"]) for p in mirror] == [("b", "network", 2,
                                                                                           "notice")]
    assert cm.FETCH_FAILURE_ACTIONS["network"] in mirror[0]["text"]
    _no_secret(json.dumps(s))


def test_the_night_page_classifies_a_report_from_before_the_cause_and_never_shows_its_text(tmp_path) -> None:
    """A LATEST.json written before this change kept git's output in the skip reason."""
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    (out / "pack_loop" / "LATEST.json").write_text(json.dumps({
        "started_at": "2026-12-13T02:00:00+00:00",
        "preflight": [{"pick": {"id": "b0", "repo": "b"},
                       "preflight": f"mirror_sync: the mirror could not sync, skipped this run (fetch-failed: {STDERR})"}]}))
    (out / "conductor" / "rest-20261213T003000-abc123").mkdir(parents=True)
    s = ui_night.night_data(out)["session"]
    mirror = [p for p in s["problems"] if p["kind"] == "mirror_sync"]
    assert [(p["repo"], p["cause"], p["packs_skipped"]) for p in mirror] == [("b", "network", 1)]
    _no_secret(json.dumps(s))


def test_a_loop_run_from_another_night_is_not_this_sessions(tmp_path) -> None:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    (out / "pack_loop" / "LATEST.json").write_text(json.dumps({
        "started_at": "2026-12-13T02:00:00+00:00",
        "mirror_sync": [{"repo": "b", "cause": "auth", "packs_skipped": 3}]}))
    for run_id in ("rest-20261212T003000-aaa111", "rest-20261213T003000-bbb222"):
        (out / "conductor" / run_id).mkdir(parents=True)
    assert [p["repo"] for p in ui_night.night_data(out)["session"]["problems"]] == ["b"]
    assert ui_night.night_data(out, "rest-20261212T003000-aaa111")["session"]["problems"] == []


def test_a_clean_run_sends_nothing_and_shows_nothing(tmp_path) -> None:
    rep = pack_loop.Report(started_at="2026-12-13T02:00:00+00:00")
    sent: list[dict] = []
    assert not pack_loop.notify_mirror_sync(rep, notify=sent.append) and not sent
    assert "mirror sync" not in pack_loop.render(rep)


def _mirror_rows(out: Path, run_id: str = "") -> list[tuple]:
    s = ui_night.night_data(out, run_id)["session"]
    return [(p["repo"], p["cause"], p["packs_skipped"]) for p in s["problems"] if p["kind"] == "mirror_sync"]


def test_a_later_run_rewriting_latest_keeps_the_nights_failure_on_the_page(tmp_path, monkeypatch) -> None:
    """The day loop, a CI-only run, or the night's loop after its compare run rewrites LATEST.json."""
    monkeypatch.setattr("conductor.webhook.notify_extra_targets", lambda status: [])
    rep = _run_with_one_failing_repo(tmp_path, monkeypatch)
    out = tmp_path / "out"
    day = rep.started_at[:10].replace("-", "")
    (out / "conductor" / f"rest-{day}T000000-abc123").mkdir(parents=True)
    later = (datetime.fromisoformat(rep.started_at) + timedelta(hours=1)).isoformat(timespec="seconds")
    pack_loop.write_latest(out, pack_loop.Report(started_at=later))  # a clean run after it
    assert _mirror_rows(out) == [("b", "network", 2)]


def test_the_work_panel_shows_an_old_reports_mirror_reason_as_its_cause_only(tmp_path) -> None:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    (out / "pack_loop" / "LATEST.json").write_text(json.dumps({
        "started_at": "2026-12-13T02:00:00+00:00",
        "preflight": [{"pick": {"id": "b0", "repo": "b"},
                       "preflight": f"mirror_sync: the mirror could not sync, skipped this run (fetch-failed: {STDERR})"},
                      {"pick": {"id": "c0", "repo": "c"}, "preflight": "held: rule x is held tonight"}]}))
    panel = pack_loop.status(out)
    _no_secret(json.dumps(panel))
    whys = [p["why"] for p in panel["last"]["preflight"]]
    assert whys == [pack_loop.mirror_sync_reason("network"), "held: rule x is held tonight"]


def test_the_notice_goes_once_a_night_and_only_when_a_target_took_it(tmp_path) -> None:
    out = tmp_path / "out"
    rows = [{"repo": "b", "cause": "auth", "packs_skipped": 2, "action": cm.FETCH_FAILURE_ACTIONS["auth"]}]
    rep = pack_loop.Report(started_at="2026-12-13T01:00:00+00:00", mirror_sync=rows)
    t0 = datetime(2026, 12, 13, 1, tzinfo=UTC)
    sent: list[dict] = []

    def took(status):
        sent.append(status)
        return [{"name": "t", "sent": True}]

    def failed(status):
        sent.append(status)
        return [{"name": "t", "sent": False, "error": "HTTP 500"}]

    # nothing took it: not recorded, so the next run tries again
    assert not pack_loop.notify_mirror_sync(rep, notify=failed, output_dir=out, now=t0)
    assert not pack_loop.notify_mirror_sync(rep, notify=lambda _s: [], output_dir=out, now=t0)
    assert pack_loop.notify_mirror_sync(rep, notify=took, output_dir=out, now=t0)
    # the loop after the compare run, and the day loop: the same repos and causes are not told again
    assert not pack_loop.notify_mirror_sync(rep, notify=took, output_dir=out, now=t0 + timedelta(minutes=30))
    assert not pack_loop.notify_mirror_sync(rep, notify=took, output_dir=out, now=t0 + timedelta(hours=14))
    assert len(sent) == 2
    # a new cause, or the next night: told
    other = pack_loop.Report(started_at=rep.started_at, mirror_sync=[{**rows[0], "cause": "network"}])
    assert pack_loop.notify_mirror_sync(other, notify=took, output_dir=out, now=t0 + timedelta(hours=15))
    assert pack_loop.notify_mirror_sync(other, notify=took, output_dir=out, now=t0 + timedelta(hours=40))
    assert len(sent) == 4


def test_the_one_liner_keeps_the_pack_count_when_repo_names_are_long() -> None:
    rows = [{"repo": f"a-rather-long-repository-name-{i}", "cause": "auth", "packs_skipped": 3} for i in range(5)]
    line = pack_loop.mirror_sync_line(rows)
    assert len(line) <= 120 and "15 packs skipped" in line


def test_the_night_page_treats_a_non_finite_packs_skipped_as_zero(tmp_path) -> None:
    """``json.loads`` accepts ``Infinity``; ``int(inf)`` raises OverflowError and must not break the page."""
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    (out / "pack_loop" / "LATEST.json").write_text(json.dumps({
        "started_at": "2026-12-13T02:00:00+00:00",
        "mirror_sync": [{"repo": "b", "cause": "auth", "packs_skipped": float("inf")},
                        {"repo": "c", "cause": "network", "packs_skipped": float("-inf")},
                        {"repo": "d", "cause": "lock_file", "packs_skipped": 4}]}))
    (out / "conductor" / "rest-20261213T003000-abc123").mkdir(parents=True)
    assert _mirror_rows(out) == [("b", "auth", 0), ("c", "network", 0), ("d", "lock_file", 4)]


def test_the_night_page_reads_an_unknown_or_malformed_row_safely(tmp_path) -> None:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    (out / "pack_loop" / "LATEST.json").write_text(json.dumps({
        "started_at": "2026-12-13T02:00:00+00:00",
        "mirror_sync": [{"repo": "b", "cause": "a_class_from_a_newer_build", "packs_skipped": 2},
                        {"repo": "c", "cause": "auth", "packs_skipped": "many"}, "junk", {"cause": "auth"}]}))
    (out / "pack_loop" / "mirror_sync-2026-12-13.jsonl").write_text("not json\n[1]\n")
    (out / "conductor" / "rest-20261213T003000-abc123").mkdir(parents=True)
    assert _mirror_rows(out) == [("b", "other", 2), ("c", "auth", 0)]
    s = ui_night.night_data(out)["session"]
    text = next(p["text"] for p in s["problems"] if p["kind"] == "mirror_sync")
    assert not text.startswith("b:")  # the page's heading already names the repo
