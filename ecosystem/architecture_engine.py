from __future__ import annotations

from auditor.contracts import RuleViolation
from ecosystem.arch_contracts import Dependencies, evaluate_rule
from ecosystem.graph_builder import GraphBuilder


class ArchitectureEngine:
    """Evaluates the rules. Role rules (``forbid``) run over *dependencies*, the repo-to-repo
    imports of this run (``arch_contracts.repo_dependencies``)."""

    def __init__(self, graph: GraphBuilder, rules: dict, dependencies: Dependencies | None = None):
        self.graph = graph
        self.rules = rules.get("rules", [])
        self.service_roles = rules.get("service_roles", [])
        self.dependencies = dependencies or {}

    def evaluate(self) -> list[RuleViolation]:
        violations: list[RuleViolation] = []
        for rule in self.rules:
            violations.extend(evaluate_rule(rule, self.service_roles, self.dependencies))
        return violations
