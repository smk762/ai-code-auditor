"""auditor/authority_log.py: a damaged suspension or grant log never leaves more authority than the whole one."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from auditor import authority_log, autonomy, merge_grants, suspension, tag_grants

REASON = "a reason of at least twenty characters"
TORN = b'{"action": "suspend", "id": "cut-sh'
DAMAGE = [TORN, TORN + b"\n", b"\xff\n", b"\0\0\0\0\n", b"[1]\n", b"null\n", b"}\n",
          # JSON objects that are no row of any of the three logs: the fold would pass over them
          b"{}\n", b'{"action": "suspenc", "id": "x"}\n', b'{"action": "suspend"}\n', b'{"action": "resume", "id": "x"}\n',
          b'{"action": "revoke", "id": "x"}\n', b'{"action": ["grant"], "id": "x"}\n']


def _expires() -> datetime:
    return datetime.now(UTC) + timedelta(days=3)


def _merge_grant(out: Path) -> dict:
    return merge_grants.add(agent="*", repos=["demo"], reason=REASON, by="owner", expires=_expires(), output_dir=out)


def _tag_grant(out: Path) -> dict:
    return tag_grants.add(repo="demo", level="nightly", reason=REASON, by="owner", expires=_expires(), output_dir=out)


def test_a_suspension_written_after_a_torn_line_holds(tmp_path: Path) -> None:
    (tmp_path / suspension.LOG_NAME).write_bytes(TORN)
    row = suspension.suspend(reason=REASON, repo="demo", output_dir=tmp_path)
    assert row["id"] in {s["id"] for s in suspension.active(tmp_path)}


@pytest.mark.parametrize("damage", DAMAGE)
def test_a_damaged_suspension_log_suspends_everything(tmp_path: Path, damage: bytes) -> None:
    (tmp_path / suspension.LOG_NAME).write_bytes(damage)
    sus = suspension.covering("any-repo", "any-class", "cursor", output_dir=tmp_path)
    assert sus is not None and sus["id"] == suspension.UNREADABLE
    assert f"{suspension.LOG_NAME} has a line that can't be read (1)" in sus["reason"]
    d = autonomy.decide("any-repo", agent="cursor", output_dir=tmp_path)
    assert d.rank == "report" and suspension.UNREADABLE in d.reason


def test_only_a_repair_lifts_it(tmp_path: Path) -> None:
    log = tmp_path / suspension.LOG_NAME
    log.write_bytes(TORN + b"\n")
    now = datetime.now(UTC).isoformat()
    green = {"at": now, "gates": [{"id": "g", "op": "<=", "threshold": 0, "status": "pass"}]}
    with pytest.raises(suspension.ResumeRefused, match="repair it"):
        suspension.resume(suspension.UNREADABLE, reason=REASON, gates_report=green, output_dir=tmp_path)
    assert suspension.active(tmp_path)
    log.write_bytes(b"")
    assert suspension.active(tmp_path) == []
    # nor may resuming another suspension report success while the damage still suspends its scope
    row = suspension.suspend(reason=REASON, repo="demo", output_dir=tmp_path)
    whole = log.read_bytes()
    log.write_bytes(damaged := whole + TORN + b"\n")
    green["at"] = datetime.now(UTC).isoformat()
    with pytest.raises(suspension.ResumeRefused, match="everything stays suspended"):
        suspension.resume(row["id"], reason=REASON, gates_report=green, output_dir=tmp_path)
    assert log.read_bytes() == damaged
    log.write_bytes(whole)
    suspension.resume(row["id"], reason=REASON, gates_report=green, output_dir=tmp_path)
    assert suspension.active(tmp_path) == []


@pytest.mark.parametrize("scope", ["", ', "repo": null', ', "finding_class": ""', ', "agent": null, "by": null'])
def test_a_suspension_with_an_empty_scope_covers_everything(tmp_path: Path, scope: str) -> None:
    (tmp_path / suspension.LOG_NAME).write_text('{"action": "suspend", "id": "by-hand"' + scope + "}\n", encoding="utf-8")
    sus = suspension.covering("any-repo", "any-class", "cursor", output_dir=tmp_path)
    assert sus is not None and sus["id"] == "by-hand" and sus["by"] == ""


@pytest.mark.parametrize("scope", [', "repo": ["demo"]', ', "repo": " "'])
def test_a_suspension_with_a_blank_or_non_string_scope_fails_closed_over_everything(
    tmp_path: Path, scope: str
) -> None:
    """Hand-edited suspension rows with whitespace-only or non-string scope values fall back to ``*``
    in ``suspension.active`` so a malformed narrower scope fails closed over all repos."""
    (tmp_path / suspension.LOG_NAME).write_text('{"action": "suspend", "id": "by-hand"' + scope + "}\n", encoding="utf-8")
    sus = suspension.covering("any-repo", "any-class", "cursor", output_dir=tmp_path)
    assert sus is not None and sus["id"] == "by-hand" and sus["repo"] == suspension.ANY and sus["by"] == ""


@pytest.mark.parametrize("damage", DAMAGE)
@pytest.mark.parametrize(("module", "give"), [(merge_grants, _merge_grant), (tag_grants, _tag_grant)])
def test_a_damaged_grant_log_grants_nothing_and_takes_no_new_row(tmp_path: Path, damage: bytes, module, give) -> None:
    g = give(tmp_path)
    assert [x["id"] for x in module.live(tmp_path)] == [g["id"]]
    log = tmp_path / module.LOG_NAME
    log.write_bytes(whole := log.read_bytes() + damage)
    assert module.live(tmp_path) == []
    # neither may report success: a new grant would not count, and after the repair the old one is live again
    with pytest.raises(merge_grants.GrantError, match="a person must repair it"):
        give(tmp_path)
    with pytest.raises(merge_grants.GrantError, match="a person must repair it"):
        module.revoke(g["id"], reason=REASON, by="owner", output_dir=tmp_path)
    assert log.read_bytes() == whole


def test_the_nightly_step_tells_someone_the_log_is_damaged(tmp_path: Path, monkeypatch) -> None:
    """Such a log suspends everything with no row written, so nothing else sends a notice."""
    sent: list[dict] = []
    monkeypatch.setattr("conductor.webhook.notify_extra_targets", lambda *, status: sent.append(status) or [])
    (tmp_path / "trust_eval.json").write_text('{"gates": []}', encoding="utf-8")
    assert suspension.auto_suspend_quietly(tmp_path) == "no zero-tolerance breach" and sent == []
    (tmp_path / suspension.LOG_NAME).write_bytes(TORN)
    assert suspension.UNREADABLE in suspension.auto_suspend_quietly(tmp_path)
    [status] = sent
    assert "a person must repair it" in status["summary"] and "autonomy resume" not in status["summary"]


def test_a_failed_notice_never_stops_the_nightly_step(tmp_path: Path, monkeypatch) -> None:
    def boom(**_kw: object) -> None:
        raise RuntimeError("webhook down")

    monkeypatch.setattr("conductor.webhook.notify_extra_targets", boom)
    (tmp_path / suspension.LOG_NAME).write_bytes(TORN)
    assert suspension.UNREADABLE in suspension.auto_suspend_quietly(tmp_path)  # no trust_eval.json either


def test_a_line_completed_with_only_its_id_is_still_listed(tmp_path: Path, monkeypatch, capsys) -> None:
    """The repair completes a cut line by hand. One short of a field covers everything, and the list must show it."""
    import cli

    (tmp_path / suspension.LOG_NAME).write_bytes(TORN + b'"}\n')
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["ai-audit", "autonomy", "suspensions"])
    cli.main()
    assert "cut-sh  */*/*" in capsys.readouterr().out


def test_no_log_is_an_empty_one_and_an_unopenable_one_is_damaged(tmp_path: Path) -> None:
    assert authority_log.read(tmp_path / "none.jsonl", {}) == authority_log.Log()
    (tmp_path / suspension.LOG_NAME).mkdir()  # opening it fails
    (tmp_path / merge_grants.LOG_NAME).mkdir()
    assert suspension.active(tmp_path)[0]["id"] == suspension.UNREADABLE
    assert merge_grants.live(tmp_path) == []
    with pytest.raises(merge_grants.GrantError, match="a person must repair it, then try again"):
        _merge_grant(tmp_path)


@given(cut=st.integers(min_value=0))
def test_cutting_the_log_anywhere_never_lifts_the_next_suspension(tmp_path_factory, cut: int) -> None:
    """A crash can cut the last row at any byte. Whatever is left, the suspension recorded next is in force."""
    out = tmp_path_factory.mktemp("log")
    suspension.suspend(reason=REASON, repo="first", output_dir=out)
    log = out / suspension.LOG_NAME
    data = log.read_bytes()
    log.write_bytes(data[:cut % (len(data) + 1)])
    row = suspension.suspend(reason=REASON, repo="second", output_dir=out)
    assert row["id"] in {s["id"] for s in suspension.active(out)}


def test_the_trust_pages_show_an_unreadable_log(tmp_path: Path) -> None:
    from auditor import trust_status

    (tmp_path / suspension.LOG_NAME).write_bytes(TORN)
    body = trust_status.build(tmp_path)
    assert body["suspensions_active"] == 1


def test_the_code_that_reads_and_writes_the_logs_is_merge_policy() -> None:
    assert autonomy.policy_reason(["auditor/authority_log.py"]) and autonomy.policy_reason(["auditor/fsutil.py"])
