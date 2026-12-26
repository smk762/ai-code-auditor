from auditor import session_archive


def test_scrub_lines_empty() -> None:
    assert session_archive._scrub_lines([], [], 0.0) == []
