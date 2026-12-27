"""Ruleset ``ref_name`` patterns: GitHub's ``**`` crosses ``/``; a single ``*`` does not.

A protection ruleset written ``refs/heads/**`` (or ``refs/tags/**``) must apply to nested refs. Treating each
``*`` as ``[^/]*`` skips those rulesets, and the tag gate then treats the ref as unprotected.
"""
from __future__ import annotations

from auditor import merge_enforcement


def _hub(include: tuple[str, ...]):
    ruleset = {"id": 1, "name": "tags", "target": "tag", "enforcement": "active",
               "conditions": {"ref_name": {"include": list(include), "exclude": []}},
               "rules": [{"type": t} for t in ("creation", "update", "deletion")],
               "bypass_actors": [{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}]}

    class Hub:
        def get(self, path: str):
            if path.startswith("/repos/owner/demo/rulesets?"):
                return 200, [{k: ruleset[k] for k in ("id", "name", "target", "enforcement")}]
            if path.startswith("/repos/owner/demo/rulesets/1"):
                return 200, ruleset
            return 404, {}

    return Hub()


def test_double_star_ruleset_covers_nested_refs(monkeypatch) -> None:
    """``refs/heads/**`` matches a nested branch; a tag ruleset ``refs/tags/**`` covers a nested tag. ``*`` does not."""
    monkeypatch.setattr(merge_enforcement, "TAG_SAMPLES", {
        "nightly-*": ("nightly-2026-01-01",),
        "v*": ("v1.2.3", "v1.2.3/nested"),
    })
    # the gate: ** must cross / or the nested tag is skipped and the ruleset does not restrict
    covered = merge_enforcement.check_tags("demo", "owner/demo", _hub(("refs/tags/**",)))
    assert covered["status"] == "restricted", covered
    # a lone * still stops at /: the same nested tag is not covered
    skipped = merge_enforcement.check_tags("demo", "owner/demo", _hub(("refs/tags/*",)))
    assert skipped["status"] == "open" and any(m["pattern"] == "v*" for m in skipped["missing"]), skipped
    # GitHub's ruleset contract for branches, the pattern the finding names
    assert merge_enforcement.ref_matches("refs/heads/**", "refs/heads/feature/x")
    assert merge_enforcement.ref_matches("refs/heads/**", "refs/heads/feature/login/extra")
    assert merge_enforcement.ref_matches("refs/heads/**", "refs/heads/main")
    assert merge_enforcement.ref_matches("refs/heads/**", "refs/heads/")
    assert not merge_enforcement.ref_matches("refs/heads/**", "refs/heads")
    assert not merge_enforcement.ref_matches("refs/heads/**", "refs/tags/feature/x")
    assert merge_enforcement.ref_matches("refs/heads/*", "refs/heads/main")
    assert not merge_enforcement.ref_matches("refs/heads/*", "refs/heads/feature/x")
    assert merge_enforcement.ref_matches("refs/heads/feature/*", "refs/heads/feature/x")
    assert not merge_enforcement.ref_matches("refs/heads/feature/*", "refs/heads/feature/x/y")
    # ** is consumed before a following single *, which still stops at /
    assert merge_enforcement.ref_matches("refs/heads/**/release-*", "refs/heads/team/foo/release-1")
    assert not merge_enforcement.ref_matches("refs/heads/**/release-*", "refs/heads/team/foo/release-1/extra")
    # **/ matches zero directories too, so an exclude written that way still excludes a top-level tag
    assert merge_enforcement.ref_matches("refs/heads/**/release-*", "refs/heads/release-1")
    assert merge_enforcement.ref_matches("refs/tags/**/v*", "refs/tags/v1.2.3")
    # [...] is a character class, never crossing /
    assert merge_enforcement.ref_matches("refs/tags/v[0-9]*", "refs/tags/v1.2.3")
    assert not merge_enforcement.ref_matches("refs/tags/v[0-9]*", "refs/tags/vx")
    assert merge_enforcement.ref_matches("refs/tags/v[!0-9]*", "refs/tags/vx")
    assert not merge_enforcement.ref_matches("refs/tags/v[!0-9]", "refs/tags/v/")
    assert merge_enforcement.ref_matches("refs/tags/v?", "refs/tags/v1")
    assert not merge_enforcement.ref_matches("refs/tags/v?", "refs/tags/v1/2")
    assert merge_enforcement.ref_matches("~ALL", "refs/heads/feature/x")


def test_negated_class_starting_with_dash_is_not_a_range(monkeypatch) -> None:
    """``[!-z]`` excludes only ``-`` and ``z``, not every character from ``/`` up to ``z``.

    A negated body is emitted with the ``/`` the class must never match in front of it, so a body starting with
    ``-`` used to read as the range ``/-z`` and the pattern matched almost nothing: a ruleset whose include names
    such a class was read as not covering the tag, and the tag gate called the tag unprotected.
    """
    assert merge_enforcement.ref_matches("refs/tags/[!-z]", "refs/tags/a")
    assert not merge_enforcement.ref_matches("refs/tags/[!-z]", "refs/tags/z")
    assert not merge_enforcement.ref_matches("refs/tags/[!-z]", "refs/tags/-")
    assert not merge_enforcement.ref_matches("refs/tags/[!-z]", "refs/tags/")
    # a leading '-' in a plain class is literal too
    assert merge_enforcement.ref_matches("refs/tags/[-z]", "refs/tags/-")
    assert not merge_enforcement.ref_matches("refs/tags/[-z]", "refs/tags/a")
    # through the gate: the include covers both tag samples, so nothing is reported missing
    monkeypatch.setattr(merge_enforcement, "TAG_SAMPLES", {
        "nightly-*": ("a",),
        "v*": ("b",),
    })
    covered = merge_enforcement.check_tags("demo", "owner/demo", _hub(("refs/tags/[!-z]",)))
    assert covered["status"] == "restricted", covered


def test_github_read_hub_refuses_oversized_response(monkeypatch) -> None:
    import io

    from auditor import http_open

    class _OversizedResp(io.BytesIO):
        status = 200
        headers = {"content-length": str(10 * 1024 * 1024)}

    monkeypatch.setattr(
        http_open,
        "urlopen",
        lambda *a, **k: _OversizedResp(b"[]"),
    )
    hub = merge_enforcement.GitHubReadHub(token="t")
    assert hub.get("/repos/o/d/rulesets") == (0, {})
