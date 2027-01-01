"""The server labelling agent PRs (#1456): which labels a PR's facts earn, and putting them on.

The vocabulary, what each label means, how a pack's evidence reads and the REST calls are in
:mod:`auditor.pr_labels`, which the loops import. This module reads what that needs from autonomy and merge trust:
:func:`sensitive` (the ``touches-*`` labels), :func:`wanted` (one PR's verdict), :func:`label_pr` and :func:`sweep`.
It is kept apart so the loops that hand PRs over (``pack_loop``, ``awaiting_evidence``) import no merge-trust code.
"""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from auditor import protected_paths
from auditor.pr_labels import (
    NEEDS_HUMAN,
    TOUCHES_AUTH,
    TOUCHES_DATA_DELETION,
    TOUCHES_HARNESS,
    TOUCHES_MIGRATIONS,
    TOUCHES_PAYMENTS,
    TOUCHES_SECRETS,
    TOUCHES_SECURITY,
    TOUCHES_WORKFLOWS,
    PackEvidence,
    Verdict,
    apply,
    draft_reasons,
    enabled,
    evidence,
    plan,
)

logger = logging.getLogger(__name__)

# Every sensitive path glob in config/autonomy.yaml maps to a label here (a test holds this): one added there without
# a label still makes needs-human, through the touches-security fallback.
SENSITIVE_PATH_LABEL: dict[str, str] = {
    "*migrations/*": TOUCHES_MIGRATIONS, "*alembic/*": TOUCHES_MIGRATIONS, "*.sql": TOUCHES_MIGRATIONS,
    "*auth*": TOUCHES_AUTH,
    "*secret*": TOUCHES_SECRETS, "*credential*": TOUCHES_SECRETS, "*.env*": TOUCHES_SECRETS,
    "*payment*": TOUCHES_PAYMENTS, "*billing*": TOUCHES_PAYMENTS, "*invoice*": TOUCHES_PAYMENTS,
    "*stripe*": TOUCHES_PAYMENTS, "*checkout*": TOUCHES_PAYMENTS,
}
CLASS_LABEL = {"secret_exposure": TOUCHES_SECRETS, "fail_open": TOUCHES_AUTH}
_AUTH_WORD = re.compile(r"^(auth\w*|login|permissions?|privilege\w*|role checks?|csrf|signatures?|replay)$", re.I)
_SECRET_WORD = re.compile(r"^(password|credential\w*|secrets?|tokens?)$", re.I)
WORKFLOW_PATHS = (".github/workflows/*", ".github/actions/*")
# What steers the agents, beyond autonomy.POLICY_PATHS, which counts too.
HARNESS_PATHS = protected_paths.AGENT_TEXT


def _hit(path: str, globs: Iterable[str]) -> str:
    p = path.strip().removeprefix("./").lower()
    return next((g for g in globs if fnmatch.fnmatch(p, g.lower())), "")


def sensitive(paths: Sequence[str], title: str, classes: Iterable[str] = (), pack_titles: Iterable[str] = (),
              *, cfg: Any = None, kept_tests: Iterable[str] = ()) -> dict[str, str]:
    """``{touches-* label: why}`` for a change. *kept_tests* as in ``autonomy.sensitive_reason``, and by the same rule
    (``autonomy.named_only``). When autonomy's ``sensitive_reason`` holds the change sensitive, the
    result is never empty: a rule no label names still gives ``touches-security``."""
    from auditor import autonomy, risk

    cfg = cfg or autonomy.load_config()
    classes, pack_titles, kept_tests = [c for c in classes if c], list(pack_titles), frozenset(kept_tests)
    got: dict[str, str] = {}

    def put(label: str, why: str) -> None:
        got.setdefault(label, why)

    for c in classes:
        if c in CLASS_LABEL:
            put(CLASS_LABEL[c], f"finding class {c}")
        elif c in risk.SECURITY_CLASSES or c in cfg.sensitive_classes:
            put(TOUCHES_SECURITY, f"finding class {c}")
    spared = autonomy.named_only(cfg, classes, paths, pack_titles, kept_tests)
    for p in paths:
        if p in spared:  # no other rule names it either
            continue
        if g := _hit(p, cfg.sensitive_paths):
            put(SENSITIVE_PATH_LABEL.get(g, TOUCHES_SECURITY), f"{p} matches {g}")
        if g := _hit(p, WORKFLOW_PATHS):
            put(TOUCHES_WORKFLOWS, f"{p} matches {g}")
        if g := _hit(p, (*autonomy.POLICY_PATHS, *HARNESS_PATHS)):
            put(TOUCHES_HARNESS, f"{p} matches {g}")
    for t in [] if spared and spared.issuperset(paths) else [title, *pack_titles]:
        if pat := next((x for x in cfg.sensitive_titles if x.search(t or "")), None):
            put(TOUCHES_DATA_DELETION, f"title matches {pat.pattern[:60]}")
        if word := risk.security_title(t):
            label = (TOUCHES_AUTH if _AUTH_WORD.match(word) else TOUCHES_SECRETS if _SECRET_WORD.match(word)
                     else TOUCHES_SECURITY)
            put(label, f"title says {word!r}")
    if not got and (why := autonomy.sensitive_reason(cfg, classes, paths, title, pack_titles=pack_titles,
                                                    kept_tests=kept_tests)):
        put(TOUCHES_SECURITY, why)
    return got


# ── one PR ───────────────────────────────────────────────────────────────────

def _once(fetch: Callable[[str, int], dict[str, Any]]) -> Callable[[str, int], dict[str, Any]]:
    """*fetch* read once per PR: derive and the pack ids read the same answer."""
    seen: dict[tuple[str, int], dict[str, Any]] = {}

    def one(repo: str, number: int) -> dict[str, Any]:
        if (repo, number) not in seen:
            seen[(repo, number)] = fetch(repo, number)
        return seen[(repo, number)]

    return one


def held_for(diff: str, packs: Sequence[str] = (), output_dir: str | Path | None = None) -> dict[str, str]:
    """The ``touches-*`` labels a PR's *diff* and the *packs* it names earn, as :func:`wanted` reads them: the nightly re-validation keeps a proven draft with any a draft
    for a person (``awaiting_evidence.run``'s *held*). One whose sensitivity can't be read is held too."""
    from auditor.merge_trust import diff_paths, kept_tests

    try:
        got = [PackEvidence.load(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports", p) for p in packs]
        return sensitive(diff_paths(diff), "", [p.finding_class for p in got], [p.title for p in got],
                         kept_tests=kept_tests(diff))
    except Exception as exc:  # can't tell whether it is sensitive: the safe side is a draft
        logger.warning("pr labels: sensitivity unreadable: %s", exc, exc_info=True)
        return {TOUCHES_SECURITY: f"sensitivity unreadable ({type(exc).__name__})"}


def wanted(repo: str, number: int, output_dir: str | Path, *,
           fetch: Callable[[str, int], dict[str, Any]] | None = None, cfg: Any = None) -> Verdict:
    """The labels PR *number* of *repo* should carry, from GitHub and the server's own records."""
    from auditor import merge_trust
    from auditor.awaiting_evidence import pack_ids

    once = _once(fetch or merge_trust.fetch_pr)
    d = merge_trust.derive(repo, number, output_dir, fetch=once)
    v = Verdict(problem=d.problem, draft=d.draft)
    if d.paths is None:
        v.readable = False
        return v
    try:
        pr = once(repo, number)
    except merge_trust.PrUnavailable as exc:  # cached: derive just read it, so this is the same answer
        v.problem = str(exc)
        v.readable = False
        return v
    v.reasons, v.node_id = draft_reasons(str(pr.get("body") or "")), str(pr.get("node_id") or "")
    packs = [PackEvidence.load(output_dir, pid) for pid in pack_ids(pr)]
    classes = [*d.classes, *(p.finding_class for p in packs)]
    for label, why in sensitive(d.paths, d.title, classes, [p.title for p in packs], cfg=cfg,
                                kept_tests=d.kept_tests).items():
        v.want.setdefault(NEEDS_HUMAN, why)
        v.want[label] = why
    if packs:  # a PR no pack produced carries no validate_patch evidence: its gate is the pre-merge review
        from auditor import readiness_shown

        diff = str(pr.get("diff") or "")
        v.want.update(evidence(packs, d.packs, readiness_shown.shown(output_dir, repo, diff),
                               change=merge_trust.attempt_fingerprint(diff)))  # derive read this diff, so it parses
        v.evidence_known = True
    return v


def label_pr(repo: str, number: int, output_dir: str | Path, *, hub: Any = None, current: Iterable[str] | None = None,
             fetch: Callable[[str, int], dict[str, Any]] | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Work out PR *number*'s labels and put them on. ``{added, removed, ready, readable, want, problem}``; raises on a forge error."""
    from auditor.merge_trust import github_slug

    slug = github_slug(repo)
    if not slug:
        return {"added": [], "removed": [], "ready": False, "readable": False, "want": {},
                "problem": f"{repo} has no GitHub mirror"}
    if hub is None:
        from auditor.awaiting_evidence import GitHubHub

        hub = GitHubHub()
    v = wanted(repo, number, output_dir, fetch=fetch)
    if current is None:
        got = hub._call("GET", f"/repos/{slug}/issues/{int(number)}/labels?per_page=100") or []
        current = [str(x.get("name") or "") for x in got if isinstance(x, dict)]
    current = list(current)
    add, remove = plan(current, v)
    ready = v.ready(current)
    if not dry_run:
        if ready:  # before its labels come off: a failure here leaves them on, so the re-validation still selects it
            hub.mark_ready(v.node_id)
        if add or remove:
            apply(hub, slug, number, add=add, remove=remove)
        if ready:
            try:
                hub.comment(slug, int(number), READY_COMMENT)
            except (OSError, ValueError) as exc:  # it is ready either way; the comment only says why
                logger.warning("pr labels: ready comment on %s#%s failed: %s", slug, number, exc)
    return {"added": add, "removed": remove, "ready": ready, "readable": v.readable, **v.as_dict()}


READY_COMMENT = ("Marked ready for review: this draft waited on evidence alone (its `Draft:` line), and validate_patch "
                 "has proven its packs on this exact diff. Merging still follows `/audit/autonomy/decide`.")


# ── every open agent PR, nightly ─────────────────────────────────────────────

def _loop_prs(out: Path) -> set[str]:
    """The URLs of the PRs the pack loop follows (``pack_loop/prs.json``), read here so this module imports no loop."""
    from auditor.pr_lease import REPORT_DIR

    try:
        got = json.loads((out / REPORT_DIR / "prs.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(u) for u in got} if isinstance(got, dict) else set()


def tracked_urls(output_dir: str | Path, owner: str) -> set[str]:
    """The URLs of the PRs the pack loop follows or an agent registered, for :func:`is_agent_pr`."""
    from auditor import opened_prs

    out = Path(output_dir)
    return _loop_prs(out) | {f"https://github.com/{owner}/{r.get('repo')}/pull/{r.get('pr')}"
                             for r in opened_prs.records(out)}


def is_agent_pr(pr: Mapping[str, Any], tracked: set[str]) -> bool:
    """An agent's PR: one the loop or a registration tracks, one a pack produced, or one whose commits name an
    agent. A person's own PR is never labelled."""
    from auditor import pre_merge_review, trailers

    return (pr.get("url") in tracked or pre_merge_review.is_pack_pr(pr.get("body"))
            or any(trailers.agents(m) for m in pr.get("messages") or []))


def sweep(output_dir: str | Path, *, hub: Any = None, owner: str = "smk762", repos: set[str] | None = None,
          dry_run: bool = False) -> dict[str, Any]:
    """Label every open agent PR into ``dev`` in the suite's repos. One PR's failure is recorded and the rest go on."""
    if hub is None:
        from auditor.awaiting_evidence import GitHubHub

        hub = GitHubHub()
    if repos is None:
        from auditor.repo_paths import MirrorsUnreadable, suite_repos

        try:
            repos = suite_repos()
        except MirrorsUnreadable as exc:  # never every repo under the owner (#921)
            return {"skipped": str(exc), "prs": []}
    out = Path(output_dir)
    tracked = tracked_urls(out, owner)
    import inspect

    rows: list[dict[str, Any]] = []
    params = inspect.signature(hub.open_prs).parameters
    try:
        if "repos" in params and "tolerate_errors" in params:
            raw_prs = hub.open_prs(owner, "", query="base:dev", repos=repos, tolerate_errors=True)
        elif "repos" in params:
            raw_prs = hub.open_prs(owner, "", query="base:dev", repos=repos)
        else:
            raw_prs = hub.open_prs(owner, "", query="base:dev")
    except Exception as exc:  # a hub that cannot tolerate errors: recorded, and the rest of the sweep still runs
        logger.warning("pr labels: open PR fetch failed: %s", exc, exc_info=True)
        rows.append({"url": "", "error": f"open_prs failed: {exc}"[:300]})
        raw_prs = []
    for p in raw_prs:
        if p.get("error"):
            rows.append({"url": str(p.get("url") or ""), "error": str(p["error"])[:300]})
            continue
        if p.get("repo") not in repos or not is_agent_pr(p, tracked):
            continue
        url = str(p.get("url") or "")
        if not url and p.get("repo") is not None and p.get("number") is not None:
            try:
                url = f"https://github.com/{owner}/{p['repo']}/pull/{int(p['number'])}"
            except (TypeError, ValueError):
                url = ""
        try:
            r = label_pr(p["repo"], int(p["number"]), out, hub=hub, current=p.get("labels") or [], dry_run=dry_run)
            rows.append({"url": url, **r})
        except Exception as exc:  # one PR's forge error leaves the rest labelled
            logger.warning("pr labels: %s failed: %s", url, exc, exc_info=True)
            rows.append({"url": url, "error": str(exc)[:300]})
    return {"dry_run": dry_run, "prs": rows,
            "changed": sum(1 for r in rows if r.get("added") or r.get("removed") or r.get("ready")),
            "errors": sum(1 for r in rows if r.get("error"))}


def sweep_quietly(output_dir: str | Path | None = None) -> dict[str, Any]:
    """Pipeline step, before the nightly re-validation, which selects by these labels. Never raises."""
    if not enabled():
        return {"skipped": "AI_AUDIT_PR_LABELS=0"}
    try:
        r = sweep(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
        return {k: r[k] for k in ("skipped", "changed", "errors") if k in r} | {"prs": len(r.get("prs") or [])}
    except Exception as exc:  # pipeline step: the error is in the result
        logger.warning("pr labels sweep failed: %s", exc, exc_info=True)
        return {"error": str(exc)[:300]}
