"""Regression tests for reporter audit packs."""
from __future__ import annotations

from pathlib import Path

from auditor.contracts import Finding, RuleViolation
from auditor.reporter import (
    write_architecture_violations,
    write_nightly_repo_report,
    write_security_report,
)


def test_unknown_rule_violations_are_listed_in_the_markdown(tmp_path: Path) -> None:
    vs = [RuleViolation(rule_name="brand_new_rule", violating_path="argus-x/x.py", entities=["argus-x"],
                        evidence="why it broke", severity="LOW"),
          RuleViolation(rule_name="service_boundary", violating_path="a -> b", entities=["a", "b"], evidence="e")]
    md = write_architecture_violations(vs, str(tmp_path)).read_text()
    assert "- Total violations: 2" in md
    assert "  - Other violations: 1" in md
    assert "## Other Violations" in md and "### brand_new_rule" in md and "why it broke" in md


def test_only_unknown_rules_still_get_a_section(tmp_path: Path) -> None:
    vs = [RuleViolation(rule_name="typo_rule", violating_path="p", entities=[], evidence="e")]
    md = write_architecture_violations(vs, str(tmp_path)).read_text()
    assert "### typo_rule" in md
    assert "No architecture violations detected" not in md


def test_finding_text_adds_no_line_heading_or_html_to_the_reports(tmp_path: Path) -> None:
    """The fields quote scanned code and a model: a newline in one forged a field or a whole finding."""
    f = Finding(id="1", repo="r", type="security", severity="HIGH", file_path="a`b\n.py", line=3,
                title="Bad\n### Forged finding", source="llm", evidence="e", description="x <img src=y>\n- Severity: LOW\r\n# Top",
                recommendation="use `Map<K, V>`, not \\`<b>`")
    md = write_nightly_repo_report([f], str(tmp_path)).read_text(encoding="utf-8")
    lines = md.splitlines()
    assert [ln for ln in lines if ln.startswith("### ")] == ["### Bad ### Forged finding"]
    assert [ln for ln in lines if ln.startswith("- Severity:")] == ["- Severity: HIGH"]
    assert "- File: `a'b .py`:3" in lines
    assert "- Description: x &lt;img src=y> - Severity: LOW # Top" in lines
    # a code span shows its text as written; an escaped backtick opens none
    assert "- Recommendation: use `Map<K, V>`, not \\`&lt;b>`" in lines
    sec = write_security_report([f], str(tmp_path)).read_text(encoding="utf-8").splitlines()
    assert sec[-1] == "- [HIGH] r `a'b .py`:3 - Bad ### Forged finding" and len(sec) == 5
