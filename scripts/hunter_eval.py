#!/usr/bin/env python3
"""Paired eval of the conductor's hunter workers (#210): single-shot vs the read-only tool loop.

For each chosen repo, the ``security`` and ``bughunt`` tasks are built as the conductor builds them
(``conductor.missions``; security with the repo's last scanner hits, or none), and each runs twice on the same
model and effort: ``single`` (today's one ``completion()`` call) and ``loop`` (``conductor.hunter_loop``). Both
arms spend in the ``hunter_loop`` ledger lane, noted ``hunter_eval:<run>:<arm>:<task>``. Every finding of both arms
on a task is then judged together, anonymised and shuffled, by ``scripts/model_eval.py``'s blind Opus judge
(its ``call``, so the ``eval`` lane, noted ``hunter_eval:<run> judge``), shown the code each finding cites at the
loop's pinned ``origin/dev`` commit.

    python scripts/hunter_eval.py --dry-run                 # the price; calls nothing
    python scripts/hunter_eval.py --repos a,b,c,d,e --yes   # run it

``--dry-run`` prints the price and stops. ``--rejudge DIR --yes`` judges a finished run again without re-running its
arms, and with ``--dry-run`` prints that price instead. A run needs ``--yes``, and stops starting tasks once this run has spent
``--max-usd``. Outputs (they quote findings and paths from scanned repos) go to the gitignored
``reports/hunter_eval/<timestamp>/``: ``tasks.json``, ``raw.jsonl``, ``handoffs/<arm>/<task>.json`` (the loop's
transcripts), ``judgements.jsonl``, ``summary.json``. Only counts and rates are printed. Results are a report
(``auditor/hunter_eval_stats.py``): nothing that resolves, closes or measures packs reads them.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from auditor import hunter_eval_stats as stats
from auditor.spend_ledger import stored_model
from conductor.hunter_loop import LANE, LoopBudget
from conductor.hunter_tools import RepoReader, ToolError, confine
from conductor.missions import WorkerTask, bughunt_task, security_task

ROOT = Path(__file__).resolve().parents[1]

NOTE = "hunter_eval"
EXCERPT_LINES = 30  # lines either side of a cited line shown to the judge
MAX_JUDGED_PER_ARM = 10
# Held for a judge call until its cost is known: 40k tokens in and its full 16k out on the judge's model is about this.
JUDGE_RESERVE_USD = 0.6


def eligible_repos() -> list[tuple[str, Path]]:
    """(name, mirror) for every enabled repo whose mirror resolves ``origin/dev``."""
    from auditor.config import load_ecosystem_config
    from auditor.repo_resolver import resolve_repo_path

    out = []
    for repo in load_ecosystem_config().repos:
        if not repo.enabled:
            continue
        try:
            path = resolve_repo_path(repo)
            RepoReader(path)
        except (ToolError, OSError, ValueError) as exc:
            print(f"skip {repo.name}: {exc}", file=sys.stderr)
            continue
        out.append((repo.name, path))
    return out


def scanner_hits(repo: str, security_out: Path, *, allow_missing: bool = False) -> list[Any]:
    """The repo's last scanner findings (the conductor's ``security-out``), dispositions applied."""
    from conductor.scanners import filter_by_dispositions, load_dispositions, sarif_to_findings

    found: list[Any] = []
    missing: list[str] = []
    for src in ("semgrep", "gitleaks", "osv"):
        p = security_out / repo / f"{src}.sarif"
        if p.is_file():
            found += sarif_to_findings(p, source=src, repo=repo)
        else:
            missing.append(src)
    if missing and not allow_missing:
        raise FileNotFoundError(
            f"missing scanner SARIF output for {repo} under {security_out / repo}: {', '.join(missing)}"
        )
    return filter_by_dispositions(found, load_dispositions())


def build_tasks(repos: list[tuple[str, Path]], security_out: Path) -> list[WorkerTask]:
    tasks = []
    for name, path in repos:
        tasks.append(security_task(repo=name, repo_path=path, scanner_findings=scanner_hits(name, security_out)))
        tasks.append(bughunt_task(repo=name, repo_path=path))
    return tasks


def ledger_measures(db: Path, *, model: str,
                    judge_model: str) -> tuple[dict[str, float] | None, list[float], list[float]]:
    """(single-shot mean tokens, earlier loop task costs, earlier judge call costs) from the ledger, read-only.

    The loop costs are *model*'s and the judge costs *judge_model*'s: another model's dollars say nothing about
    this run's price. The single-shot figure is tokens, which the estimate prices at *model*."""
    if not db.is_file():
        return None, [], []
    con = None
    try:
        con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
        n, i, o = con.execute("SELECT COUNT(*), AVG(input_tokens), AVG(output_tokens) FROM spend "
                              "WHERE lane = 'conductor' AND substr(note, 1, 8) = 'bughunt:'").fetchone()
        single = {"n": n, "input_tokens": i, "output_tokens": o} if n else None
        loop = [r[0] for r in con.execute(
            "SELECT SUM(cost_usd) FROM spend WHERE lane = ? AND substr(note, 1, ?) = ? AND note LIKE '%:loop:%' "
            "AND model = ? GROUP BY note", (LANE, len(NOTE) + 1, f"{NOTE}:", stored_model(model)))]
        judge = [r[0] for r in con.execute(
            "SELECT cost_usd FROM spend WHERE lane = 'eval' AND substr(note, 1, ?) = ? AND note LIKE '% judge' "
            "AND model = ?", (len(NOTE) + 1, f"{NOTE}:", stored_model(judge_model)))]
    except sqlite3.Error as exc:
        print(f"ledger unreadable ({exc}): pricing from assumptions", file=sys.stderr)
        return None, [], []
    finally:
        if con is not None:
            con.close()
    return single, loop, judge


def cited_code(reader: RepoReader, findings: list[dict[str, Any]]) -> str:
    """The code each finding cites, at the reader's pinned commit, for the judge (one excerpt per place).

    A finding's path is model output and can be attacker-influenced. It is confined to a repo-relative
    path here, before ``read_file``, so a crafted path is never read even if the reader does not confine.
    """
    seen: set[tuple[str, int]] = set()
    parts: list[str] = []
    for f in findings:
        path = str(f.get("file") or "").strip()
        try:
            line = int(f.get("line") or 0)
        except (TypeError, ValueError):
            line = 0
        lo = max(1, line - EXCERPT_LINES) if line else 1
        key = (path, lo)
        if not path or key in seen:
            continue
        seen.add(key)
        try:
            safe = confine(path)
            out = reader.read_file(safe, lo, (line + EXCERPT_LINES) if line else 2 * EXCERPT_LINES)
            parts.append(f"--- {safe} ---\n{out.text}")
        except ToolError as exc:
            parts.append(f"--- {path} ---\n(cited file not readable at the dev branch commit: {exc})")
    return "\n\n".join(parts) or "(no finding cites a file)"


def judge_task(client: Any, task: WorkerTask, by_arm: dict[str, list[dict[str, Any]]], seed: int) -> dict[str, Any]:
    import model_eval

    if not all(arm in by_arm for arm in stats.ARMS):
        return {"labels": {}, "judgement": {"findings": [], "missed_issues": []}, "cost": 0.0, "skipped": True}

    labelled: list[dict[str, Any]] = []
    owners: list[tuple[str, int]] = []
    for arm in stats.ARMS:
        for i, f in enumerate((by_arm.get(arm) or [])[:MAX_JUDGED_PER_ARM]):
            if not isinstance(f, dict):
                f = {"title": str(f)}
            # every field the worker wrote (workers name them freely: detail, description, call_path, ...)
            desc = "\n".join(f"{k}: {v}" for k, v in f.items() if k not in ("title", "severity", "line")
                              and v not in (None, "", [], {}))
            labelled.append({"severity": f.get("severity", "?"), "line": f.get("line", 0),
                             "title": f.get("title", ""), "description": desc, "_f": f})
            owners.append((arm, i))
    if not labelled:
        return {"labels": {}, "judgement": {"findings": [], "missed_issues": []}, "cost": 0.0, "skipped": True}
    order = list(range(len(labelled)))
    random.Random(f"{seed}:{task.id}").shuffle(order)
    shown, labels = [], {}
    for n, k in enumerate(order):
        lid = f"F{n + 1}"
        shown.append({**labelled[k], "id": lid})
        labels[lid] = list(owners[k])
    reader = RepoReader(task.repo_path)
    context = (f"Repository {task.repo}, a {task.mission} review of its dev branch (commit {reader.sha[:12]}). "
               "The reviewers reported findings citing the files and lines below; this is the code at each cited "
               "place. A finding citing a file that does not exist, or code that does not do what it says, is a "
               "false positive.\n\n" + cited_code(reader, [s["_f"] for s in shown]))
    r = model_eval.call(client, model_eval.JUDGE, model_eval.judge_prompt(context, shown), max_tokens=16000,
                        schema=model_eval.JUDGE_SCHEMA)
    try:
        judgement = json.loads(r.get("text", ""))
    except (json.JSONDecodeError, TypeError):
        judgement = None
    return {"labels": labels, "judgement": judgement, "cost": r.get("cost", 0.0), "error": r.get("error", ""),
            "sha": reader.sha}


def run_spent(db: Path, since: float, run: str) -> float:
    """USD this run has recorded so far (both arms and the judge)."""
    from auditor.spend_ledger import spent_matching

    arms = spent_matching(note_prefix=f"{NOTE}:{run}:", since=since, path=db) or 0.0
    judge = spent_matching(note_prefix=f"{NOTE}:{run} ", since=since, path=db) or 0.0
    return arms + judge


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repos", default="", help="comma-separated repo names (default: --n-repos picked by --seed)")
    ap.add_argument("--n-repos", type=int, default=5)
    ap.add_argument("--seed", type=int, default=210)
    ap.add_argument("--model", default="claude-sonnet-5-5", help="both arms' model")
    ap.add_argument("--effort", default="medium", help="both arms' effort")
    ap.add_argument("--max-turns", type=int, default=LoopBudget().max_turns)
    ap.add_argument("--max-tool-bytes", type=int, default=LoopBudget().max_tool_bytes)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--max-usd", type=float, default=8.0, help="stop starting tasks once this run has spent this")
    ap.add_argument("--security-out", default=str(ROOT / "reports" / "security-out"))
    ap.add_argument("--ledger", default=os.getenv("AI_AUDIT_SPEND_DB", str(ROOT / "index" / "llm_spend.db")))
    ap.add_argument("--out", default="")
    ap.add_argument("--dry-run", action="store_true", help="print the price and stop")
    ap.add_argument("--yes", action="store_true", help="spend: run both arms and the judge")
    ap.add_argument("--rejudge", default="", metavar="DIR",
                    help="with --yes: judge a finished run's findings again, without re-running its arms")
    args = ap.parse_args(argv)
    if args.rejudge:
        if args.dry_run:
            return price_rejudge(Path(args.rejudge), Path(args.ledger), args)
        if not args.yes:
            print("not run: --rejudge spends on the judge; pass --yes", file=sys.stderr)
            return 2
        return rejudge(args, Path(args.ledger))

    import model_eval

    pool = eligible_repos()
    if args.repos:
        # once each: a repeated name would pay for, and count, the same paired tasks twice
        want = list(dict.fromkeys(x.strip() for x in args.repos.split(",") if x.strip()))
        by_name = dict(pool)
        missing = [w for w in want if w not in by_name]
        if missing:
            print(f"not eligible (disabled, or no origin/dev mirror): {', '.join(missing)}", file=sys.stderr)
            return 2
        repos = [(w, by_name[w]) for w in want]
    else:
        repos = sorted(random.Random(args.seed).sample(pool, min(args.n_repos, len(pool))))
    tasks = build_tasks(repos, Path(args.security_out))
    if not tasks:
        print("no tasks: no eligible repo", file=sys.stderr)
        return 1
    db = Path(args.ledger)
    single, loop_m, judge_m = ledger_measures(db, model=args.model, judge_model=model_eval.JUDGE.model)
    price = stats.estimate(n_tasks=len(tasks), model=args.model, judge_model=model_eval.JUDGE.model,
                           max_turns=args.max_turns, max_tool_bytes=args.max_tool_bytes,
                           single_measured=single, loop_measured=loop_m, judge_measured=judge_m)
    missions = sorted({t.mission for t in tasks})
    print(f"{len(tasks)} tasks ({len(repos)} repos x {', '.join(missions)}), both arms on {args.model} @ "
          f"{args.effort}; loop budget {args.max_turns} turns / {args.max_tool_bytes} bytes; judge "
          f"{model_eval.JUDGE.model} @ {model_eval.JUDGE.effort}")
    for k in ("single", "loop", "judge"):
        print(f"  {k:6s} ${price['per_task'][k]:.4f}/task  ({price['sources'][k]})")
    print(f"expected total ${price['expected_total']:.2f}; pessimistic ${price['pessimistic_total']:.2f} "
          f"(loop at ${price['loop_pessimistic_per_task']:.2f}/task); caps: lane {LANE} and eval, and this run's "
          f"--max-usd ${args.max_usd:.2f}")
    per_mission = {m: sum(t.mission == m for t in tasks) for m in missions}
    print(f"paired tasks per mission {per_mission}: below {stats.MIN_TASKS} each the verdict is 'insufficient'")
    if args.dry_run:
        return 0
    if not args.yes:
        print("not run: pass --yes to spend (or --dry-run for the price)", file=sys.stderr)
        return 2
    return run(args, tasks, db)


def run(args: argparse.Namespace, tasks: list[WorkerTask], db: Path) -> int:
    import model_eval

    from auditor.llm_client import anthropic_sdk_client
    from conductor.workers import run_worker, write_worker_handoff

    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    out = Path(args.out) if args.out else ROOT / "reports" / "hunter_eval" / run_id
    out.mkdir(parents=True, exist_ok=True)
    os.environ["AI_AUDIT_SPEND_DB"] = str(db)
    model_eval.RUN_NOTE = f"{NOTE}:{run_id}"
    (out / "tasks.json").write_text(json.dumps([{"id": t.id, "repo": t.repo, "mission": t.mission,
                                                 "prompt": t.prompt} for t in tasks], indent=1))
    since = time.time()
    client = anthropic_sdk_client()
    budget = LoopBudget(max_turns=args.max_turns, max_tool_bytes=args.max_tool_bytes)
    model = f"anthropic/{args.model}" if "/" not in args.model else args.model

    def one(job: tuple[WorkerTask, str]) -> dict[str, Any]:
        task, arm = job
        note = f"{NOTE}:{run_id}:{arm}:{task.id}"
        if run_spent(db, since, run_id) >= args.max_usd:
            return {"task_id": task.id, "repo": task.repo, "mission": task.mission, "arm": arm,
                    "status": "SKIPPED", "findings": [], "summary": f"run reached --max-usd {args.max_usd}"}
        if arm == "loop":
            from conductor import hunter_loop

            res = hunter_loop.run_tool_loop(task, model=model, client=client, budget=budget, effort=args.effort,
                                            note=note)
        else:
            res = run_worker(task, model=model, effort=args.effort, lane=LANE, note=note, tool_loop=False)
        write_worker_handoff(task, res, out / "handoffs" / arm)
        tr = res.trace or {}
        return {"task_id": task.id, "repo": task.repo, "mission": task.mission, "arm": arm, "status": res.status,
                "summary": res.summary, "findings": res.findings,
                "trace": {k: tr.get(k) for k in ("turns_used", "tool_calls", "tool_bytes", "budget_hit", "sha")}}

    def guarded(job: tuple[WorkerTask, str]) -> dict[str, Any]:
        try:
            return one(job)
        except Exception as exc:  # noqa: BLE001 - one job's error must not discard the other jobs' paid results
            task, arm = job
            return {"task_id": task.id, "repo": task.repo, "mission": task.mission, "arm": arm,
                    "status": "ERROR", "findings": [], "summary": f"{type(exc).__name__}: {exc}"}

    jobs = [(t, arm) for t in tasks for arm in stats.ARMS]
    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as ex:
        rows = list(ex.map(guarded, jobs))
    # each arm's cost from the ledger rows it wrote (single-shot calls return no usage of their own)
    from auditor.spend_ledger import get_ledger

    cost_by_note: dict[str, float] = {}
    for _ts, _lane, _model, note, *_rest, usd in get_ledger().rows_since(since):
        cost_by_note[note] = cost_by_note.get(note, 0.0) + float(usd)
    for r in rows:
        if r.get("status") != "SKIPPED":
            r["cost_usd"] = round(cost_by_note.get(f"{NOTE}:{run_id}:{r['arm']}:{r['task_id']}", 0.0), 6)
        else:
            r["cost_usd"] = 0.0
    with (out / "raw.jsonl").open("w") as fh:
        for r in rows:
            fh.write(json.dumps(r, default=str) + "\n")

    return judge_and_summarize(args, client, tasks, rows, out, db, run_id, since)


def judge_and_summarize(args: argparse.Namespace, client: Any, tasks: list[WorkerTask], rows: list[dict[str, Any]],
                        out: Path, db: Path, run_id: str, since: float) -> int:
    """Judge every task's pooled findings, then write ``judgements.jsonl`` and ``summary.json``."""
    by_task: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for r in rows:
        if r.get("status") == "SKIPPED":
            continue
        by_task.setdefault(r["task_id"], {})[r["arm"]] = list(r.get("findings") or [])
    task_of = {t.id: t for t in tasks}
    judgements: dict[str, dict[str, Any]] = {}
    # A judge call has no known cost until it returns.  Reserve a conservative amount while it is in flight,
    # so concurrent workers cannot all pass the ledger check against the same uncommitted spend. A task that fits
    # what is spent but not what is reserved waits for a call to finish: only real spend skips it.
    budget_lock = threading.Condition()
    reserved_usd = 0.0

    def judge(tid: str) -> None:
        nonlocal reserved_usd
        reserved = False
        try:  # the budget read too: a ledger error must not end the pass and lose the paid judgements
            with budget_lock:
                while (spent := run_spent(db, since, run_id)) + reserved_usd + JUDGE_RESERVE_USD >= args.max_usd:
                    if spent + JUDGE_RESERVE_USD >= args.max_usd or reserved_usd <= 0:
                        judgements[tid] = {"labels": {}, "judgement": None, "error": "run reached --max-usd"}
                        return
                    budget_lock.wait()
                reserved_usd += JUDGE_RESERVE_USD
                reserved = True
            judgements[tid] = judge_task(client, task_of[tid], by_task.get(tid) or {}, args.seed)
        except Exception as exc:  # noqa: BLE001 - one task's failure must not discard every other judgement
            judgements[tid] = {"labels": {}, "judgement": None, "error": f"{type(exc).__name__}: {exc}"}
        finally:
            if reserved:
                with budget_lock:
                    reserved_usd = max(0.0, reserved_usd - JUDGE_RESERVE_USD)
                    budget_lock.notify_all()

    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as ex:
        # every task, not only the ones with rows: a task that produced no row must still show up as
        # skipped in judgements.jsonl instead of vanishing from the report
        list(ex.map(judge, [t.id for t in tasks]))
    with (out / "judgements.jsonl").open("w") as fh:
        for t in tasks:
            j = judgements.get(t.id)
            if j is not None:
                fh.write(json.dumps({"task_id": t.id, **j}, default=str) + "\n")
    summary = stats.summarize(rows, judgements)
    summary["run"] = {"id": run_id, "model": args.model, "effort": args.effort, "tasks": len(tasks),
                      "tasks_skipped": sum(1 for j in judgements.values() if j.get("skipped")),
                      "spent_usd": round(run_spent(db, 0, run_id), 4),
                      "judge_usd": round(sum(float(j.get("cost") or 0.0) for j in judgements.values()), 4),
                      "judge_errors": sum(1 for j in judgements.values()
                                          if j.get("error") or (j.get("judgement") is None and not j.get("skipped")))}
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1))
    print(f"outputs: {out}")
    return 0


def price_rejudge(out: Path, db: Path, args: argparse.Namespace) -> int:
    """Print what ``--rejudge`` would pay for: one judge call per task of the run. Calls nothing."""
    import model_eval

    rows = [json.loads(x) for x in (out / "raw.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    n = len({r["task_id"] for r in rows})
    price = stats.estimate(n_tasks=n, model=args.model, judge_model=model_eval.JUDGE.model, max_turns=args.max_turns,
                           max_tool_bytes=args.max_tool_bytes, single_measured=None, loop_measured=None,
                           judge_measured=ledger_measures(db, model=args.model,
                                                          judge_model=model_eval.JUDGE.model)[2])
    each = price["per_task"]["judge"]
    print(f"{n} judge calls on {model_eval.JUDGE.model} @ {model_eval.JUDGE.effort}, ${each:.4f} each "
          f"({price['sources']['judge']}); expected total ${n * each:.2f}")
    return 0


def rejudge(args: argparse.Namespace, db: Path) -> int:
    """Judge a finished run's findings again (``--rejudge DIR``): the arms are not re-run. The earlier
    judgements are kept as ``judgements.<n>.jsonl``; the judge's ledger rows keep the run's note."""
    import model_eval

    from auditor.llm_client import anthropic_sdk_client

    out = Path(args.rejudge)
    rows = [json.loads(x) for x in (out / "raw.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    paths = dict(eligible_repos())
    tasks = []
    for t in json.loads((out / "tasks.json").read_text(encoding="utf-8")):
        maker = security_task if t["mission"] == "security" else bughunt_task
        task = maker(repo=t["repo"], repo_path=paths[t["repo"]], **({"scanner_findings": []}
                                                                    if t["mission"] == "security" else {}))
        tasks.append(task)
    n = 1
    while (out / f"judgements.{n}.jsonl").exists():
        n += 1
    if (out / "judgements.jsonl").exists():
        (out / "judgements.jsonl").rename(out / f"judgements.{n}.jsonl")
    run_id = out.name
    os.environ["AI_AUDIT_SPEND_DB"] = str(db)
    model_eval.RUN_NOTE = f"{NOTE}:{run_id}"
    return judge_and_summarize(args, anthropic_sdk_client(), tasks, rows, out, db, run_id, time.time())


if __name__ == "__main__":
    raise SystemExit(main())
