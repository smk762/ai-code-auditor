from __future__ import annotations

from collections import Counter

from auditor import dropped_findings
from auditor.contracts import Finding


def dedupe_findings(findings: list[Finding]) -> list[Finding]:
    seen: dict[tuple[str, str, int, str], str] = {}
    deduped: list[Finding] = []
    for finding in findings:
        key = (finding.file_path, finding.type, finding.line, finding.title.lower())
        if key in seen:
            dropped_findings.duplicate(finding, seen[key])  # recorded, with the finding it repeats (#166)
            continue
        seen[key] = finding.id
        finding.validate()
        deduped.append(finding)
    dropped_findings.dedupe(len(findings), len(deduped))
    return deduped


def severity_counts(findings: list[Finding]) -> dict[str, int]:
    counter = Counter(f.severity for f in findings)
    return {k: counter.get(k, 0) for k in ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")}
