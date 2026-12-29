"""The trust policy: its rules, the merge route's and the tag route's conditions (``auditor/trust_policy.py``)."""
from __future__ import annotations

from typing import Any, Literal

from auditor.api_models import Shape
from auditor.api_models.trust import Pin, TagGrant, TagLevel


class Sourced(Shape):
    source: str


class TextItem(Sourced):
    text: str


class RuleItem(Sourced):
    rule: str


class RuleInForce(RuleItem):
    applies: bool
    key: str | None = None


class CodeRule(RuleItem):
    code: str


class TierRule(Sourced):
    tier: str
    severities: list[str]
    n: int
    failure_rate_bound: float
    tolerance: float | None = None
    meaning: str


class IdentityRule(Sourced):
    where: str
    how: str


class EvidenceKind(Sourced):
    kind: str
    needs: str


class Setting(Sourced):
    key: str
    value: str | int | float | bool | list[Any] | dict[str, Any] | None
    meaning: str


class Defines(Shape):
    unit: TextItem
    tiers: list[TierRule]
    identity: list[IdentityRule]
    harm: list[RuleInForce]
    effectiveness: list[RuleInForce]
    evidence_kinds: list[EvidenceKind]
    settings: list[Setting]


class StartRank(Sourced):
    rank: str


class Predecessor(RuleItem):
    new: str
    replaces: str


class Earned(Shape):
    start: StartRank
    earn: list[RuleItem]
    demote: list[RuleItem]
    predecessors: list[Predecessor]
    predecessor_rule: RuleItem
    cost: str
    schedule: str


class RankRule(Sourced):
    rank: str
    order: int
    level: str
    permits: str
    marks: list[str]
    reached: str


class ScopeRule(Sourced):
    scope: str
    permits: str


class WorkRoute(Sourced):
    method: str
    route: str


class ModelScope(Sourced):
    model: str
    max_scope: str


class Tokens(Shape):
    scopes: list[ScopeRule]
    work_routes: list[WorkRoute]
    max_scope_by_model: list[ModelScope]
    unlisted_model: str


class ModelRule(Sourced):
    when: str
    tier: str
    models: list[str]
    agents: list[str]
    max_token_scope: list[str]
    comparison: str | None = None


class SplitArm(Sourced):
    agent: str
    model: str
    share_pct: float | None
    stop: str | None
    night_budget_usd: float | None
    max_token_scope: str
    outside: bool


class Split(Sourced):
    name: str
    tier: str
    salt: str
    deal: str
    start: str | None
    covers_pct: float
    rule: str
    note: str
    sample: str | None
    sample_per_arm: dict[str, int] | None
    in_use: bool  # False: task routing deals its packs now (config/routing.yaml)
    arms: list[SplitArm]


class ModelTiers(Shape):
    rules: list[ModelRule]
    task_routing: bool  # on: the rules are config/routing.yaml's
    comparisons: list[Split]
    comparisons_source: str
    comparisons_page: str
    security_title_pattern: str
    note: str


class RuleUnlocks(Shape):
    ranks: list[RankRule]
    tokens: Tokens
    model_tiers: ModelTiers


class ActiveSuspension(Shape):
    action: str
    id: str
    at: str
    repo: str
    finding_class: str
    agent: str
    reason: str
    by: str
    gates: list[str] | None = None


class Suspensions(RuleItem):
    active: list[ActiveSuspension]


class Pins(RuleItem):
    entries: list[Pin]


class Sensitive(RuleItem):
    classes: list[str]
    security_classes: list[str]
    paths: list[str]
    title_patterns: list[str]
    security_title_pattern: str
    cap: str


class PolicyPaths(RuleItem):
    paths: list[str]
    cap: str


class MergeCap(Sourced):
    when: str
    cap: str


class RuleOverrides(Shape):
    suspensions: Suspensions
    config_overrides: Pins
    sensitive: Sensitive
    policy_paths: PolicyPaths
    merge_caps: list[MergeCap]


class PolicyRules(Shape):
    generated_at: str
    profile: str | None
    defines: Defines
    earned: Earned
    unlocks: RuleUnlocks
    overrides: RuleOverrides


class MergeCredential(RuleItem):
    kind: Literal["none", "static_token", "app", "misconfigured"]
    set: bool
    text: str
    problem: str | None
    setting: str
    permissions: dict[str, str] | None
    identity: str | None


class MergeRoute(RuleItem):
    route: str
    conditions: list[CodeRule]
    credential: MergeCredential
    method: str
    base: str
    not_previewed: list[str]


class PolicyMerge(Shape):
    merge_route: MergeRoute
    merge_grants: RuleItem


class TagCondition(CodeRule):
    levels: list[str]


class TagRoute(RuleItem):
    route: str
    decide: str
    levels: list[TagLevel]
    conditions: list[TagCondition]
    rc_age_nights: int
    next_version: dict[str, str]
    trust_max_age_hours: float


class LiveTagGrants(RuleItem):
    live: list[TagGrant]
    levels: list[TagLevel]


class PolicyTag(Shape):
    tag_route: TagRoute
    tag_grants: LiveTagGrants
