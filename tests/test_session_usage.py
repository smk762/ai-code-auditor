"""Interactive Claude Code usage kept before its transcripts are deleted (#1611)."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from auditor import pack_loop, spend_ledger, watchdog
from auditor import session_usage as su
from auditor.spend_ledger import SpendLedger

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
A, B, LOOP = (f"{c * 8}-0000-4000-8000-000000000000" for c in "abc")
OPUS = "claude-opus-5-6"  # $4 in, $20 out, cache write $5 (5 min) or $8 (1 h), read $0.20 per 1M
M = 1_000_000


def said(mid: str, at: str = "2026-12-20T10:00:00.000Z", *, model: str = OPUS, i: int = 0, o: int = 0, w: int = 0,
         h: int = 0, r: int = 0, text: str = "") -> dict[str, Any]:
    return {"type": "assistant", "timestamp": at, "message": {
        "id": mid, "model": model, "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": i, "output_tokens": o, "cache_creation_input_tokens": w, "cache_read_input_tokens": r,
                  "cache_creation": {"ephemeral_1h_input_tokens": h, "ephemeral_5m_input_tokens": w - h}}}}


def ran(call: str, command: str, output: str, *, tool: str = "Bash", at: str = "2026-12-20T10:00:00.000Z") -> list[dict]:
    return [{"type": "assistant", "timestamp": at, "message": {**said("m-" + call, at)["message"], "content": [
                {"type": "tool_use", "id": call, "name": tool, "input": {"command": command}}]}},
            {"type": "user", "timestamp": at, "message": {"content": [
                {"type": "tool_result", "tool_use_id": call, "content": output}]}}]


class Host:
    """A home's transcripts, the loop's records and the store."""

    def __init__(self, tmp: Path):
        self.root, self.out, self.db, self.ledger = tmp / "projects", tmp / "reports", tmp / "u.db", tmp / "spend.db"

    def write(self, session: str, *rows: dict[str, Any], project: str = "-home-me-demo", agent: str = "",
              tail: str = "") -> Path:
        d = self.root / project
        path = d / session / "subagents" / f"agent-{agent}.jsonl" if agent else d / f"{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows) + tail, encoding="utf-8")
        return path

    def collect(self, **kw: Any) -> dict[str, Any]:
        return su.collect(self.out, root=self.root, path=self.db, ledger=self.ledger, now=kw.pop("now", NOW), **kw)

    def sql(self, q: str) -> list[tuple]:
        with sqlite3.connect(self.db) as c:
            return c.execute(q).fetchall()

    def usage(self, cols: str = "session, day, side, messages, output") -> list[tuple]:
        return self.sql(f"SELECT {cols} FROM usage ORDER BY session, day, side, model")

    def health(self, now: datetime = NOW) -> dict[str, str]:
        return su.health(path=self.db, root=self.root, now=now)


@pytest.fixture()
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def test_a_message_on_repeated_lines_counts_once_at_its_largest(host: Host) -> None:
    host.write(A, said("m1", i=5, o=1, w=30, h=10, r=7), said("m1", i=5, o=90, w=30, h=10, r=7),
               said("s", model=su.SYNTHETIC, o=9))
    host.collect()
    assert host.usage("model, messages, input, output, cache_write, cache_write_1h, cache_read") == [
        (OPUS, 1, 5, 90, 30, 10, 7)]


def test_the_estimate_is_the_ledgers_price(host: Host) -> None:
    host.write(A, said("m1", i=M, o=M, w=2 * M, h=M, r=M))
    rep = host.collect()
    want = spend_ledger.cost_usd(OPUS, M, M, cache_write=2 * M, cache_write_1h=M, cache_read=M)
    assert host.usage("est_usd") == [(pytest.approx(want),)] and want == pytest.approx(4 + 20 + 5 + 8 + 0.2)
    assert rep["totals"]["est_usd"] == pytest.approx(want)


def test_subagents_are_credited_to_their_session(host: Host) -> None:
    host.write(A, said("m1", o=10))
    host.write(A, said("s1", o=5), agent="one")
    host.write(A, said("s2", o=7), agent="two")
    host.collect()
    assert host.usage() == [(A, "2026-12-20", "main", 1, 10), (A, "2026-12-20", "subagent", 2, 12)]


def test_a_copied_message_counts_once_even_after_the_original_is_deleted(host: Host) -> None:
    old, copied = said("m1", o=10), said("m1", "2026-12-21T09:00:00.000Z", o=10)
    first = host.write(B, old)
    host.write(A, copied, said("m2", "2026-12-21T09:05:00.000Z", o=3))  # a fork: sorts first, was written second
    host.write(B, copied, agent="fork")
    host.collect()
    want = [(A, "2026-12-21", "main", 1, 3), (B, "2026-12-20", "main", 1, 10)]
    assert host.usage() == want
    first.unlink()
    (host.root / "-home-me-demo" / B / "subagents" / "agent-fork.jsonl").unlink()
    assert host.collect()["rows"] == {"unchanged": 2}  # the copy still belongs to the original's session and day
    assert host.usage() == want


def test_a_fork_with_the_originals_times_takes_nothing_from_it(host: Host) -> None:
    rows = [said("m1", o=10), *ran("t", "gh pr create", "https://github.com/me/demo/pull/7")]
    copies = [{**r, "forkedFrom": {"sessionId": B, "messageUuid": "u"}} for r in rows]
    new = said("m2", "2026-12-21T09:00:00.000Z", o=3)
    want = [(A, "2026-12-21", "main", 1, 3), (B, "2026-12-20", "main", 2, 10)]
    host.write(B, *rows)
    host.collect()
    host.write(A, *copies, new)  # sorts first, and B's messages are already in the store
    host.collect()
    assert host.usage() == want
    host.db.unlink()
    host.collect()  # both met for the first time
    assert host.usage() == want
    assert host.sql("SELECT session, created FROM session_pr ORDER BY session") == [(A, 0), (B, 1)]


def test_a_fork_whose_original_is_gone_counts_only_its_own(host: Host) -> None:
    old = host.write(B, said("m1", o=10), said("m3", o=4))
    host.collect()
    old.unlink()  # before any collection saw both
    fork = {"forkedFrom": {"sessionId": B, "messageUuid": "u"}}
    host.write(A, {**said("m1", o=10), **fork}, said("m2", "2026-12-21T09:00:00.000Z", o=3))
    _log(host, LOOP)
    host.write(LOOP.replace("c", "d"), {**said("l1", o=9), "forkedFrom": {"sessionId": LOOP}}, said("d1", o=1))
    want = [(A, "2026-12-21", "main", 1, 3), (B, "2026-12-20", "main", 2, 14),
            (LOOP.replace("c", "d"), "2026-12-20", "main", 1, 1)]
    host.collect()
    assert host.usage() == want
    assert host.collect()["rows"] == {"unchanged": 3} and host.usage() == want


def test_a_fork_read_before_its_original_is_not_counted_again(host: Host) -> None:
    copy = {**said("m1", o=10), "forkedFrom": {"sessionId": A, "messageUuid": "u"}}
    host.write(B, copy, said("m2", "2026-12-21T09:00:00.000Z", o=1))
    host.collect()  # the original couldn't be read this time
    host.write(A, said("m1", o=10), said("m3", o=4))
    host.collect()
    assert sum(o for *_, o in host.usage()) == 15


def test_a_working_directory_that_cannot_be_looked_at_has_no_repo(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    real = Path.is_dir

    def closed(self: Path, **k: Any) -> bool:  # what Python 3.12 does below a directory it may not enter
        if self == Path("/closed/work"):
            raise PermissionError(13, "denied")
        return real(self, **k)
    host.write(A, {**said("m1", o=1), "cwd": "/closed/work"})
    monkeypatch.setattr(Path, "is_dir", closed)
    host.collect()
    assert host.sql("SELECT repo FROM session") == [("",)]


def test_collecting_a_shared_message_with_no_id_does_not_insert_it_again(
        host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """A message id of None is SQL NULL. ``=`` never matches it, so the next collection would insert another row."""
    class Copied:
        model, at, place, counts, origin = OPUS, NOW, (A, su.MAIN), [0, 0, 0, 0, 0], B

    def scanned(_root: Path, _now: datetime) -> su.Scan:
        found = su.Scan()
        found.messages[None] = Copied()
        found.files = 1
        return found

    monkeypatch.setattr(su, "scan", scanned)
    host.collect()
    host.collect()
    assert host.sql("SELECT message, session, side, day FROM shared_message") == [(None, A, "main", "2026-12-22")]


def test_collecting_twice_is_unchanged_when_the_store_returns_rows(
        host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """``session-usage collect`` must not rewrite a row that did not change when fetchone() is a sqlite3.Row."""
    real = sqlite3.connect

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real(*args, **kwargs)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    host.write(A, said("m1", o=10))
    assert host.collect()["rows"] == {"added": 1}
    assert host.collect()["rows"] == {"unchanged": 1}


def test_collecting_twice_changes_nothing(host: Host) -> None:
    host.write(A, said("m1", o=10), *ran("t", "gh pr create", "https://github.com/me/demo/pull/7\n"))
    host.collect()
    tables = [host.sql(f"SELECT * FROM {t}") for t in ("usage", "session", "session_pr", "shared_message")]
    rep = host.collect(now=NOW + timedelta(days=1))
    assert rep["rows"] == {"unchanged": 1}
    assert tables == [host.sql(f"SELECT * FROM {t}") for t in ("usage", "session", "session_pr", "shared_message")]


def test_a_grown_session_updates_its_rows_and_a_deleted_transcript_keeps_them(host: Host) -> None:
    host.write(A, said("m1", o=10))
    host.write(A, said("s1", o=4), agent="x")
    host.collect()
    host.write(A, said("m1", o=12), said("m2", o=5))
    (host.root / "-home-me-demo" / A / "subagents" / "agent-x.jsonl").unlink()
    host.write(B, said("b1", o=1))
    host.collect()
    want = [(A, "2026-12-20", "main", 2, 17), (A, "2026-12-20", "subagent", 1, 4), (B, "2026-12-20", "main", 1, 1)]
    assert host.usage() == want
    (host.root / "-home-me-demo" / f"{A}.jsonl").unlink()
    host.collect()
    assert host.usage() == want


def test_a_session_across_midnight_is_split_by_utc_day(host: Host) -> None:
    host.write(A, said("m1", "2026-12-20T23:59:59.000Z", o=1), said("m1", "2026-12-21T00:00:01.000Z", o=2),
               said("m2", "2026-12-21T07:30:00.000+08:00", o=4), said("m3", "2026-12-21T00:00:00.000Z", o=8))
    host.collect()
    assert host.usage() == [(A, "2026-12-20", "main", 2, 6), (A, "2026-12-21", "main", 1, 8)]


def asked(text: str) -> dict[str, Any]:
    return {"type": "user", "timestamp": "2026-12-20T09:59:00Z", "message": {"content": [{"type": "text", "text": text}]}}


def _log(host: Host, session: str) -> None:
    (host.out / "pack_loop").mkdir(parents=True, exist_ok=True)
    (host.out / "pack_loop" / "2026-12-20.jsonl").write_text(json.dumps({"session_id": session}) + "\n",
                                                             encoding="utf-8")


def test_a_cut_short_log_line_still_names_its_session_by_the_worktree(
        host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pack_loop line a crash cut before session_id still names that session: the worktree's transcript file."""
    monkeypatch.setattr(su, "transcripts_root", lambda: host.root)
    worktree = "/home/me/demo-pl-pack-0123456789"
    host.write(LOOP, said("l1", o=9), project=worktree.replace("/", "-"))
    host.write(A, said("m1", o=1))
    (host.out / "pack_loop").mkdir(parents=True)
    (host.out / "pack_loop" / "2026-12-20.jsonl").write_text(
        '{"worktree": "' + worktree + '", "session_id": "cu', encoding="utf-8")
    assert su.own_sessions(host.out, host.ledger) == {LOOP}
    host.collect()
    assert [s for s, *_ in host.usage()] == [A]


def test_a_cut_short_log_line_keeps_the_session_id_it_already_wrote(host: Host) -> None:
    (host.out / "pack_loop").mkdir(parents=True)
    (host.out / "pack_loop" / "ci-2026-12-20.jsonl").write_text(
        '{"session_id": "%s", "tokens": {' % LOOP, encoding="utf-8")
    assert su.own_sessions(host.out, host.ledger) == {LOOP}


def test_a_cut_short_log_line_with_no_session_is_not_dropped(host: Host) -> None:
    host.write(A, said("m1", o=1))
    (host.out / "pack_loop").mkdir(parents=True)
    (host.out / "pack_loop" / "2026-12-20.jsonl").write_text('{"session_id": "cu', encoding="utf-8")
    with pytest.raises(su.CollectError, match="cut short"):
        host.collect()
    assert host.usage() == []


def test_a_loop_session_is_left_out_by_each_record_and_by_name(host: Host) -> None:
    by_log, by_ledger, by_name = (LOOP.replace("0000-4000", f"000{n}-4000") for n in (1, 2, 3))
    host.write(A, said("m1", o=1))
    host.write(by_log, said("l1", o=1))  # in an ordinary checkout: a CI fix works there
    host.write(by_ledger, said("l2", o=1))
    host.write(by_name, said("l3", o=1), project="-home-me-demo-pl-demo-0123456789")
    host.write(by_name, said("l4", o=1), project="-home-me-demo-pl-demo-0123456789", agent="x")
    _log(host, by_log)
    SpendLedger(host.ledger).record("pack_loop", OPUS, 1, 1, key=f"pack_loop:{by_ledger}:{OPUS}")
    rep = host.collect()
    assert [s for s, *_ in host.usage()] == [A]
    assert (rep["loop_sessions"], rep["loop_by_name"]) == (2, 1)


def test_a_loop_sessions_copied_message_stays_left_out_after_its_transcript_goes(host: Host) -> None:
    loop = host.write(LOOP, said("m1", o=100), project="-home-me-demo-pl-demo-0123456789")
    host.write(A, said("m1", "2026-12-21T09:00:00Z", o=100), said("m2", "2026-12-21T09:01:00Z", o=1))
    host.collect()
    loop.unlink()
    host.collect()
    assert host.usage("session, output") == [(A, 1)]


def test_a_folder_named_pl_is_not_the_loops(host: Host) -> None:
    host.write(A, {**said("m1", o=1), "cwd": "/home/me/pl/demo"}, project="-home-me-pl-demo")
    host.write(LOOP, {**said("l1", o=1), "cwd": "/home/me/demo-pl-x-0123456789/web"},
               project="-home-me-demo-pl-x-0123456789-web")
    host.collect()
    assert [s for s, *_ in host.usage()] == [A]


def test_a_kept_session_stays_when_only_its_subagents_transcript_is_left(host: Host) -> None:
    project = "-home-me-pl-demo"  # reads like the loop's; only the main transcript says it is /home/me/pl/demo
    main = host.write(A, {**said("m1", o=10), "cwd": "/home/me/pl/demo"}, project=project)
    host.write(A, said("s1", o=4), project=project, agent="x")
    host.collect()
    want = [(A, "2026-12-20", "main", 1, 10), (A, "2026-12-20", "subagent", 1, 4)]
    assert host.usage() == want
    main.unlink()
    assert host.collect()["dropped"] == 0 and host.usage() == want


def test_the_first_prompt_tells_a_loop_session_no_record_names(host: Host) -> None:
    for prompt in (pack_loop.PREAMBLE, pack_loop.CI_FIX, pack_loop.REVIEW):
        assert prompt.startswith(su.UNATTENDED)
    host.write(LOOP, asked(pack_loop.CI_FIX), said("l1", o=1), project="-home-me-demo-pr-fix")  # cut off, never logged
    host.write(A, asked("Why did this pack fail?"), asked(pack_loop.PREAMBLE), said("m1", o=1),
               project="-home-me-demo-pl-demo-0123456789")  # by hand, in the worktree the loop left
    host.write(B, {**asked(pack_loop.PREAMBLE), "forkedFrom": {"sessionId": LOOP}}, asked("And now?"), said("b1", o=1))
    rep = host.collect()
    assert [s for s, *_ in host.usage()] == [A, B] and rep["loop_by_name"] == 1


def test_a_session_the_loop_names_later_is_removed(host: Host) -> None:
    host.write(A, said("m1", o=1))
    host.write(LOOP, said("l1", o=1), *ran("t", "gh pr create", "https://github.com/me/demo/pull/7"))
    host.collect()
    assert {s for s, *_ in host.usage()} == {A, LOOP}
    _log(host, LOOP)
    assert host.collect()["dropped"] == 1
    assert {s for s, *_ in host.usage()} == {A} and host.sql("SELECT * FROM session_pr") == []


def test_unreadable_loop_records_stop_the_collection(host: Host) -> None:
    host.write(A, said("m1", o=1))
    host.ledger.write_text("not a database, and long enough to be read as one" * 40, encoding="utf-8")
    with pytest.raises(su.CollectError, match="pack loop"):
        host.collect()
    assert host.usage() == [] and "pack loop" in host.health()["detail"]


def test_created_prs_come_from_gh_pr_create_only(host: Host) -> None:
    url = "https://github.com/me/demo/pull/"
    made = ran("t1", "git push && gh pr create --fill", f"{url}1\n")
    host.write(A, *made, *ran("t2", "gh pr view 2", f"{url}2"), *ran("t3", "gh pr create", f"{url}3#issuecomment-1"),
               *ran("t4", "gh pr create", f"a pull request for branch x already exists:\n{url}4"),
               *ran("t5", "gh pr create", f"{url}5", tool="Agent"),
               *({"type": "pr-link", "prRepository": "me/demo", "prNumber": n} for n in (1, 2)))
    later = json.loads(json.dumps(made).replace("2026-12-20", "2026-12-21"))
    host.write(B, *later, said("b1", "2026-12-21T10:00:00.000Z", o=1))  # a fork's copy of the call
    host.collect()
    assert host.sql("SELECT session, number, created FROM session_pr ORDER BY session, number") == [
        (A, 1, 1), (A, 2, 0), (B, 1, 0)]


def test_only_the_pull_request_that_already_existed_is_not_created(host: Host) -> None:
    url = "https://github.com/me/demo/pull/"
    host.write(A, *ran("t1", "git worktree add w; gh pr create", f"fatal: 'w' already exists\n{url}1\n"),
               *ran("t2", "for b in x y; do gh pr create --head $b; done",
                    f'a pull request for branch "x" into branch "dev" already exists:\n{url}2\n{url}3\n'),
               *ran("t3", "gh pr create || gh pr view --json url", f"A pull request already exists for me:x.\n{url}4"),
               *ran("t4", "gh pr create || gh pr view --json url",
                    f'a pull request for branch "z" into branch "dev" already exists:\n{url}5\n{url}5'))
    host.collect()
    assert host.sql("SELECT number, created FROM session_pr ORDER BY number") == [(1, 1), (3, 1)]


def test_a_url_inside_another_commands_line_is_not_the_created_one(host: Host) -> None:
    url = "https://github.com/me/demo/pull/"
    host.write(A, *ran("t1", "gh pr create --fill; ./report.sh", f"{url}1\nlast night: {url}2 merged\n"),
               *ran("t2", "for r in a b; do u=$(gh pr create --fill); echo $r $u; done", f"a {url}3\nb {url}4\n"))
    host.collect()
    assert host.sql("SELECT number FROM session_pr WHERE created = 1 ORDER BY number") == [(1,), (3,), (4,)]


def test_a_price_change_restates_nothing_and_a_new_price_fills_in(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    host.write(A, said("m1", o=M), said("m2", o=M, model="claude-new-9"))
    rep = host.collect()
    assert rep["unpriced"] == ["claude-new-9"] and "add it to config/models.yaml" in "\n".join(su.lines(rep))
    assert host.usage("model, est_usd") == [("claude-new-9", None), (OPUS, 20.0)]
    monkeypatch.setitem(spend_ledger.PRICES, OPUS, (40.0, 200.0))
    monkeypatch.setitem(spend_ledger.PRICES, "claude-new-9", (1.0, 3.0))
    host.write(A, said("m1", o=2 * M))  # the day grew after the change; m2's transcript is gone
    host.collect()
    assert host.usage("model, est_usd, rate_output") == [("claude-new-9", 3.0, 3.0), (OPUS, 40.0, 20.0)]


def test_a_price_change_holds_from_its_day(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(spend_ledger.PRICE_CHANGES, OPUS, [(date(2026, 12, 21), (8.0, 40.0))])
    host.write(A, said("m1", o=M), said("m2", "2026-12-21T01:00:00Z", o=M))
    host.collect()
    assert host.usage("est_usd") == [(20.0,), (40.0,)]


def test_the_ledger_is_never_written(host: Host) -> None:
    ledger = SpendLedger(host.ledger)
    ledger.record("audit", OPUS, 1, 1)
    before = ledger.all_rows_since(0)
    host.write(A, said("m1", o=M))
    host.collect()
    assert ledger.all_rows_since(0) == before
    assert ledger.path.resolve() == host.ledger.resolve()
    assert host.db.resolve() != host.ledger.resolve()


def test_no_text_reaches_the_store(host: Host) -> None:
    host.write(A, said("m1", o=1, text="SECRET-REPLY"), *ran("t", "SECRET-COMMAND gh pr create", "SECRET-OUTPUT"),
               {"type": "user", "cwd": "/nowhere/SECRET-DIR", "message": {"content": "SECRET-PROMPT"}})
    host.collect()
    assert b"SECRET" not in host.db.read_bytes() and host.db.stat().st_mode & 0o777 == 0o600


def test_a_line_with_text_or_a_huge_number_for_an_identifier_is_not_stored(host: Host) -> None:
    host.write(A, said("m1", o=1), said("m2", o=1, model="SECRET PROMPT"), said("SECRET REPLY", o=1), said("m3", o=10**30),
               {"type": "pr-link", "prRepository": "SECRET words", "prNumber": 3},
               {"type": "pr-link", "prRepository": "me/demo", "prNumber": 10**30})
    rep = host.collect()
    assert rep["malformed"] == {f"-home-me-demo/{A}.jsonl": 5} and host.usage("messages, output") == [(1, 1)]
    assert b"SECRET" not in host.db.read_bytes()


def test_a_dry_run_writes_nothing(host: Host) -> None:
    host.write(A, said("m1", o=1))
    assert host.collect(dry_run=True)["totals"]["sessions"] == 1 and not host.db.exists()
    host.collect()
    before = host.db.read_bytes()
    host.write(A, said("m1", o=5))
    assert host.collect(dry_run=True)["rows"] == {"updated": 1}
    assert host.db.read_bytes() == before


def test_an_unreadable_transcript_is_named_and_the_rest_is_kept(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    host.write(A, said("m1", o=1))
    bad = host.write(B, said("m2", o=1))
    real = Path.open

    def refuse(self: Path, *a: Any, **k: Any) -> Any:
        if self == bad:
            raise PermissionError(13, "denied")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "open", refuse)
    rep = host.collect()
    assert not rep["ok"] and rep["unreadable"] == [f"-home-me-demo/{B}.jsonl: PermissionError"]
    assert [s for s, *_ in host.usage()] == [A]
    assert host.sql("SELECT ok_at FROM collection") == [(None,)] and "1 transcript(s) unreadable" in host.health()["detail"]


def test_a_folder_that_cannot_be_listed_is_reported_not_taken_for_empty(
        host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    host.write(A, said("m1", o=1))
    host.write(B, said("m2", o=1), project="-closed")
    _log(host, LOOP)
    closed = {str(host.root / "-closed")}

    def refusing(real: Any) -> Any:
        def call(path: Any = ".") -> Any:
            if str(path) in closed:
                raise PermissionError(13, "denied", str(path))
            return real(path)
        return call
    monkeypatch.setattr("os.scandir", refusing(os.scandir))
    monkeypatch.setattr("os.listdir", refusing(os.listdir))
    rep = host.collect()
    assert not rep["ok"] and rep["unreadable"] == ["-closed: PermissionError"]
    assert [s for s, *_ in host.usage()] == [A] and "1 transcript(s) unreadable" in host.health()["detail"]
    closed.add(str(host.out / "pack_loop"))
    with pytest.raises(su.CollectError, match="pack loop"):  # or the loop's sessions would be counted
        host.collect()


def test_a_malformed_line_is_reported_and_a_half_written_last_line_is_not(host: Host) -> None:
    host.write(A, said("m1", o=1), {"type": "assistant", "timestamp": "2026-12-20T10:00:00Z", "message": {"model": OPUS}},
               tail='{"type": "assist')
    path = host.write(B, said("m2", o=1), tail="{broken\n")
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(said("m3", o=1)) + "\n")
    rep = host.collect()
    assert rep["ok"] and rep["malformed"] == {f"-home-me-demo/{A}.jsonl": 1, f"-home-me-demo/{B}.jsonl": 1}
    assert [(s, n) for s, _, _, n, _ in host.usage()] == [(A, 1), (B, 2)]
    h = host.health()
    assert h["status"] == "warn" and "2 line(s) not counted" in h["detail"] and h["alert_key"]


def test_a_changed_count_is_no_new_notice(host: Host) -> None:
    host.write(A, said("m1", o=1), said("m2", o=1, model="claude-new-9"), tail="{broken\n")
    host.collect()
    first = host.health()
    host.write(B, said("m3", o=1), tail="{broken\n{broken\n")
    host.collect()
    again = host.health()
    assert first["detail"] != again["detail"] and first["alert_key"] == again["alert_key"] == "malformed,claude-new-9"
    host.write(B, said("m3", o=1), said("m4", o=1, model="claude-new-10"))
    host.collect()
    assert host.health()["alert_key"] != first["alert_key"]  # another problem is


@pytest.mark.parametrize("name", sorted(su.TOKENS))
def test_a_renamed_token_field_is_not_stored_as_zero(host: Host, name: str) -> None:
    renamed = said("m2", o=7)
    renamed["message"]["usage"]["new_" + name] = renamed["message"]["usage"].pop(name)
    host.write(A, said("m1", o=1), renamed)
    rep = host.collect()
    assert host.usage("messages, output") == [(1, 1)] and rep["malformed"] == {f"-home-me-demo/{A}.jsonl": 1}


@pytest.mark.parametrize("bad_split", ["not-a-dict", ["list"], True])
def test_a_non_dict_cache_creation_field_is_tolerated(host: Host, bad_split: Any) -> None:
    row = said("m1", o=5, w=10)
    row["message"]["usage"]["cache_creation"] = bad_split
    host.write(A, row)
    rep = host.collect()
    assert rep["ok"] and not rep["malformed"]
    assert host.usage("messages, output") == [(1, 5)]


def test_transcripts_without_usage_are_a_failed_collection(host: Host) -> None:
    host.write(A, said("m1", o=1))
    host.collect()
    host.write(A, {"type": "reply", "timestamp": "2026-12-20T10:00:00Z", "tokens": 5})
    with pytest.raises(su.CollectError, match="format changed"):
        host.collect(now=NOW + timedelta(days=1))
    assert host.health()["status"] == "warn" and len(host.usage()) == 1
    assert host.health(NOW + timedelta(days=su.STALE_DAYS, hours=1))["status"] == "fail"


def test_a_format_change_is_a_failure_while_old_transcripts_remain(host: Host) -> None:
    host.write(A, said("m1", o=1))
    host.collect()
    host.write(B, *({"type": "turn", "timestamp": f"2026-12-{d}T11:00:00Z"} for d in (21, 22, 23, 24)))
    later = NOW + timedelta(days=2)
    rep = host.collect(now=later)
    assert not rep["ok"] and "SILENT" in "\n".join(su.lines(rep))
    assert "format changed" in host.health(later)["detail"]
    assert host.health(NOW + timedelta(days=su.STALE_DAYS, hours=1))["status"] == "fail"
    host.write(B, said("s", "2026-12-24T11:00:00Z", model=su.SYNTHETIC))  # still an answer line, though no model's
    assert host.collect(now=later)["ok"]


def test_a_first_prompt_after_idle_days_is_no_format_change(host: Host) -> None:
    host.write(A, said("m1", o=1), {"type": "system", "timestamp": "2026-12-20T10:00:05Z"})
    host.write(B, {**asked("Good morning"), "timestamp": "2026-12-26T09:00:00Z"})
    rep = host.collect(now=datetime(2026, 12, 26, 9, 0, 1, tzinfo=UTC))
    assert rep["ok"] and not rep["silent"]


def test_a_transcript_with_no_answer_yet_is_not_silent_until_later_days_go_stale(host: Host) -> None:
    """A prompt with no answer yet is measured from its first line, not flagged because any line exists."""
    def prompt(at: datetime) -> dict[str, Any]:
        return {**asked("hello"), "timestamp": at.strftime("%Y-%m-%dT%H:%M:%SZ")}

    def collect(*ats: datetime) -> dict[str, Any]:
        host.write(A, *(prompt(at) for at in ats))
        return host.collect()

    rep = collect(NOW)  # sent today
    assert rep["ok"] and not rep["silent"] and "SILENT" not in "\n".join(su.lines(rep))
    idle = NOW - timedelta(days=su.STALE_DAYS + 2)
    rep = collect(idle, NOW)  # one later day, even past the idle threshold
    assert rep["ok"] and not rep["silent"]
    with pytest.raises(su.CollectError, match="format changed"):
        collect(idle, idle + timedelta(days=1), NOW)


def test_a_host_without_claude_code_is_no_failure(host: Host) -> None:
    rep = host.collect()  # the default install enables the timer there too
    assert rep["ok"] and "0 sessions" in "\n".join(su.lines(rep)) and host.health()["status"] == "ok"
    assert host.collect()["ok"]
    path = host.write(A, said("m1", o=1))
    host.collect()
    path.unlink()
    with pytest.raises(su.CollectError, match="none are there"):  # they were there before
        host.collect()


def test_a_gap_to_claude_codes_own_total_is_reported(host: Host) -> None:
    start = datetime(2026, 12, 20, 9, tzinfo=UTC).timestamp() * 1000

    def total(usd: float) -> dict[str, Any]:
        return {"type": "cost-state", "totalCostUSD": usd, "startTime": start, "totalDuration": 2 * 3600 * 1000}
    after = said("m2", "2026-12-20T15:00:00Z", o=5 * M)  # said after the total was written: not in it
    host.write(A, said("m1", o=M), total(20.5), after)
    host.write(B, said("b1", o=M), total(30.0))
    rep = host.collect()
    assert rep["gaps"] == [{"session": B, "claude_usd": 30.0, "est_usd": 20.0}]
    assert "1 session(s) far from" in host.health()["detail"]
    assert host.collect(now=NOW + timedelta(days=30))["gaps"] == []


def test_the_watchdog_fails_when_the_last_full_collection_is_old(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    assert host.health()["status"] == "ok"  # no Claude Code on this host
    host.write(A, said("m1", o=1))
    assert host.health()["status"] == "warn" and "never collected" in host.health()["detail"]
    host.collect()
    assert host.health()["status"] == "ok"
    assert host.health(NOW + timedelta(days=su.STALE_DAYS))["status"] == "ok"
    old = host.health(NOW + timedelta(days=su.STALE_DAYS, minutes=1))
    assert old["status"] == "fail" and old["alert_key"] == "stale" and su.STALE_DAYS <= 7
    saved = host.db.read_bytes()
    host.db.write_text("not a database, and long enough to be read as one" * 40, encoding="utf-8")
    assert host.health()["status"] == "fail" and host.health()["alert_key"] != "stale"
    host.db.write_bytes(saved)  # healthy again: the real health() is not already the stale fail
    assert host.health()["status"] == "ok"
    monkeypatch.setattr(su, "health", lambda: old)
    assert "interactive" in watchdog.CHECKS
    # alert_key "stale" is only on the patched dict; a runner that ignores the patch stays "ok"
    assert [(c.name, c.status, c.alert_key) for c in watchdog.RUNNERS["interactive"]()] == [
        ("interactive", "fail", "stale")]


def test_a_store_never_created_fails_once_transcripts_have_waited(host: Host) -> None:
    path = host.write(A, said("m1", o=1))
    for days, status in ((su.STALE_DAYS - 0.1, "warn"), (su.STALE_DAYS + 0.1, "fail")):
        at = (NOW - timedelta(days=days)).timestamp()
        os.utime(path, (at, at))
        assert host.health()["status"] == status and "never collected" in host.health()["detail"]


def test_the_command_exits_1_on_an_unreadable_transcript(
        host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import cli

    host.write(A, said("m1", o=M))
    bad = host.write(B, said("m2", o=M))
    real = Path.open

    def refuse(self: Path, *a: Any, **k: Any) -> Any:
        if self == bad:
            raise PermissionError(13, "denied")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "open", refuse)
    monkeypatch.setattr(su, "transcripts_root", lambda: host.root)
    monkeypatch.setenv("AI_AUDIT_SESSION_USAGE_DB", str(host.db))
    monkeypatch.setattr(sys, "argv", ["ai-audit", "session-usage", "collect", "--dry-run"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1 and not host.db.exists()
    assert f"UNREADABLE -home-me-demo/{B}.jsonl" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["ai-audit", "session-usage", "collect"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1 and "1 transcript(s) unreadable" in host.health()["detail"]


def test_messages_after_cutoff_are_not_counted(host: Host) -> None:
    cutoff = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    host.write(A, said("m1", "2026-12-21T10:00:00.000Z", o=10),
               said("m2", "2026-12-21T14:00:00.000Z", o=20),
               said("m3", "2026-12-22T10:00:00.000Z", o=30))
    s = su.scan(host.root, now=cutoff)
    assert set(s.messages) == {"m1"}
    assert s.last_answer == datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
    assert s.days == {date(2026, 12, 21)}
    assert s.last_line == datetime(2026, 12, 21, 10, 0, tzinfo=UTC)

    host.collect(now=cutoff)
    assert host.usage() == [(A, "2026-12-21", "main", 1, 10)]

    host.collect(now=NOW)
    assert host.usage() == [(A, "2026-12-21", "main", 2, 30), (A, "2026-12-22", "main", 1, 30)]


@pytest.mark.parametrize(("worktree", "where"), [("..", "parent"), (".", "root")])
def test_a_cut_short_line_whose_worktree_is_a_dot_folder_names_no_session_outside_its_folder(
        host: Host, monkeypatch: pytest.MonkeyPatch, worktree: str, where: str) -> None:
    """A worktree of ``..`` is the transcripts root's parent and ``.`` the root itself: one transcript in either is
    not the cut-short session's."""
    monkeypatch.setattr(su, "transcripts_root", lambda: host.root)
    host.root.mkdir(parents=True, exist_ok=True)
    folder = host.root.parent if where == "parent" else host.root
    (folder / f"{LOOP}.jsonl").write_text(json.dumps(said("l1", o=9)) + "\n", encoding="utf-8")
    (host.out / "pack_loop").mkdir(parents=True)
    (host.out / "pack_loop" / "2026-12-20.jsonl").write_text(
        '{"worktree": "' + worktree + '", "session_id": "cu', encoding="utf-8")
    with pytest.raises(su.CollectError, match="cut short"):  # the line names no session it can trust: say so
        su.own_sessions(host.out, host.ledger)


def test_an_existing_store_an_older_version_left_looser_is_tightened_to_0600(host: Host) -> None:
    """The mode in os.open applies only on creation: a store left 0644 must be made private on the next collection."""
    host.write(A, said("m1", o=1))
    host.db.parent.mkdir(parents=True, exist_ok=True)
    host.db.touch()
    os.chmod(host.db, 0o644)
    assert host.collect()["ok"]
    assert os.stat(host.db).st_mode & 0o777 == 0o600
