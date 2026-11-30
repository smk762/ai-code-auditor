"""Prompt promotion gate (#224): a candidate scan prompt replaces the incumbent only when, item by item on
the eval set, what it gains outweighs what it loses, and it loses no MEDIUM+ issue the incumbent finds.

An average can rise while findings that matter fall away, so the gate compares the two prompts per issue
(*GUARD*, arXiv:2611.23476: accept an edit only when its gains outweigh its regressions and it keeps what was
already mastered; *Safe Personal RSI*, arXiv:2611.23651: if no version passes, the current one stays).

``scripts/model_eval.py --compare <incumbent>:<candidate>`` runs both prompts, has one blind judge label every
finding, reruns once each unit where the two disagree on a MEDIUM+ issue (an issue counts as missed only if
missed in both runs, as ``validate_patch`` treats a flake), and writes the per-item ``outcomes.jsonl`` and the
verdict, ``prompt_gate.json``, next to its ``summary.md``.

- gains: the severity weights of real issues only the candidate finds, plus false positives it no longer makes;
- losses: the weights of real issues only the incumbent finds, plus false positives the candidate adds.

The candidate passes when gains exceed losses and every MEDIUM+ loss is waived (a reason of at least 20
characters, ``ai-audit prompt-gate <dir> --waive <unit>::<issue>=<why>``). Below ``MIN_MEDIUM`` known MEDIUM+
issues the verdict is ``insufficient``. A pass says the prompt may be promoted; switching the default stays a
human commit. The judge is an Opus model and so is the pool, so read the verdict as agreement, not truth.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

WEIGHTS = {"CRITICAL": 8, "HIGH": 4, "MEDIUM": 2, "LOW": 1, "INFO": 0, "NONE": 0}
MEDIUM_PLUS = frozenset({"CRITICAL", "HIGH", "MEDIUM"})
FP_WEIGHT = 1  # a false positive costs a reader what a LOW finding is worth
MIN_MEDIUM = 20
MIN_WAIVER = 20
OUTCOMES_NAME = "outcomes.jsonl"
GATE_NAME = "prompt_gate.json"
EVAL_DIR = "model_eval"


class PromptGateError(ValueError):
    """A gate that can't be decided as asked."""


def _worst(a: str, b: str) -> str:
    return a if WEIGHTS.get(a, 0) >= WEIGHTS.get(b, 0) else b


def item_outcomes(judgements: dict[str, dict[str, Any]], labels: dict[str, dict[str, str]],
                  arms: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """From each unit's judgement: every real issue with its severity and the arms that found it, and each
    arm's false positives per unit. A unit the judge couldn't label contributes nothing."""
    issues: list[dict[str, Any]] = []
    fps: list[dict[str, Any]] = []
    for uid in sorted(judgements):
        j = (judgements[uid] or {}).get("judgement")
        if not j:
            continue
        found: dict[str, dict[str, Any]] = {}
        wrong = dict.fromkeys(arms, 0)
        for f in j.get("findings") or []:
            arm = (labels.get(uid) or {}).get(f.get("id"))
            if arm not in wrong:
                continue
            if f.get("verdict") == "false_positive":
                wrong[arm] += 1
            elif f.get("verdict") == "real":
                sev = f.get("true_severity") if f.get("true_severity") in WEIGHTS else "LOW"
                row = found.setdefault(f["issue_key"], {"severity": "NONE", "found_by": set()})
                row["severity"] = _worst(row["severity"], "LOW" if sev == "NONE" else sev)
                row["found_by"].add(arm)
        for m in j.get("missed_issues") or []:
            row = found.setdefault(m["issue_key"], {"severity": "NONE", "found_by": set()})
            row["severity"] = _worst(row["severity"], m.get("severity") or "LOW")
        issues += [{"unit": uid, "issue_key": k, "severity": v["severity"], "found_by": sorted(v["found_by"])}
                   for k, v in sorted(found.items())]
        fps += [{"unit": uid, "arm": a, "false_positives": n} for a, n in wrong.items()]
    return issues, fps


def item_id(issue: dict[str, Any]) -> str:
    return f"{issue['unit']}::{issue['issue_key']}"


def disagreements(issues: list[dict[str, Any]], incumbent: str, candidate: str) -> list[str]:
    """Units where exactly one of the two arms found a MEDIUM+ issue: the ones worth a rerun."""
    return sorted({i["unit"] for i in issues if i["severity"] in MEDIUM_PLUS
                   and (incumbent in i["found_by"]) != (candidate in i["found_by"])})


def decide(issues: list[dict[str, Any]], fps: list[dict[str, Any]], incumbent: str, candidate: str,
           waivers: dict[str, str] | None = None) -> dict[str, Any]:
    """The verdict: ``pass``, ``fail`` or ``insufficient``, with what was gained and lost."""
    waivers = dict(waivers or {})
    gained = [i for i in issues if candidate in i["found_by"] and incumbent not in i["found_by"]]
    lost = [i for i in issues if incumbent in i["found_by"] and candidate not in i["found_by"]]
    lost_ids = {item_id(i) for i in lost}
    for key, why in waivers.items():
        if key not in lost_ids:
            raise PromptGateError(f"{key!r} is not an issue the candidate lost; a waiver must name one")
        if len(why.strip()) < MIN_WAIVER:
            raise PromptGateError(f"the waiver for {key!r} needs a reason of at least {MIN_WAIVER} characters")
    fp = {a: sum(r["false_positives"] for r in fps if r["arm"] == a) for a in (incumbent, candidate)}
    gain = sum(WEIGHTS[i["severity"]] for i in gained) + FP_WEIGHT * max(0, fp[incumbent] - fp[candidate])
    loss = sum(WEIGHTS[i["severity"]] for i in lost) + FP_WEIGHT * max(0, fp[candidate] - fp[incumbent])
    medium = [i for i in issues if i["severity"] in MEDIUM_PLUS]
    blocking = [i for i in lost if i["severity"] in MEDIUM_PLUS and item_id(i) not in waivers]

    def recall(arm: str) -> float | None:
        return round(sum(arm in i["found_by"] for i in medium) / len(medium), 4) if medium else None

    if len(medium) < MIN_MEDIUM:
        status, why = "insufficient", f"{len(medium)} known MEDIUM+ issues, below {MIN_MEDIUM}"
    elif blocking:
        status, why = "fail", f"loses {len(blocking)} MEDIUM+ issue(s) the incumbent finds"
    elif gain <= loss:
        status, why = "fail", f"gains {gain} do not outweigh losses {loss}"
    else:
        status, why = "pass", f"gains {gain} outweigh losses {loss}, no MEDIUM+ issue lost unwaived"
    return {
        "incumbent": incumbent, "candidate": candidate, "status": status, "reason": why,
        "gain": gain, "loss": loss, "medium_known": len(medium), "issues_known": len(issues),
        "medium_recall": {incumbent: recall(incumbent), candidate: recall(candidate)},
        "false_positives": fp,
        "gained": gained, "lost": lost, "blocking": [item_id(i) for i in blocking], "waivers": waivers,
    }


def write(eval_dir: str | Path, issues: list[dict[str, Any]], fps: list[dict[str, Any]],
          result: dict[str, Any], *, extra: dict[str, Any] | None = None) -> Path:
    d = Path(eval_dir)
    with (d / OUTCOMES_NAME).open("w", encoding="utf-8") as fh:
        for row in issues:
            fh.write(json.dumps({"type": "issue", **row}, sort_keys=True) + "\n")
        for row in fps:
            fh.write(json.dumps({"type": "false_positives", **row}, sort_keys=True) + "\n")
    out = d / GATE_NAME
    out.write_text(json.dumps({"at": datetime.now(UTC).isoformat(), "eval": d.name, **(extra or {}), **result},
                              indent=1))
    return out


def read_outcomes(eval_dir: str | Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    issues, fps = [], []
    for ln in (Path(eval_dir) / OUTCOMES_NAME).read_text(encoding="utf-8").splitlines():
        row = json.loads(ln)
        kind = row.pop("type", "")
        (issues if kind == "issue" else fps if kind == "false_positives" else []).append(row)
    return issues, fps


def latest(output_dir: str | Path | None = None) -> dict[str, Any] | None:
    """The newest ``prompt_gate.json`` under ``reports/model_eval/``, or None."""
    root = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports") / EVAL_DIR
    best: dict[str, Any] | None = None
    for path in root.glob(f"*/{GATE_NAME}"):
        try:
            rep = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(rep, dict) and (best is None or str(rep.get("at")) > str(best.get("at"))):
            best = rep
    return best


def main(argv: list[str] | None = None) -> int:
    """Decide a finished eval again, with waivers for MEDIUM+ losses a reviewer accepts."""
    ap = argparse.ArgumentParser(prog="ai-audit prompt-gate", description=main.__doc__)
    ap.add_argument("eval_dir", help="reports/model_eval/<run> written by model_eval.py --compare")
    ap.add_argument("--waive", action="append", default=[], metavar="UNIT::ISSUE=WHY",
                    help="accept losing this issue, with why (at least 20 characters); repeatable")
    args = ap.parse_args(argv)
    d = Path(args.eval_dir)
    try:
        prev = json.loads((d / GATE_NAME).read_text(encoding="utf-8"))
        issues, fps = read_outcomes(d)
        waivers = dict(prev.get("waivers") or {})
        for w in args.waive:
            key, sep, why = w.partition("=")
            if not sep:
                raise PromptGateError(f"--waive {w!r}: want UNIT::ISSUE=WHY")
            waivers[key.strip()] = why.strip()
        result = decide(issues, fps, prev["incumbent"], prev["candidate"], waivers)
    except (OSError, ValueError, KeyError) as exc:
        print(f"prompt-gate: {exc}", file=sys.stderr)
        return 2
    write(d, issues, fps, result, extra={k: prev[k] for k in ("first_run_medium_recall",) if k in prev})
    print(json.dumps({k: result[k] for k in ("status", "reason", "gain", "loss", "medium_known", "medium_recall",
                                              "blocking")}, indent=1))
    return 0 if result["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
