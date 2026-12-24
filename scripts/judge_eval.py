#!/usr/bin/env python3
"""Check model_eval's Opus judge against known answers (#634, ``auditor/judge_eval.py``).

    python scripts/judge_eval.py --dry-run          # sample + price, no model calls
    python scripts/judge_eval.py --mirror --dry-run # the judge may read the repo at each case's commit
    python scripts/judge_eval.py --yes              # run (spends API credit, in the ledger's eval lane)
    python scripts/judge_eval.py --yes --sync       # answers now, at full price, for a person waiting

The judge calls go out as one Message Batch (half price) unless ``--sync`` or ``AI_AUDIT_EVAL_SYNC=1``; ``--mirror``
is a tool loop and always runs sync. ``--resume RUN_DIR`` finishes a batched run that was interrupted.

Puts each known-real (repro-proven MEDIUM+) and known-false (agent said false_positive) finding to the judge
alone, with the code and context the scan saw, and reports the share of each set it gets right. Writes
reports/judge_eval/<timestamp>/{sample.json,judgements.jsonl,result.json,summary.md}.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # the repo root: ROOT below reads it back

from auditor import judge_eval, prompt_retention
from auditor.config import ModelProviderConfig, load_ecosystem_config
from auditor.ecosystem_briefing import build_repo_briefing
from auditor.llm_client import LLMClient
from auditor.repo_resolver import resolve_repo_path

ROOT = Path(sys.path[0])
JUDGE_OUT_TOKENS = 3000  # thinking and one verdict, for the estimate


def _model_eval():
    """scripts/model_eval.py, for the judge itself: its prompt, model, schema and ledgered call."""
    spec = importlib.util.spec_from_file_location("model_eval", Path(__file__).with_name("model_eval.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, mod)
    spec.loader.exec_module(mod)
    return mod



def replay(sample: Path, mirrors: dict[str, Path]) -> tuple[list, list]:
    """The (Known, unit) cases of an earlier run's sample.json, real and false, each unit cut again from its mirror
    at the recorded commit. A case whose unit can't be cut, or comes out with another id, stops the run: a replay
    that silently judged other code would not be the same check."""
    from dataclasses import fields

    names = {f.name for f in fields(prompt_retention.Known)}
    out: dict[str, list] = {judge_eval.REAL: [], judge_eval.FALSE: []}
    for row in json.loads(sample.read_text(encoding="utf-8")):
        k = prompt_retention.Known(**{n: row[n] for n in names if n in row})
        if k.repo not in mirrors:
            raise SystemExit(f"replay: no mirror for {k.repo} ({k.pack})")
        unit, why = prompt_retention.cut_unit(k, mirrors[k.repo])
        if unit is None or unit.id != row.get("unit"):
            raise SystemExit(f"replay: {k.pack} no longer cuts to {row.get('unit')} ({why or unit and unit.id})")
        out[row["set"]].append((k, unit))
    return out[judge_eval.REAL], out[judge_eval.FALSE]


def _case_ids(rows: list) -> list[tuple]:
    """Identity of each case in a sample.json list: set, pack and unit, in recorded order.

    A resumed run judges these ids again. Anything that is not an object is not a case, so a resume
    that cannot name them is refused rather than treated as the same sample."""
    ids = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("sample.json case is not an object")
        ident = (row.get("set"), row.get("pack"), row.get("unit"))
        if any(not isinstance(part, str) for part in ident):
            raise ValueError("sample.json case has no set, pack and unit")
        ids.append(ident)
    return ids


def main() -> int:
    try:
        return _main()
    except RuntimeError as exc:  # model_eval's, loaded lazily: what was paid for is stored, --resume finishes it
        if type(exc).__name__ == "ResumeRefused":
            print(exc, file=sys.stderr)
            return 2
        if type(exc).__name__ == "BatchStopped":
            print(f"stopped: {exc}", file=sys.stderr)
            return 3
        raise


def _main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--n-real", type=int, default=40)
    ap.add_argument("--n-false", type=int, default=40)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--packs-dir", default="", metavar="DIR",
                    help="output dir holding agent_packs/ and pack_feedback/ (default: AI_AUDIT_OUTPUT_DIR or reports)")
    ap.add_argument("--mirror", action="store_true",
                    help="let the judge read the repo at each case's commit (model_eval --judge-mirror)")
    ap.add_argument("--exclude", action="append", default=[], metavar="SAMPLE_JSON",
                    help="leave out every pack in an earlier run's sample.json (a held-out set); repeatable")
    ap.add_argument("--replay", default="", metavar="SAMPLE_JSON",
                    help="judge exactly the cases of an earlier run's sample.json (each unit cut again at its commit "
                         "and checked against the recorded id), not a new sample: the packs change, a seed's draw "
                         "with them")
    ap.add_argument("--labels", default="", metavar="LABEL_THESE.md",
                    help="a person's filled-in checklist: score the labelled cases against it too")
    ap.add_argument("--rescore", default="", metavar="RUN_DIR",
                    help="score an earlier run's judgements.jsonl again (with --labels); calls no model")
    ap.add_argument("--dry-run", action="store_true", help="sample and price; call no model")
    ap.add_argument("--yes", action="store_true", help="spend: without it the run stops after the price")
    ap.add_argument("--sync", action="store_true",
                    help="send each call now at full price, for a person waiting (default: Message Batches at half "
                         "price; AI_AUDIT_EVAL_SYNC=1 does the same)")
    ap.add_argument("--resume", default="", metavar="RUN_DIR",
                    help="finish an interrupted batched run in RUN_DIR without paying again for replies harvested")
    args = ap.parse_args()
    if args.replay and args.exclude:
        # a replay takes its cases from the sample as they are: the held-out filter only runs on a fresh draw
        raise SystemExit("--replay judges exactly an earlier sample's cases, so --exclude would hold nothing out: "
                         "drop one of them (to keep packs out of a replay, take them out of its sample file)")

    labels = judge_eval.labels_from_checklist(Path(args.labels).read_text(encoding="utf-8")) if args.labels else {}
    if args.rescore:
        run = Path(args.rescore)
        rows = [json.loads(line) for line in (run / "judgements.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()]
        result = judge_eval.score(rows, labels)
        (run / "result_labelled.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
        print(judge_eval.markdown(result, f"rescored {run.name}, {len(labels)} person labels"))
        return 0

    me = _model_eval()
    me.MODE, me.BATCH_ROOT = me.eval_mode(args.sync), ROOT / "reports"
    run_args = {k: getattr(args, k) for k in ("n_real", "n_false", "seed", "mirror", "exclude", "packs_dir")}
    out = me.open_run(ROOT / "reports" / "judge_eval", "je", args.resume, run_args) if args.resume else None
    resuming = out is not None
    packs_dir = Path(args.packs_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or ROOT / "reports")
    mirrors = {r.name: resolve_repo_path(r) for r in load_ecosystem_config().repos if r.enabled}
    from auditor.repro_fidelity import load_labels

    rows = None
    if resuming:
        sample_path = out / "sample.json"
        try:
            rows = json.loads(sample_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise me.ResumeRefused(f"--resume {args.resume}: no readable sample.json there ({exc}); "
                                   "start a new run instead") from exc
        if not isinstance(rows, list):
            raise me.ResumeRefused(f"--resume {args.resume}: sample.json is not a case list; start a new run instead")
    if args.replay:
        real, false = replay(Path(args.replay), mirrors)
        real_skipped, false_pool, pool_skipped, false_skipped = Counter(), false, Counter(), Counter()
    elif resuming:
        real, false = replay(out / "sample.json", mirrors)
        real_skipped, false_pool, pool_skipped, false_skipped = Counter(), false, Counter(), Counter()
    else:
        held_out = {str(r.get("pack")) for path in args.exclude
                    for r in json.loads(Path(path).read_text(encoding="utf-8"))}
        real_pool = [k for k in prompt_retention.eligible(packs_dir, fidelity=load_labels())
                     if k.pack not in held_out]
        real, real_skipped = prompt_retention.sample(real_pool, args.n_real, args.seed, mirrors)
        false_pool, pool_skipped = judge_eval.known_false(packs_dir, mirrors)
        false_pool = [k for k in false_pool if k.pack not in held_out]
        false, false_skipped = prompt_retention.sample(false_pool, args.n_false, args.seed, mirrors)
    if resuming:
        # The recorded sample is the source of truth for which cases were already paid for. Replay cuts
        # those units again; it must not replace sample.json with a freshly built list.
        rebuilt = judge_eval.sample_rows(real, judge_eval.REAL) + judge_eval.sample_rows(false, judge_eval.FALSE)
        try:
            same_cases = _case_ids(rows) == _case_ids(rebuilt)
        except ValueError as exc:
            raise me.ResumeRefused(f"--resume {args.resume}: sample.json is not a case list ({exc}); "
                                   "start a new run instead") from exc
        if not same_cases:
            raise me.ResumeRefused(f"--resume {args.resume}: replayed cases do not match the recorded "
                                   "sample.json; start a new run instead")
    print(f"known real: {len(real)} sampled" + (f"; skipped {dict(real_skipped)}" if real_skipped else ""))
    print(f"known false: {len(false_pool)} eligible, {len(false)} sampled"
          + (f"; skipped {dict(pool_skipped + false_skipped)}" if pool_skipped or false_skipped else ""))
    if not real and not false:
        print("nothing sampled; nothing to judge", file=sys.stderr)
        return 1

    if out is None:
        out = me.open_run(ROOT / "reports" / "judge_eval", "je", "", run_args)
    cases = [(judge_eval.REAL, k, u) for k, u in real] + [(judge_eval.FALSE, k, u) for k, u in false]
    briefings: dict[str, str] = {}
    prompts: list[str] = []
    for _, k, u in cases:
        if k.repo not in briefings:
            briefings[k.repo] = build_repo_briefing(k.repo, mirrors[k.repo])
        llm = LLMClient(provider_config=ModelProviderConfig(provider="anthropic", model="eval", endpoint=""),
                        repo_briefing=briefings[k.repo])
        context = llm.build_prompt(u, repo_path=str(mirrors[k.repo]), instructions="")
        prompts.append(me.judge_prompt(context, [judge_eval.finding(k)], mirror=args.mirror))
    if not resuming:
        me.write_sample(out / "sample.json", json.dumps(
            judge_eval.sample_rows(real, judge_eval.REAL) + judge_eval.sample_rows(false, judge_eval.FALSE),
            indent=1, default=str))

    rate_in, rate_out = me.PRICES[me.JUDGE.model]
    turns = me.MIRROR_TURNS_EST if args.mirror else 1  # each extra turn re-reads the prompt (cached) and ~3k tokens
    batched = me.MODE == "batch" and not args.mirror  # the mirror judge is a tool loop: sync
    est = sum((len(p) / 3.5 * (1 + 0.1 * (turns - 1)) + 3000 * (turns - 1) * turns / 2) * rate_in
              + (JUDGE_OUT_TOKENS + 1000 * (turns - 1)) * rate_out for p in prompts) / 1e6 \
        * (me.BATCH_DISCOUNT if batched else 1.0)
    print(f"{len(cases)} judge {f'tool loops (~{turns} turns)' if args.mirror else 'calls'} on "
          f"{me.JUDGE.model} @ {me.JUDGE.effort}, "
          f"~{sum(len(p) for p in prompts) / 3.5 / len(prompts):.0f} input tokens each; rough cost ${est:.2f}"
          f" ({'Message Batches, half price' if batched else 'sync, full price'})")
    print(f"sample written to {out}")
    if args.dry_run or not args.yes:
        if not args.dry_run:
            print("not run: pass --yes to spend", file=sys.stderr)
        return 0

    from auditor.llm_client import anthropic_sdk_client

    client = anthropic_sdk_client()
    me.RUN_NOTE = f"judge_eval {out.name}"
    results: list[dict[str, Any]] = [{}] * len(cases)
    # pinned before any call: each case's repo at the commit its code was cut from
    readers = [me.suite_reader(k.repo, mirrors, ref=k.base_sha) for _, k, _ in cases] if args.mirror else []

    if args.mirror:  # a tool loop per case: sync
        got: dict[str, dict] = {}

        def one(i: int) -> None:
            try:
                got[str(i)] = me.call_with_mirror(client, me.JUDGE, prompts[i], readers[i], max_tokens=16000,
                                                  schema=me.JUDGE_MIRROR_SCHEMA)
            except Exception as exc:  # noqa: BLE001 - one case's failure must not discard the others' paid replies
                got[str(i)] = {"error": f"{type(exc).__name__}: {exc}"}

        with ThreadPoolExecutor(args.concurrency) as pool:
            list(pool.map(one, range(len(cases))))
    else:
        got = me.call_many(client, "judge", [me.Job(str(i), me.JUDGE, prompts[i], 16000, schema=me.JUDGE_SCHEMA,
                                                    out_tokens=JUDGE_OUT_TOKENS) for i in range(len(cases))],
                           args.concurrency)
    for i, (s, k, u) in enumerate(cases):
        r = got[str(i)]
        try:
            j = json.loads(r.get("text", "")) if "text" in r else None
        except json.JSONDecodeError:
            j = None
        if args.mirror:
            try:
                j = me.ground(j, readers[i])
            except Exception as exc:  # noqa: BLE001 - as above: a verdict that can't be checked is a failed case
                j, r = None, {**r, "error": f"{type(exc).__name__}: {exc}"}
        results[i] = {"set": s, "pack": k.pack, "repo": k.repo, "unit": u.id, "verdict": judge_eval.verdict(j),
                      "judgement": j, **{x: r.get(x) for x in ("error", "cost", "input_tokens", "output_tokens", "turns",
                                                                "tool_calls", "trajectory")}}
    with (out / "judgements.jsonl").open("w", encoding="utf-8") as fh:
        for r in results:
            fh.write(json.dumps(r) + "\n")
    result = {**judge_eval.score(results, labels), "model": me.JUDGE.model, "effort": me.JUDGE.effort, "mirror": args.mirror,
              "cost": round(sum(r.get("cost") or 0.0 for r in results), 4)}
    (out / "result.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    md = judge_eval.markdown(result, f"{me.JUDGE.model} @ {me.JUDGE.effort}" + (", reading the repo" if args.mirror else "")) + f"\nSpend: ${result['cost']:.2f}\n"
    (out / "summary.md").write_text(md, encoding="utf-8")
    me.forget_batch_results()
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
