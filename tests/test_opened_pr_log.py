from auditor.opened_pr_log import kept


HEAD = "ab" * 20


def _row(pr: object) -> dict:
    return {
        "kind": "record",
        "pr": pr,
        "head": HEAD,
        "agent": "cursor:grok-4.7",
        "repo": "lantern",
        "at": "2025-01-01T00:00:00Z",
    }


def test_boolean_pr_is_not_kept_as_a_record() -> None:
    assert kept(_row(True)) is None
    assert kept(_row(False)) is None


def test_integer_pr_is_kept_as_a_record() -> None:
    assert kept(_row(7))["pr"] == 7
