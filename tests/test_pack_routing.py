"""Packs are filed where the fix lives (#346): an invariants finding about the auditor's architecture rules is
ai-code-auditor's, whichever repo it describes."""
from __future__ import annotations

from auditor import agent_pack as ap


def _build(finding: dict, mission: str = "invariants", repo: str = "argus-cortex"):
    return ap.build_pack_from_worker_finding(finding, repo=repo, repo_path="", mission=mission, run_id="r", task_id="t")


def test_a_finding_about_the_auditors_rules_is_filed_against_the_auditor() -> None:
    finding = {"id": "ACI-001", "rule": "call_graph_rules.allowed_calls / service_roles", "severity": "HIGH",
               "title": "argus-cortex is declared a library but is wired as an HTTP call target"}
    pack = _build(finding)
    assert pack.repo["name"] == "ai-code-auditor" and pack.location["file_path"] == "config/architecture_rules.yaml"
    assert pack.governance["describes_repo"] == "argus-cortex"
    # citing the rules file routes it too
    assert _build({"file": "config/architecture_rules.yaml", "title": "x"}).repo["name"] == "ai-code-auditor"


def test_a_finding_in_the_repos_own_code_stays_the_repos() -> None:
    cited = _build({"file": "src/argus_cortex/client.py", "title": "service_roles say library but this calls out"})
    assert cited.repo["name"] == "argus-cortex" and "describes_repo" not in cited.governance
    other_mission = _build({"title": "service_roles mismatch"}, mission="security")
    assert other_mission.repo["name"] == "argus-cortex"
    plain = _build({"title": "a cross-repo call with no rule named"})
    assert plain.repo["name"] == "argus-cortex"
    # the auditor's own invariants are already where they belong
    own = _build({"title": "service_roles"}, repo="ai-code-auditor")
    assert own.repo["name"] == "ai-code-auditor" and "describes_repo" not in own.governance


def test_a_profile_run_never_routes_to_the_suites_auditor(monkeypatch) -> None:
    from auditor import profile

    monkeypatch.setattr(profile, "active", lambda: object())
    assert _build({"rule": "service_roles", "title": "x"}).repo["name"] == "argus-cortex"
