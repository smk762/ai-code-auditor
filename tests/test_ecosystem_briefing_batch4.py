"""ecosystem_briefing: test suites and fixtures never feed the repo's endpoint list."""
from __future__ import annotations

from auditor import ecosystem_briefing as eb


def test_endpoints_from_tests_and_fixtures_are_left_out(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "api.py").write_text('@app.get("/health")\n')
    for d in ("tests", "test", "fixtures", "app/tests"):
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
        (tmp_path / d / "helpers.py").write_text('@app.get("/admin")\nr = "GET /alpha"\n')
    (tmp_path / "app" / "test_api.py").write_text('@app.get("/a")\n')
    assert eb._discover_repo_endpoints(tmp_path) == ["GET /health"]


def test_a_link_that_leads_nowhere_or_out_of_the_repo_does_not_cost_the_briefing(tmp_path):
    """The scan skips such links (repo_scanner.scan_repo); the briefing read them, and a dangling one raised."""
    repo, outside = tmp_path / "repo", tmp_path / "outside.py"
    repo.mkdir()
    outside.write_text('@app.get("/not-this-repo")\n')
    (repo / "api.py").write_text('@app.get("/health")\n')
    (repo / "dangling.py").symlink_to("gone.py")
    (repo / "loop.py").symlink_to("loop.py")
    (repo / "out.py").symlink_to(outside)
    (repo / "inside.py").symlink_to("api.py")
    assert "Exposes endpoints: GET /health" in eb.build_repo_briefing("x", repo).splitlines()


def test_a_file_that_cannot_be_read_does_not_cost_the_briefing(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("")
    (tmp_path / "b.py").write_text('@app.get("/health")\n')
    real = eb.discover_api_endpoints

    def read(path):
        if path.name == "a.py":
            raise PermissionError(13, "Permission denied")
        return real(path)

    monkeypatch.setattr(eb, "discover_api_endpoints", read)
    assert "Exposes endpoints: GET /health" in eb.build_repo_briefing("x", tmp_path).splitlines()
