#!/usr/bin/env python3
"""Overflow eval: could an outside model (Gemini, Grok) stand in for the Claude scan when the
Claude budget is spent? Measured on public repos only, in two steps.

    python scripts/overflow_eval.py --n 40 --dry-run   # sample + opsec gate, no API calls
    python scripts/overflow_eval.py --n 40             # outside models review every unit
    python scripts/overflow_eval.py --judge reports/model_eval/<dir> --dry-run   # step 2's price, no API calls
    python scripts/overflow_eval.py --judge reports/model_eval/<dir>
                                                       # Claude baseline + blind Opus judge

Step 1 needs no Claude budget: it records each outside model's real cost, latency, retries and
parse rate. Step 2 runs the production scan model (claude-haiku-5-5, V2 prompt) on the *same
prompts* and has the Opus judge from scripts/model_eval.py label every model's findings blind,
which gives precision and pooled recall.

What an outside model may see is decided as for the label council (auditor/outside_models.py):
units from repos GitHub reports public, with the production prompt made repo-relative and passed
through the public wiki's scrubber, then the opsec gate. A unit whose prompt fails the gate is
skipped, never redacted. All arms, Claude included, get that same public prompt, so they compare
like for like (it differs from production only in the scrubbed names). Every call is recorded in
the spend ledger's ``eval`` lane.

Writes reports/model_eval/<timestamp>-overflow/{prompts.json, raw.jsonl, summary.md}, and after
--judge also judgements.jsonl and judged.md. reports/model_eval/ is gitignored.
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import logging
import os
import random
import sys
import threading
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

# the scripts dir first, so the repo root ends up at sys.path[0] (ROOT below reads it back)
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import model_eval as me

from auditor.chunker import extract_code_units
from auditor.config import ModelProviderConfig, load_ecosystem_config
from auditor.contracts import CodeUnit
from auditor.ecosystem_briefing import build_repo_briefing
from auditor.fsutil import atomic_write_text
from auditor.llm_client import LLMClient, _parse_findings_json
from auditor.outside_models import OutsideClient, configured_models
from auditor.public_scope import PublicScope
from auditor.repo_resolver import resolve_scan_root
from auditor.repo_scanner import scan_repo
from auditor.spend_ledger import get_ledger
from auditor.textio import read_text_lenient
from wiki.batch import estimate_usd
from wiki.pages import ECOSYSTEM_DOC
from wiki.public import scrubber_for

ROOT = Path(sys.path[0])
logger = logging.getLogger(__name__)

LANE = "eval"
BASELINE = me.Arm("claude-haiku-v2", "claude-haiku-5-5", "low")  # the production scan model
BASELINE_OUT_TOKENS, JUDGE_OUT_TOKENS = 1500, 4000  # expected per call, for the price: as in scripts/model_eval.py
OUT_ROOT = Path(os.getenv("AI_AUDIT_OUTPUT_DIR") or ROOT / "reports") / "model_eval"


def relative(text: str, root: str) -> str:
    root = root.rstrip("/")
    return text.replace(root + "/", "").replace(root, ".") if root else text


UNIT_TEXT = ("file_path", "symbol", "raw_text")


def public_unit(unit: CodeUnit, root: str, scrub: Callable[[str], str]) -> dict[str, Any]:
    """*unit* as a dict whose free text (path, symbol, source, AST features) is repo-relative and scrubbed like
    the prompt. Ids, hashes, kind and line numbers carry no names and stay as they are."""
    d = asdict(unit)
    for k in UNIT_TEXT:
        d[k] = scrub(relative(d[k], root))
    d["ast_features"] = json.loads(scrub(relative(json.dumps(d["ast_features"], ensure_ascii=False), root)))
    return d


def unit_text(d: dict[str, Any]) -> str:
    """Every free-text field of a unit dict, for the opsec gate."""
    return "\n".join([*(d[k] for k in UNIT_TEXT), json.dumps(d["ast_features"], ensure_ascii=False)])


def public_prompts(n: int, seed: int, risky_share: float, scope: PublicScope) -> tuple[dict, Counter, int]:
    """({uid: {unit, prompt}}, skip reasons, public pool size): n units from public repos whose
    public prompt passes the gate, weighted toward security-relevant code like model_eval."""
    raw = ECOSYSTEM_DOC.read_text(encoding="utf-8") if ECOSYSTEM_DOC.is_file() else ""
    scrub = scrubber_for(scope.denylist, scope.private_names, raw)
    pool: list[tuple[CodeUnit, str]] = []
    briefings: dict[str, str] = {}
    skipped: Counter = Counter()
    for repo in load_ecosystem_config().repos:
        if not repo.enabled:
            continue
        if scope.visibility(repo.name) != "public":
            skipped["repo not public"] += 1
            continue
        try:
            root = resolve_scan_root(repo)
            files = scan_repo(repo)
        except Exception as exc:  # noqa: BLE001 — one unreadable repo leaves the rest to sample
            print(f"skip {repo.name}: {exc}", file=sys.stderr)
            continue
        briefings[repo.name] = build_repo_briefing(repo.name, root)
        for f in files:
            for u in extract_code_units(repo.name, f):
                if me.TEST_PATH.search(u.file_path) or not 300 <= len(u.raw_text) <= 6000:
                    continue
                pool.append((u, str(root)))
    rng = random.Random(seed)
    risky = [p for p in pool if me.RISKY.search(p[0].raw_text)]
    other = [p for p in pool if not me.RISKY.search(p[0].raw_text)]
    rng.shuffle(risky)
    rng.shuffle(other)
    want_risky = round(n * risky_share)
    picked: dict[str, dict[str, Any]] = {}
    tried: set[str] = set()

    def take(cands: list[tuple[CodeUnit, str]], limit: int) -> None:
        for unit, root in cands:
            if len(picked) >= limit:
                return
            if unit.id in tried:  # the top-up goes over the risky units again: each is built and counted once
                continue
            tried.add(unit.id)
            llm = LLMClient(provider_config=ModelProviderConfig(provider="anthropic", model="eval", endpoint=""),
                            repo_briefing=briefings[unit.repo])
            prompt = scrub(relative(llm.build_prompt(unit, repo_path=root), root))
            public = public_unit(unit, root, scrub)
            # the unit is written beside the prompt, so its source and names pass the same gate
            why = scope.refusal(unit.repo, prompt) or scope.refusal(unit.repo, unit_text(public))
            if why:
                skipped[why] += 1
                continue
            picked[unit.id] = {"unit": public, "prompt": prompt}

    take(risky, want_risky)
    take(other, n)
    take(risky, n)  # top up when there were too few others
    return picked, skipped, len(pool)


def _unit(d: dict[str, Any]) -> CodeUnit:
    return CodeUnit(**d)


def run_outside(out: Path, prompts: dict[str, dict], models: list[str], pace_s: float) -> dict[tuple[str, str], dict]:
    # ThreadPoolExecutor(0) raises ValueError; an empty model list has nothing to run.
    if not models:
        return {}
    results: dict[tuple[str, str], dict] = {}
    lock = threading.Lock()

    def one_model(model: str) -> None:
        try:
            client = OutsideClient(model, OUT_ROOT / "_outside_cache", lane=LANE, pace_s=pace_s)
        except Exception as exc:  # a model that can't start is a result too; the others' stand
            logger.warning("overflow eval: %s can't start", model, exc_info=True)
            error = f"{type(exc).__name__}: {str(exc)[:200]}"
            with lock:
                results.update({(model, uid): {"error": error, "parse_ok": False, "findings": []} for uid in prompts})
            return
        for i, (uid, p) in enumerate(prompts.items(), 1):
            r: dict[str, Any]
            client.last = {}  # a call that fails before it sets last must not report the previous call's
            try:
                text = client.complete("", p["prompt"], note=f"overflow-eval:{out.name}", max_tokens=8192)
                parsed = _parse_findings_json(text, _unit(p["unit"]))
                r = {**client.last, "parse_ok": parsed is not None,
                     "findings": [asdict(f) for f in (parsed or [])]}
            except Exception as exc:  # noqa: BLE001 — an error is a result: it is what overflow looks like
                r = {**client.last, "error": f"{type(exc).__name__}: {str(exc)[:200]}", "parse_ok": False,
                     "findings": []}
            with lock:
                results[(model, uid)] = r
            if i % 10 == 0:
                print(f"  {model}: {i}/{len(prompts)}", flush=True)

    with ThreadPoolExecutor(len(models)) as pool:
        list(pool.map(one_model, models))
    return results


def arm_rows(arms: list[str], uids: list[str], results: dict[tuple[str, str], dict]) -> list[dict[str, Any]]:
    rows = []
    for arm in arms:
        rs = [results.get((arm, uid), {}) for uid in uids]
        # only a call that was answered has a latency: a missing unit, or one that failed before that, is no 0 s call
        sent = [r for r in rs if not r.get("cached") and "latency_s" in r]
        cost = sum(r.get("cost", 0.0) for r in rs)
        rows.append({
            "arm": arm, "units": len(rs),
            "findings": sum(len(r.get("findings", [])) for r in rs),
            "errors": sum(1 for r in rs if "error" in r),
            "parse_fail": sum(1 for r in rs if "error" not in r and not r.get("parse_ok")),
            "retried": sum(1 for r in sent if r.get("attempts", 1) > 1),
            "cost": cost, "cost_per_unit": cost / len(rs) if rs else 0.0,
            "latency_s": sum(r.get("latency_s", 0.0) for r in sent) / len(sent) if sent else 0.0,
            "out_tokens": sum(r.get("output_tokens", 0) for r in rs),
        })
    return rows


def _write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    """*rows* in place of the file, or the file as it was: these are paid results, so a row that can't be written or
    a run killed here must not cost the ones already on disk."""
    atomic_write_text(path, "".join(json.dumps(row) + "\n" for row in rows))


def write_raw(out: Path, results: dict[tuple[str, str], dict]) -> None:
    _write_jsonl(out / "raw.jsonl", ({"arm": arm, "unit": uid, **r} for (arm, uid), r in results.items()))


def read_raw(out: Path) -> dict[tuple[str, str], dict]:
    """{(arm, unit): result}. A baseline call that failed is left out: it is asked again, not counted as no findings."""
    res = {}
    for line in (out / "raw.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            d = json.loads(line)
            res[(d.pop("arm"), d.pop("unit"))] = d
    return {(arm, uid): d for (arm, uid), d in res.items() if arm != BASELINE.name or "error" not in d}


def new_run_dir(base: Path) -> Path:
    """A fresh output directory under *base*, created exclusively.

    The timestamp alone has one-second resolution, and reusing the directory would overwrite the
    prompts.json and raw.jsonl of a run whose calls were already paid for, so a run started in the
    same second gets its own directory (a -2, -3 ... suffix) instead.
    """
    base.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for n in itertools.count(1):
        out = base / (f"{stamp}-overflow" if n == 1 else f"{stamp}-overflow-{n}")
        try:
            out.mkdir()  # exist_ok=False: a directory that is already there belongs to another run
        except FileExistsError:
            continue
        return out


def step_outside(args: argparse.Namespace) -> int:
    models = [m.strip() for m in args.models.split(",") if m.strip()] if args.models else configured_models()
    scope = PublicScope()
    prompts, skipped, pool_size = public_prompts(args.n, args.seed, args.risky_share, scope)
    if not prompts:
        print(f"no unit passed (skipped: {dict(skipped)})", file=sys.stderr)
        return 1
    approx_in = sum(len(p["prompt"]) for p in prompts.values()) / 3.5
    print(f"{len(prompts)} public units (pool {pool_size}), ~{approx_in / len(prompts):.0f} input tokens each; "
          f"skipped {dict(skipped)}; models {models}")
    out = new_run_dir(OUT_ROOT)
    (out / "prompts.json").write_text(json.dumps(prompts, indent=1, default=str))
    if args.dry_run:
        print(f"dry run: prompts written to {out}")
        return 0
    if not models:
        print("no outside model has its key set (AI_AUDIT_OUTSIDE_MODELS)", file=sys.stderr)
        return 1
    results = run_outside(out, prompts, models, args.pace)
    write_raw(out, results)
    rows = arm_rows(models, list(prompts), results)
    md = [f"# Overflow eval — {out.name}", "",
          (f"{len(prompts)} units from public repos (of {pool_size} public units), seed {args.seed}; "
          f"skipped {dict(skipped) or 'none'}. Not judged yet: run `--judge {out}`."), "",
          "| Model | Findings | Errors | Parse fails | Retried | Spend | $/unit | Public sweep | Avg latency | Output tokens |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        md.append(f"| {r['arm']} | {r['findings']} | {r['errors']} | {r['parse_fail']} | {r['retried']} | "
                  f"${r['cost']:.2f} | ${r['cost_per_unit']:.4f} | ${r['cost_per_unit'] * pool_size:.2f} | "
                  f"{r['latency_s']:.1f}s | {r['out_tokens']} |")
    md += ["", ("'Public sweep' = $/unit × every public unit, at sync prices (no batch discount). Retried = a "
           "429/5xx answered on a later attempt; errors = still failing after the retries.")]
    (out / "summary.md").write_text("\n".join(md) + "\n")
    print("\n".join(md) + f"\n\nwritten to {out}")
    return 0


def _usable_judgement(value: Any) -> dict | None:
    """Keep a judge reply only when it is an object with list-valued findings and missed_issues.

    Any other JSON is a failed judgement (None). Aggregation skips it, and the cache does not reuse
    it, so the unit is retried instead of crashing this run and every rerun.
    """
    if (
        isinstance(value, dict)
        and isinstance(value.get("findings"), list)
        and isinstance(value.get("missed_issues"), list)
    ):
        return value
    return None


def paid_judgements(out: Path) -> dict[str, dict]:
    """{unit: judgement} an earlier run paid for, reused when the findings shown to the judge are unchanged."""
    done: dict[str, dict] = {}
    if (out / "judgements.jsonl").exists():
        for n, line in enumerate(read_text_lenient(out / "judgements.jsonl").splitlines(), 1):
            if not line.strip():
                continue
            try:
                d = json.loads(line)
                uid = d.pop("unit")
            except (ValueError, KeyError, AttributeError, TypeError):  # cut off by a killed run: that unit is judged again
                logger.warning("overflow eval: judgements.jsonl line %d can't be read, skipped", n)
                continue
            if _usable_judgement(d.get("judgement")):
                done[uid] = d
    return done


def judge_arms(results: dict[tuple[str, str], dict]) -> list[str]:
    """Every arm with a result, the baseline first."""
    return sorted({a for a, _ in results}, key=lambda a: (a != BASELINE.name, a))


def label_findings(uid: str, arms: list[str], results: dict[tuple[str, str], dict]) -> tuple[list[dict], str]:
    """*uid*'s findings from every arm, shuffled and labelled for the judge, and their hash.

    The labels alone depend only on the uid and each arm's finding count: an arm re-run to other findings, as many,
    would keep them. The hash is of what the judge was shown."""
    pooled = [{**f, "arm": a} for a in arms for f in results.get((a, uid), {}).get("findings", [])]
    random.Random(uid).shuffle(pooled)
    labelled = [{**f, "id": f"F{i + 1}"} for i, f in enumerate(pooled)]
    return labelled, hashlib.sha256(json.dumps(labelled, sort_keys=True).encode()).hexdigest()


def reusable(prior: dict | None, labelled: list[dict], shown: str) -> bool:
    """Whether the judgement *prior* was made on exactly these findings."""
    return bool(prior) and prior.get("shown") == shown and prior.get("labels") == {f["id"]: f["arm"] for f in labelled}


def price_judge(out: Path) -> int:
    """Print what step 2 would still pay for: the baseline and judge calls with no result on disk. Sends and writes
    nothing."""
    prompts: dict[str, dict] = json.loads((out / "prompts.json").read_text(encoding="utf-8"))
    results = read_raw(out)
    arms, done = judge_arms(results), paid_judgements(out)
    n_baseline = n_judge = 0
    baseline = judge = 0.0
    for uid, p in prompts.items():
        labelled, shown = label_findings(uid, arms, results)
        if (BASELINE.name, uid) not in results:
            n_baseline += 1
            baseline += estimate_usd(me.request_params(BASELINE, p["prompt"], 8192), BASELINE_OUT_TOKENS, batch=False)
            # the judge will read these findings too: not known yet, so priced at the expected length
            judge += BASELINE_OUT_TOKENS * me.PRICES[me.JUDGE.model][0] / 1e6
        elif reusable(done.get(uid), labelled, shown):
            continue
        n_judge += 1
        judge += estimate_usd(me.request_params(me.JUDGE, me.judge_prompt(p["prompt"], labelled), 16000),
                              JUDGE_OUT_TOKENS, batch=False)
    print(f"{len(prompts)} units: {n_baseline} baseline calls on {BASELINE.model} ${baseline:.2f}, {n_judge} judge "
          f"calls on {me.JUDGE.model} @ {me.JUDGE.effort} ${judge:.2f}; rough cost estimate ${baseline + judge:.2f} "
          "(sync, full price)\ndry run: nothing sent")
    return 0


def step_judge(args: argparse.Namespace) -> int:
    from auditor.llm_client import anthropic_sdk_client

    out = Path(args.judge)
    prompts: dict[str, dict] = json.loads((out / "prompts.json").read_text(encoding="utf-8"))
    results = read_raw(out)
    client = anthropic_sdk_client(max_retries=4)
    ledger = get_ledger()
    lock = threading.Lock()

    # me.call checks the eval lane and records each call's spend itself: a second record here counted every
    # call twice, and a check after the call raised with the money spent and the result thrown away
    me.RUN_NOTE = f"overflow-eval:{out.name}"

    def baseline(uid: str) -> None:
        if (BASELINE.name, uid) in results:
            return
        try:
            _baseline(uid)
        except Exception as exc:  # noqa: BLE001 - left out of raw.jsonl, so the next run retries this unit only
            print(f"baseline {uid}: {type(exc).__name__}: {exc}", file=sys.stderr)

    def _baseline(uid: str) -> None:
        ledger.check(LANE)
        r = me.call(client, BASELINE, prompts[uid]["prompt"], max_tokens=8192)
        if "error" in r:  # me.call returns a refused or failed request, it doesn't raise it
            raise RuntimeError(r["error"])
        parsed = _parse_findings_json(r.get("text", ""), _unit(prompts[uid]["unit"])) if "text" in r else None
        r.pop("text", None)
        with lock:
            results[(BASELINE.name, uid)] = {**r, "parse_ok": parsed is not None,
                                             "findings": [asdict(f) for f in (parsed or [])]}

    try:
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(baseline, list(prompts)))
    finally:  # every baseline already paid for is kept
        write_raw(out, results)
    arms = judge_arms(results)

    judgements: dict[str, dict] = {}
    labels: dict[str, dict[str, str]] = {}
    shown: dict[str, str] = {}  # unit -> hash of the findings its judge saw
    done = paid_judgements(out)

    def judge(uid: str) -> None:
        labelled, shown[uid] = label_findings(uid, arms, results)
        unit_labels = {f["id"]: f["arm"] for f in labelled}
        if reusable(done.get(uid), labelled, shown[uid]):
            prior = {k: v for k, v in done[uid].items() if k not in ("labels", "shown")}
            with lock:
                labels[uid], judgements[uid] = unit_labels, prior
            return
        try:
            r = _judge(uid, labelled)
        except Exception as exc:  # noqa: BLE001 - one failed call must not discard the judgements already paid for
            r = {"judgement": None, "error": f"{type(exc).__name__}: {exc}"}
        with lock:
            labels[uid] = unit_labels
            judgements[uid] = r

    def _judge(uid: str, labelled: list[dict]) -> dict:
        ledger.check(LANE)
        r = me.call(client, me.JUDGE, me.judge_prompt(prompts[uid]["prompt"], labelled), max_tokens=16000,
                    schema=me.JUDGE_SCHEMA)
        try:
            parsed = json.loads(r.pop("text", ""))
        except json.JSONDecodeError:
            parsed = None
        # a parsed value that is not the schema's object must not be cached: aggregation indexes
        # findings and missed_issues, and a truthy bad object is reloaded and crashes every rerun
        r["judgement"] = _usable_judgement(parsed)
        return r

    try:
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(judge, list(prompts)))
    finally:
        # `judgements` holds only units stored this run. Rewriting from that alone drops paid judgements
        # the pool had not reached — an interrupt still runs this finally — and the next run pays again.
        _write_jsonl(out / "judgements.jsonl", [
            *({"unit": uid, "labels": labels.get(uid), "shown": shown.get(uid), **r} for uid, r in judgements.items()),
            *({"unit": uid, **d} for uid, d in done.items() if uid not in judgements)])

    verdicts: dict[str, Counter] = {a: Counter() for a in arms}
    found: dict[str, set] = defaultdict(set)
    found_high: dict[str, set] = defaultdict(set)
    all_real, all_high = set(), set()
    judged = 0
    for uid, r in judgements.items():
        j = r.get("judgement")
        if not j:
            continue
        judged += 1
        for f in j["findings"]:
            arm = labels[uid].get(f["id"])
            if not arm:
                continue
            verdicts[arm][f["verdict"]] += 1
            if f["verdict"] == "real":
                key = (uid, f["issue_key"])
                all_real.add(key)
                found[arm].add(key)
                if f["true_severity"] in ("CRITICAL", "HIGH"):
                    all_high.add(key)
                    found_high[arm].add(key)
        for m in j["missed_issues"]:
            all_real.add((uid, m["issue_key"]))
            if m["severity"] in ("CRITICAL", "HIGH"):
                all_high.add((uid, m["issue_key"]))
    rows = {r["arm"]: r for r in arm_rows(arms, list(prompts), results)}
    judge_cost = sum(r.get("cost", 0.0) for r in judgements.values())
    md = [f"# Overflow eval, judged — {out.name}", "",
          (f"{len(prompts)} public units, {judged} judged by {me.JUDGE.model} @ {me.JUDGE.effort} (${judge_cost:.2f}). "
          f"Known real issues {len(all_real)} ({len(all_high)} HIGH/CRITICAL). Baseline: {BASELINE.model}, "
          "the production scan model."), "",
          "| Model | Findings | Precision | Recall | Recall HIGH+ | Real | $/unit | Errors | Parse fails |",
          "|---|---|---|---|---|---|---|---|---|"]
    for a in arms:
        v, r = verdicts[a], rows[a]
        prec = v["real"] / (v["real"] + v["false_positive"]) if v["real"] + v["false_positive"] else 0.0
        md.append(f"| {a} | {r['findings']} | {prec:.0%} | "
                  f"{len(found[a]) / len(all_real) if all_real else 0:.0%} | "
                  f"{len(found_high[a]) / len(all_high) if all_high else 0:.0%} | {len(found[a])} | "
                  f"${r['cost_per_unit']:.4f} | {r['errors']} | {r['parse_fail']} |")
    md += ["", ("Recall is relative to the pooled real issues (every model + the judge's missed issues). The judge "
           "is a Claude model and may favour Claude-style findings despite anonymisation. Precision is the bar: "
           "V2 on Claude measured 76% on 2026-11-13.")]
    (out / "judged.md").write_text("\n".join(md) + "\n")
    print("\n".join(md) + f"\n\nwritten to {out}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--n", type=int, default=40)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--risky-share", type=float, default=0.7)
    ap.add_argument("--models", default="", help="Comma-separated <provider>/<model>; default AI_AUDIT_OUTSIDE_MODELS")
    ap.add_argument("--pace", type=float, default=1.0, help="Seconds between one model's calls")
    ap.add_argument("--dry-run", action="store_true", help="call no model; with --judge, print the price of its calls")
    ap.add_argument("--judge", default="", help="A step-1 output dir: add the Claude baseline and judge it")
    args = ap.parse_args()
    if args.judge:
        return price_judge(Path(args.judge)) if args.dry_run else step_judge(args)
    return step_outside(args)


if __name__ == "__main__":
    raise SystemExit(main())
