"""A taste of an outside model on the fix loop: packs already fixed, worked again, with nothing done but the chat.

Before an outside model is given packs to work (``config/comparisons.yaml``), a person wants to know whether it gets
through the fix loop's tools at all (:mod:`auditor.fix_loop`), and whether what it writes looks like a fix. A taste
answers that for $0 of real work, on a free model where one exists:

- **Packs already fixed.** A case is a commit on a repo's ``dev`` that carries one ``Pack:`` trailer and adds at most
  ``max_added`` lines (:func:`cases`). The model gets that pack's brief and the repo as it was at the commit's parent,
  and its patch is put beside the commit's own diff for a person to read. Nothing is scored.
- **Public, opted-in repos only.** A repo GitHub doesn't report ``public`` is left out (a failed lookup counts as
  private), and ``model_scope.check`` refuses one without ``allow_outside_models``. A free model's host may keep or
  train on what it is sent.
- **Nothing outside the chat.** No claim, no ``validate_patch``, no commit, push or PR, no pack feedback, and no agent
  token: the session's ``validate`` and ``give_up`` end it and are recorded. The checkout is a ``git clone --shared``
  of the mirror in a temporary directory, so the mirror isn't written. The chat itself is the fix loop's
  (:class:`fix_loop.Chat`): the same tools, caps, secret screen and spend ledger, under the ``taste`` lane.
- **Stops on a refusal.** A 401, 402, 403 or 429 (a free tier's daily cap) ends the run: the cases not tried are
  left for the next one, which skips those with a result on disk.

Results go to ``<output>/model_taste/<model>/<pack>.json``; :func:`report` sums them.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from auditor import fix_loop, local_models, model_outage, model_scope
from auditor.agent_pack import AgentCodingPack, load_pack
from auditor.fsutil import atomic_write_text
from auditor.merge_trust import DiffError, diff_paths
from auditor.providers import LOCAL, provider_of
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

DIR = "model_taste"
LANE = "taste"
MAX_ADDED = 80
BUDGET_USD = 0.50  # a session's own cap; a :free model is priced at $0, so this binds only a model priced by mistake
_PACK = re.compile(r"(?im)^Pack:\s*(\S+)\s*$")
_STOP_OUTAGES = frozenset({
    model_outage.KEY,
    model_outage.NO_CREDIT,
    model_outage.RATE_LIMIT,
    model_outage.UNKNOWN_MODEL,
    model_outage.OUR_BUDGET,
})


@dataclass(frozen=True)
class Case:
    repo: str
    pack_id: str
    commit: str
    added: int


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, encoding="utf-8", errors="replace",
                          timeout=300).stdout


def cases(repos: Iterable[str], mirror: Callable[[str], Path], *, since: str = "60 days ago",
          max_added: int = MAX_ADDED, per_repo: int = 3) -> list[Case]:
    """Commits on each repo's ``origin/dev`` that fix exactly one pack in at most *max_added* added lines, newest
    first, *per_repo* at most from each repo. A merge commit is skipped: its own diff isn't the fix. So is a pack that
    more than one commit names: at a later commit's parent the finding may be fixed already."""
    out: list[Case] = []
    for repo in repos:
        root = mirror(repo)
        try:
            log = _git(root, "log", "origin/dev", "--no-merges", f"--since={since}", "--format=%H%x00%B%x1e")
        except (subprocess.SubprocessError, OSError) as exc:
            logger.warning("taste: %s skipped: %s", repo, exc)
            continue
        found = 0
        recs = [(sha, _PACK.findall(body)) for sha, _, body in (r.strip().partition("\x00") for r in log.split("\x1e"))]
        named: dict[str, int] = {}
        for _, packs in recs:
            for p in set(packs):
                named[p] = named.get(p, 0) + 1
        for sha, packs in recs:
            if not sha or len(packs) != 1 or named[packs[0]] > 1:
                continue
            try:
                stat = _git(root, "show", "--numstat", "--format=", sha)
            except (subprocess.SubprocessError, OSError) as exc:
                logger.warning("taste: %s %s skipped: %s", repo, sha[:12], exc)
                continue
            added = sum(int(a) for a, *_ in (ln.split("\t") for ln in stat.splitlines() if ln) if a.isdigit())
            if 0 < added <= max_added:
                out.append(Case(repo, packs[0], sha, added))
                found += 1
                if found >= per_repo:
                    break
    return out


def mirror(repo: str) -> Path:
    from auditor.fsutil import host_path

    return Path(host_path(f"~/mirrors/{repo}"))


def eligible(repos: Iterable[str], *, visibility: Callable[[str], str | None] | None = None) -> list[str]:
    """The repos a taste may send: opted in to outside models, and public on GitHub (a failed lookup is private)."""
    if visibility is None:
        from auditor.github_auth import github_token
        from wiki.public import github_visibility

        token = github_token()

        def visibility(r: str) -> str | None:
            return github_visibility(r, token)
    return [r for r in repos if model_scope.opted_in(r) and visibility(r) == "public"]


def pick(n: int, *, max_added: int = MAX_ADDED) -> list[Case]:
    """*n* cases from the eligible repos, at most one from each repo in turn, so one repo doesn't fill the taste."""
    from auditor.config import load_ecosystem_config

    found = cases(eligible(r.name for r in load_ecosystem_config().repos), mirror, max_added=max_added)
    by_repo: dict[str, list[Case]] = {}
    for c in found:
        by_repo.setdefault(c.repo, []).append(c)
    out: list[Case] = []
    while len(out) < n and any(by_repo.values()):
        for repo in list(by_repo):
            if by_repo[repo] and len(out) < n:
                out.append(by_repo[repo].pop(0))
    return out


def dry_run(models: list[str], picked: list[Case]) -> dict[str, Any]:
    """What a run would send, and at what rate: nothing is sent."""
    from auditor.spend_ledger import model_rates

    return {"cases": [asdict(c) for c in picked],
            "models": {m: {"usd_per_1m_in_out": model_rates(m), "has_endpoint": _has_endpoint(m), "worst_case_usd": round(len(picked) * BUDGET_USD, 2)
                if any(model_rates(m)) else 0.0} for m in models}}


def _has_endpoint(model: str) -> bool:
    if provider_of(model) == LOCAL:
        return not local_models.unavailable()
    return fix_loop.ENDPOINTS.get(model.split("/", 1)[0]) is not None


def result_path(output_dir: str | Path, model: str, pack_id: str) -> Path:
    digest = hashlib.sha256(model.encode("utf-8")).hexdigest()[:8]
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", model)
    if not safe.strip("."):  # "", "." and ".." would name the results folder or the one above it
        safe = "_" + safe
    return Path(output_dir) / DIR / f"{safe}-{digest}" / f"{re.sub(r'[^A-Za-z0-9._-]', '_', pack_id)}.json"


def brief(output_dir: str | Path, pack_id: str) -> str:
    """The pack's brief as the API serves it, without post-fix state or earlier attempts that could leak the fix."""
    data = load_pack(output_dir, pack_id)
    if data is None:
        raise LookupError(f"no pack {pack_id}")
    clean = {**data, "status": "open"}
    if isinstance(clean.get("verification"), dict):
        clean["verification"] = {k: v for k, v in clean["verification"].items() if k not in ("attempts", "evidence")}
    if isinstance(clean.get("repair"), dict):
        clean["repair"] = {k: v for k, v in clean["repair"].items() if k not in ("draft_pr_url", "pack_url")}
    return AgentCodingPack.from_dict(clean, fallback_id=pack_id).to_brief_md()


def replay(case: Case, model: str, *, output_dir: str | Path, mirror: Callable[[str], Path],
           budget_usd: float = BUDGET_USD, post: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Work *case* again on *model*; its result, also written to :func:`result_path`."""
    model_scope.check(case.repo, model)
    text = brief(output_dir, case.pack_id)
    with tempfile.TemporaryDirectory(prefix="taste-") as tmp:
        root = Path(tmp) / "repo"
        subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", str(mirror(case.repo)), str(root)],
                       check=True, capture_output=True, timeout=600)
        _git(root, "checkout", "-q", "--detach", f"{case.commit}^")
        reference = _git(root, "diff", f"{case.commit}^", case.commit)
        wt = fix_loop.Worktree(root)
        chat = fix_loop.Chat(model=model, agent=f"taste:{model.rsplit('/', 1)[-1]}", session=f"taste-{uuid.uuid4().hex[:16]}",
                             budget_usd=budget_usd, lane=LANE, note=f"taste:{case.pack_id}", post=post)
        said: dict[str, Any] = {}

        def validate(a: dict[str, Any]) -> fix_loop.End:
            if not wt.patch().strip():
                raise fix_loop.ToolError("nothing has changed: write the fix first, or give_up")
            said.update(summary=fix_loop.clean_text(a.get("summary")), pack_tests=a.get("pack_tests") or [])
            return fix_loop.End("validate")

        def give_up(a: dict[str, Any]) -> fix_loop.End:
            said.update(category=str(a.get("category") or ""), message=fix_loop.clean_text(a.get("message"), 1500))
            return fix_loop.End("gave_up", said["category"])

        chat.messages = [
            {"role": "system", "content": fix_loop.SYSTEM.format(max_validates=1, max_turns=fix_loop.MAX_TURNS)},
            {"role": "user", "content": f"The repository is {case.repo}; you are on a fresh branch cut from its dev "
                                        f"branch. Fix pack {case.pack_id}. Its brief:\n\n{text}"},
        ]
        started = time.monotonic()
        end = fix_loop.converse(chat, fix_loop.PACK_TOOLS,
                                {**fix_loop.file_handlers(wt), "validate": validate, "give_up": give_up})
        seconds = round(time.monotonic() - started, 1)
        patch = wt.patch()
        mine, theirs = set(_files(patch)), set(_files(reference))
    answered = sum(1 for r in chat.trace if "in" in r)
    res = {"case": asdict(case), "model": model, "outcome": end.outcome, "detail": end.detail[:300],
           "refused": chat.refused, "outage": chat.outage, "turns": answered, "seconds": seconds, "usd": round(chat.spent, 6),
           "tokens": {"in": chat.tokens_in, "cached": chat.tokens_cached, "out": chat.tokens_out},
           "served": chat.served, "tools": [r.get("tool") for r in chat.trace if r.get("tool")],
           "errors": sum(1 for r in chat.trace if r.get("error")), "said": said,
           "files": {"model": sorted(mine), "fix": sorted(theirs), "both": sorted(mine & theirs)},
           "patch": patch, "reference": reference}
    if not chat.refused and answered > 0 and chat.outage not in _STOP_OUTAGES:
        path = result_path(output_dir, model, case.pack_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(res, indent=1))
    return res


def _files(diff: str) -> list[str]:
    """The paths *diff* changes, read as the merge gate reads them: a name with a space or a quoted one included."""
    try:
        return diff_paths(diff)
    except DiffError as exc:  # the model's answer is paid for by now: keep it, without the file comparison
        logger.warning("taste: can't name the files of a diff: %s", exc)
        return []


def run(models: list[str], picked: list[Case], *, output_dir: str | Path, mirror: Callable[[str], Path],
        post: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Each case on each model, skipping those with a result on disk. A model's provider turning a call away ends
    that model's part of the run; a case that errors in setup is logged and skipped."""
    done: dict[str, list[str]] = {}
    stopped: dict[str, str] = {}
    for model in models:
        for case in picked:
            if result_path(output_dir, model, case.pack_id).exists():
                continue
            try:
                res = replay(case, model, output_dir=output_dir, mirror=mirror, post=post)
            except (model_scope.OutsideModelRefused, LookupError, subprocess.SubprocessError, OSError) as exc:
                logger.warning("taste: %s on %s skipped: %s", case.pack_id, model, exc)
                continue
            done.setdefault(model, []).append(f"{case.pack_id}: {res['outcome']}")
            if res["refused"] or res["turns"] == 0 or res.get("outage") in _STOP_OUTAGES:
                # nothing was learnt about the model: no result is kept so the next run tries it again
                stopped[model] = res["detail"]
                break
    return {"done": done, "stopped": stopped}


def report(output_dir: str | Path) -> list[dict[str, Any]]:
    """Per model: sessions, outcomes, turns, tool errors, and how often its patch touched the fix's files."""
    rows = []
    for d in sorted((Path(output_dir) / DIR).glob("*/")):
        res = [json.loads(read_text_lenient(p)) for p in sorted(d.glob("*.json"))]
        if not res:
            continue
        outcomes: dict[str, int] = {}
        for r in res:
            outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
        # a session written before the seconds figure existed has none: leave it out, don't count it as 0
        timed = [r["seconds"] for r in res if "seconds" in r]
        rows.append({"model": res[0]["model"], "sessions": len(res), "outcomes": outcomes,
                     "mean_turns": round(sum(r["turns"] for r in res) / len(res), 1),
                     "mean_seconds": round(sum(timed) / len(timed), 1) if timed else None,
                     "tool_errors": sum(r["errors"] for r in res),
                     "same_files": sum(1 for r in res if r["files"]["both"]),
                     "usd": round(sum(r["usd"] for r in res), 4),
                     "tokens_out": sum(r["tokens"]["out"] for r in res)})
    return rows
