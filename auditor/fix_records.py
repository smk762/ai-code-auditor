"""Whether an agent's pack fix merged as it wrote it, or had to be corrected first (#713): information only.

Merge trust credits one agent per merged PR: the one whose own token validated the diff that merged. When the fix is
changed after its first validation (a review fix, red CI, a conflict), that PR counts for whoever validated last, or
for nobody, and the first version's fault is counted against no one. This reads the same records and asks who wrote
the first version, and what became of it.

For each merged PR with packs, the first commit on its branch whose whole diff against ``dev`` is one a
``validate_patch`` run resolved one of those packs on (``merge_trust``'s fingerprint) is the **first fix**, and that
run's agent wrote it (:func:`auditor.merge_trust.credited_agent`: the token's agent, never a trailer). Then
:func:`outcome`:

- ``clean``: the merged diff is that diff.
- ``extended``: every line the first fix added or removed is still in the merged diff, with more beside it. A PR that
  fixes several packs, a commit each, looks like this. Not a correction.
- ``tests_docs``: only lines in tests or docs changed.
- ``corrected``: a line of the fix itself was changed or dropped before it merged.

Merging ``dev`` into the branch changes neither diff, so it is never a correction; resolving a conflict inside the fix
is one. A renamed file's lines count as changed. ``credited`` says who merge trust credits for the PR today, so the
report can show how many corrections count against nobody.

A correction isn't always a fault: the agent may have improved its own fix (``by_self``). The report says how often it
happened, not why.

**Who reads it:** ``ai-audit trust fixes``, and nothing else. No rank, grant, merge or tag decision does: whether they
should is the owner's decision on #713. The file is ``fix_records.json``, rewritten by each ``ai-audit trust recompute``, after the ranks. A merge
commit's diffs never change, so a PR judged once is kept.
"""
from __future__ import annotations

import json
import logging
import subprocess
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

REPORT_NAME = "fix_records.json"
CLEAN, EXTENDED, TESTS_DOCS, CORRECTED = "clean", "extended", "tests_docs", "corrected"
OUTCOMES = (CLEAN, EXTENDED, TESTS_DOCS, CORRECTED)
UNMATCHED = "unmatched"  # no validated diff on the branch: nothing says who wrote the fix
MAX_COMMITS = 60
MIN_PRS = 20  # below this a rate says little; the report leaves it out
TIMEOUT_S = 120
_DIFF = ("-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "diff", "--no-color", "--no-ext-diff",
         "--no-textconv", "-M")


def _git(path: Path, *args: str) -> str:
    """Raises on any git failure: a PR that can't be read is left out and tried again, never judged on half a diff."""
    return subprocess.run(["git", "--no-optional-locks", "-C", str(path), *args], capture_output=True, check=True,
                          timeout=TIMEOUT_S, encoding="utf-8", errors="surrogateescape").stdout


def _is_test_or_doc(path: str) -> bool:
    from auditor.change_kinds import is_test_file

    return is_test_file(path) or path.lower().endswith((".md", ".rst", ".txt"))


def outcome(first: str, merged: str) -> str:
    """What became of the diff *first* in the diff *merged* (module docstring)."""
    from auditor.merge_trust import change_lines, fingerprint

    if fingerprint(first) == fingerprint(merged):
        return CLEAN
    gone = change_lines(first) - change_lines(merged)
    if not gone:
        return EXTENDED
    return TESTS_DOCS if all(_is_test_or_doc(path) for path, _ in gone) else CORRECTED


def judge(path: Path, pr: Mapping[str, Any], runs: Iterable[Mapping[str, Any]]) -> dict[str, Any] | None:
    """``{outcome, agent, first_commit}`` for one merged PR, from its repo's mirror at *path* and the runs that resolved
    its packs. None for a merge this can't read commit by commit (a squash). Raises when git or a diff can't be read."""
    from auditor.merge_trust import credited_agent, fingerprint

    merged_at = str(pr.get("merged_at") or "")
    by_fp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in runs:
        if _before(str(r.get("at") or ""), merged_at):
            by_fp[str(r.get("fingerprint") or "")].append(dict(r))
    parents = _git(path, "rev-list", "--parents", "-n", "1", str(pr.get("merge_sha")), "--").split()[1:]
    if len(parents) != 2:
        return None
    base, head = parents

    def diff(commit: str) -> str:
        return _git(path, *_DIFF, _git(path, "merge-base", base, commit).strip(), commit, "--")

    commits = _git(path, "rev-list", "--reverse", "--first-parent", f"{base}..{head}", "--").split()
    for commit in commits[:MAX_COMMITS]:
        text = diff(commit)
        fp = fingerprint(text)
        if fp and fp in by_fp:
            agent, _ = credited_agent(by_fp[fp])
            return {"outcome": outcome(text, diff(head)), "agent": agent or "unknown", "first_commit": commit}
    return {"outcome": UNMATCHED, "agent": "unknown", "first_commit": ""}


def _at(value: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _before(at: str, merged_at: str) -> bool:
    ran, merged = _at(at), _at(merged_at)
    return bool(ran and merged and ran <= merged)


def summary(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per first-fix agent: PRs by outcome, the corrected share from :data:`MIN_PRS` PRs up, and who each corrected PR
    is credited to today: the same agent (``by_self``), another one, or ``nobody``."""
    from auditor.recurrence_labels import wilson

    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r.get("outcome") not in OUTCOMES:
            continue
        a = out.setdefault(str(r["agent"]), {**dict.fromkeys(OUTCOMES, 0), "prs": 0,
                                             "corrected_credited_to": Counter()})
        a["prs"] += 1
        a[r["outcome"]] += 1
        if r["outcome"] == CORRECTED:
            now = str(r.get("credited") or "unknown")
            a["corrected_credited_to"]["nobody" if now == "unknown" else
                                       "by_self" if now == r["agent"] else "another"] += 1
    for a in out.values():
        a["corrected_credited_to"] = dict(a["corrected_credited_to"])
        enough = a["prs"] >= MIN_PRS
        a["corrected_rate"] = round(a[CORRECTED] / a["prs"], 4) if enough else None
        a["corrected_ci95"] = wilson(a[CORRECTED], a["prs"]) if enough else None
    return dict(sorted(out.items(), key=lambda kv: (-kv[1]["prs"], kv[0])))


def load(output_dir: str | Path) -> dict[str, Any]:
    try:
        data = json.loads((Path(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def refresh(output_dir: str | Path, *, mirrors: Mapping[str, Path] | None = None) -> dict[str, Any]:
    """Judge each merged PR not judged yet, and rewrite the report. Reads the trust refresh's PR list and attribution."""
    from auditor import trust_metrics
    from auditor.repo_paths import mirror_paths

    out = Path(output_dir)
    mirrors = mirror_paths() if mirrors is None else mirrors
    records, began = trust_metrics.load_validated(out)
    by_pack: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for (repo, key), runs in records.items():
        for r in runs:
            if key != r.get("fingerprint"):
                continue  # a run on a binary file is listed under a second key as well
            for p in r.get("packs") or []:
                if isinstance(p, dict) and p.get("id"):
                    by_pack[(repo, str(p["id"]))].append(r)
    kept = {str(r.get("url")): r for r in load(out).get("prs") or [] if isinstance(r, dict)}
    credited = trust_metrics.load_attribution(out)
    rows: list[dict[str, Any]] = []
    left: Counter[str] = Counter()
    for pr in trust_metrics.load_prs_cache(out) or []:
        url, repo, sha = (str(pr.get(k) or "") for k in ("url", "repo", "merge_sha"))
        packs = [str(p) for p in pr.get("pack_ids") or []]
        merged = _at(pr.get("merged_at"))
        if not (url and sha and packs and merged and began) or merged < began:
            continue
        row = kept.get(url)
        if not row or row.get("merge_sha") != sha:
            path = mirrors.get(repo)
            if path is None:
                left["no mirror"] += 1
                continue
            try:
                got = judge(Path(path), pr, [r for p in packs for r in by_pack.get((repo, p), [])])
            except (subprocess.SubprocessError, OSError, ValueError) as exc:  # ValueError: merge_trust.DiffError
                logger.info("fix records: %s not judged: %s", url, exc)
                left["not readable yet"] += 1
                continue
            if got is None:
                left["squashed"] += 1
                continue
            row = {"url": url, "repo": repo, "merge_sha": sha, "merged_at": pr.get("merged_at"), **got}
        # who merge trust credits can settle after the PR was first judged (a mirror behind), so it is read each time
        rows.append({**row, "credited": str((credited.get(url) or {}).get("agent") or "unknown")})
    rep = {"generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
           "note": "Information only (#713): no rank, grant, merge or tag decision reads this.",
           "by_agent": summary(rows), "unmatched": sum(r["outcome"] == UNMATCHED for r in rows),
           "left_out": dict(left), "prs": rows}
    atomic_write_text(out / REPORT_NAME, json.dumps(rep, indent=1, sort_keys=True))
    return rep


def refresh_quietly(output_dir: str | Path) -> dict[str, Any]:
    """:func:`refresh` as a step of ``trust_recompute``: a failure is reported, and blocks nothing."""
    try:
        rep = refresh(output_dir)
    except Exception as exc:  # information only: the trust report and the ranks are already written
        logger.exception("fix records refresh failed")
        return {"error": f"{type(exc).__name__}: {exc}"[:300]}
    return {"prs": len(rep["prs"]), "corrected": sum(a[CORRECTED] for a in rep["by_agent"].values())}


def render(rep: Mapping[str, Any]) -> str:
    agents = rep.get("by_agent") or {}
    if not agents:
        return "No fix records yet: they are written after a trust refresh (ai-audit trust recompute)."
    lines = [f"Fixes as first validated, against what merged ({rep.get('generated_at')}). Information only (#713).", "",
             f"{'agent':<34}{'PRs':>5}{'clean':>7}{'grew':>6}{'tests':>7}{'corrected':>11}  share   counts against"]
    for name, a in agents.items():
        ci = a.get("corrected_ci95")
        share = f"{a['corrected_rate']:.0%} ({ci[0]:.0%}-{ci[1]:.0%})" if ci else f"under {MIN_PRS} PRs"
        to = a.get("corrected_credited_to") or {}
        who = ", ".join(f"{label} {to[k]}" for k, label in (("by_self", "itself"), ("another", "another agent"),
                                                             ("nobody", "nobody")) if to.get(k))
        lines.append(f"{name:<34}{a['prs']:>5}{a[CLEAN]:>7}{a[EXTENDED]:>6}{a[TESTS_DOCS]:>7}{a[CORRECTED]:>11}  "
                     f"{share}{'  ' + who if who else ''}")
    lines += ["", f"{rep.get('unmatched', 0)} merged PR(s) have no validated diff on their branch, so no first author."]
    if rep.get("left_out"):
        lines.append("Left out: " + ", ".join(f"{n} {why}" for why, n in sorted(rep["left_out"].items())) + ".")
    return "\n".join(lines)
