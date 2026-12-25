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

A random sample rarely holds 20 known MEDIUM+ issues, so ``--retention N`` adds a fixed set of them (#278,
``auditor/prompt_retention.py``): MEDIUM+ bugs a ``repro`` test proved, each in its code unit at the commit that
still had it. Both prompts review each unit; one Opus call per unit, shown the known issue and every finding
(blind to which prompt wrote it), says which findings describe it and grades the issue again (a LOW, INFO or
NONE grade leaves the set). A unit where exactly one prompt found it is reviewed again, and an arm *retains* the
issue if it matched in either run. Rows go to ``retention.jsonl`` and the verdict gets a ``retention`` block.
When it is there, the sample size is ``n``, the issues the incumbent retains, and every MEDIUM+ issue the
incumbent retains that the candidate doesn't blocks as a loss from the random sample does; gains, false
positives and the weighed totals still come from the random sample alone. With no random sample (``--n 0``) a
candidate that keeps everything is ``insufficient``, never a pass: nothing weighed its gains against its losses.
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
RETENTION_NAME = "retention.jsonl"
GATE_NAME = "prompt_gate.json"
EVAL_DIR = "model_eval"


class PromptGateError(ValueError):
    """A gate that can't be decided as asked."""


def _worst(a: str, b: str) -> str:
    return a if WEIGHTS.get(a, 0) >= WEIGHTS.get(b, 0) else b


def _issue_severity(sev: Any) -> str:
    """A real issue's severity as the gate weighs it: an unknown grade or ``NONE`` counts as ``LOW``."""
    sev = str(sev or "").upper()
    return sev if sev in WEIGHTS and sev != "NONE" else "LOW"


def item_outcomes(judgements: dict[str, dict[str, Any]], labels: dict[str, dict[str, str]],
                  arms: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """From each unit's judgement: every real issue with its severity and the arms that found it, and each
    arm's false positives per unit. A unit the judge couldn't label contributes nothing, nor does an issue
    entry without an ``issue_key``."""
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
            elif f.get("verdict") == "real" and f.get("issue_key"):
                row = found.setdefault(f["issue_key"], {"severity": "NONE", "found_by": set()})
                row["severity"] = _worst(row["severity"], _issue_severity(f.get("true_severity")))
                row["found_by"].add(arm)
        for m in j.get("missed_issues") or []:
            if not m.get("issue_key"):
                continue
            row = found.setdefault(m["issue_key"], {"severity": "NONE", "found_by": set()})
            row["severity"] = _worst(row["severity"], _issue_severity(m.get("severity")))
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


def retention_row(unit: str, known: dict[str, Any], runs: list[tuple[dict[str, Any] | None, dict[str, str]]],
                  arms: list[str]) -> dict[str, Any]:
    """One known issue's outcome from its match calls, each ``(judgement, labels)`` with labels mapping a shown
    finding's id to its arm. An arm retains the issue if a finding of its matched in any run; the severity is
    the worst the matcher graded it, and ``NONE`` when no call could be read (the row is then not judged)."""
    found: set[str] = set()
    sev, judged, per_run = "NONE", False, []
    for judgement, labels in runs:
        if not judgement:
            per_run.append(None)
            continue
        judged = True
        g = str(judgement.get("known_issue_severity") or "NONE").upper()
        sev = _worst(sev, g if g in WEIGHTS else "NONE")
        hit = {labels[f] for f in judgement.get("matching_findings") or [] if labels.get(f) in arms}
        found |= hit
        per_run.append(sorted(hit))
    return {"unit": unit, "issue_key": known["pack"], "repo": known.get("repo", ""),
            "pack_severity": known.get("severity", ""), "severity": sev, "judged": judged,
            "found_by": sorted(found), "runs": per_run}


def retention_block(rows: list[dict[str, Any]], incumbent: str, candidate: str) -> dict[str, Any]:
    """What the retention set says: each arm's MEDIUM+ re-find rate, and the issues the incumbent retains
    that the candidate doesn't. ``n`` is the number the incumbent retains."""
    judged = [r for r in rows if r.get("judged")]
    medium = [r for r in judged if r["severity"] in MEDIUM_PLUS]
    kept = [r for r in medium if incumbent in r["found_by"]]

    def rate(arm: str) -> float | None:
        return round(sum(arm in r["found_by"] for r in medium) / len(medium), 4) if medium else None

    return {"units": len(rows), "unjudged": len(rows) - len(judged), "medium_known": len(medium),
            "regraded_below_medium": len(judged) - len(medium), "n": len(kept),
            "refind_rate": {incumbent: rate(incumbent), candidate: rate(candidate)},
            "lost": [item_id(r) for r in kept if candidate not in r["found_by"]],
            "kept_only_by_candidate": [item_id(r) for r in medium
                                       if candidate in r["found_by"] and incumbent not in r["found_by"]]}


def decide(issues: list[dict[str, Any]], fps: list[dict[str, Any]], incumbent: str, candidate: str,
           waivers: dict[str, str] | None = None, retention: list[dict[str, Any]] | None = None,
           rerun_failures: list[str] | None = None) -> dict[str, Any]:
    """The verdict: ``pass``, ``fail`` or ``insufficient``, with what was gained and lost. With *retention*
    (the retention set's rows) the sample size is the MEDIUM+ issues the incumbent retains there, and each of
    those the candidate loses blocks too. *rerun_failures* (``unit::arm`` reruns whose call failed) turn what
    would be a pass into ``insufficient``: that arm never had its second review, so a gain over it is unproven."""
    waivers = dict(waivers or {})
    rerun_failures = sorted(rerun_failures or [])
    gained = [i for i in issues if candidate in i["found_by"] and incumbent not in i["found_by"]]
    lost = [i for i in issues if incumbent in i["found_by"] and candidate not in i["found_by"]]
    ret = retention_block(retention, incumbent, candidate) if retention is not None else None
    lost_ids = {item_id(i) for i in lost} | set(ret["lost"] if ret else ())
    for key, why in waivers.items():
        if key not in lost_ids:
            raise PromptGateError(f"{key!r} is not an issue the candidate lost; a waiver must name one")
        if len(why.strip()) < MIN_WAIVER:
            raise PromptGateError(f"the waiver for {key!r} needs a reason of at least {MIN_WAIVER} characters")
    fp = {a: sum(r["false_positives"] for r in fps if r["arm"] == a) for a in (incumbent, candidate)}
    gain = sum(WEIGHTS[i["severity"]] for i in gained) + FP_WEIGHT * max(0, fp[incumbent] - fp[candidate])
    loss = sum(WEIGHTS[i["severity"]] for i in lost) + FP_WEIGHT * max(0, fp[candidate] - fp[incumbent])
    medium = [i for i in issues if i["severity"] in MEDIUM_PLUS]
    blocking = [item_id(i) for i in lost if i["severity"] in MEDIUM_PLUS and item_id(i) not in waivers]
    if ret:
        # a retained issue the random sample also saw is lost once, not twice
        blocking += [k for k in ret["lost"] if k not in waivers and k not in blocking]
    sample_n = ret["n"] if ret else len(medium)

    def recall(arm: str) -> float | None:
        return round(sum(arm in i["found_by"] for i in medium) / len(medium), 4) if medium else None

    if sample_n < MIN_MEDIUM:
        status, why = "insufficient", (f"the incumbent retains {sample_n} MEDIUM+ issues of the retention set, "
                                       f"below {MIN_MEDIUM}" if ret else
                                       f"{len(medium)} known MEDIUM+ issues, below {MIN_MEDIUM}")
    elif blocking:
        status, why = "fail", f"loses {len(blocking)} MEDIUM+ issue(s) the incumbent finds"
    elif ret and not issues and not any(r["false_positives"] for r in fps):
        status, why = "insufficient", "keeps every retained MEDIUM+ issue, but no random sample weighed gains and losses"
    elif gain <= loss:
        status, why = "fail", f"gains {gain} do not outweigh losses {loss}"
    elif rerun_failures:
        status, why = "insufficient", (f"{len(rerun_failures)} rerun(s) failed, so not every disagreement was "
                                       "reviewed twice; run the eval again")
    else:
        status, why = "pass", f"gains {gain} outweigh losses {loss}, no MEDIUM+ issue lost unwaived"
    return {
        "incumbent": incumbent, "candidate": candidate, "status": status, "reason": why,
        "rerun_failures": rerun_failures,
        "gain": gain, "loss": loss, "medium_known": len(medium), "issues_known": len(issues), "sample_n": sample_n,
        "medium_recall": {incumbent: recall(incumbent), candidate: recall(candidate)},
        "false_positives": fp,
        "gained": gained, "lost": lost, "blocking": blocking, "waivers": waivers,
        **({"retention": ret} if ret is not None else {}),
    }


def write(eval_dir: str | Path, issues: list[dict[str, Any]], fps: list[dict[str, Any]],
          result: dict[str, Any], *, extra: dict[str, Any] | None = None,
          retention: list[dict[str, Any]] | None = None) -> Path:
    d = Path(eval_dir)
    if retention is not None:
        with (d / RETENTION_NAME).open("w", encoding="utf-8") as fh:
            for row in retention:
                fh.write(json.dumps(row, sort_keys=True) + "\n")
    with (d / OUTCOMES_NAME).open("w", encoding="utf-8") as fh:
        for row in issues:
            # the discriminator wins over a ``type`` the row already carries: that key is the file's, not the row's
            fh.write(json.dumps({**row, "type": "issue"}, sort_keys=True) + "\n")
        for row in fps:
            fh.write(json.dumps({**row, "type": "false_positives"}, sort_keys=True) + "\n")
    out = d / GATE_NAME
    out.write_text(json.dumps({"at": datetime.now(UTC).isoformat(), "eval": d.name, **(extra or {}), **result},
                              indent=1))
    return out


def read_outcomes(eval_dir: str | Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    issues, fps = [], []
    path = Path(eval_dir) / OUTCOMES_NAME
    for n, ln in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not ln.strip():
            continue  # a blank line (a hand edit, two files joined) holds no outcome; a torn one still fails
        row = json.loads(ln)
        if not isinstance(row, dict):
            raise PromptGateError(f"{path}:{n}: not a JSON object")
        kind = row.pop("type", "")
        (issues if kind == "issue" else fps if kind == "false_positives" else []).append(row)
    return issues, fps


def read_retention(eval_dir: str | Path) -> list[dict[str, Any]] | None:
    """The retention set's rows, or None when the run had none."""
    path = Path(eval_dir) / RETENTION_NAME
    if not path.exists():
        return None
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _at(rep: dict[str, Any]) -> str:
    """*rep*'s ISO time, or "" so a report without one sorts oldest (``str(None)`` sorted after every date)."""
    at = rep.get("at")
    return at if isinstance(at, str) else ""


def latest(output_dir: str | Path | None = None) -> dict[str, Any] | None:
    """The newest ``prompt_gate.json`` under ``reports/model_eval/``, or None."""
    root = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports") / EVAL_DIR
    best: dict[str, Any] | None = None
    for path in root.glob(f"*/{GATE_NAME}"):
        try:
            rep = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(rep, dict) and (best is None or _at(rep) > _at(best)):
            best = rep
    return best


# what the run recorded besides the verdict, kept when the verdict is decided again
KEPT = ("first_run_medium_recall", "first_run_medium_known", "prompts", "reruns", "retention_reruns",
        "self_judged")


def main(argv: list[str] | None = None) -> int:
    """Decide a finished eval again, with waivers for MEDIUM+ losses a reviewer accepts: only those given on this run
    count, so give every one again. Refused in an agent session."""
    ap = argparse.ArgumentParser(prog="ai-audit prompt-gate", description=main.__doc__)
    ap.add_argument("eval_dir", help="reports/model_eval/<run> written by model_eval.py --compare")
    ap.add_argument("--waive", action="append", default=[], metavar="UNIT::ISSUE=WHY",
                    help="accept losing this issue, with why (at least 20 characters); repeatable")
    args = ap.parse_args(argv)
    from auditor import agent_tokens

    # Deciding again reads the gate file and the outcomes beside it, and nothing here can tell a line a session wrote
    # into either from the run's own: an agent session gets no verdict from them, with a waiver or without, however
    # the gate is run. Accepting a loss is a reviewer's besides (cli.PERSON_ONLY).
    agent_tokens.refuse_agent_session("prompt-gate --waive" if args.waive else "prompt-gate")
    d = Path(args.eval_dir)
    try:
        prev = json.loads((d / GATE_NAME).read_text(encoding="utf-8"))
        if not (d / OUTCOMES_NAME).is_file():  # no evidence is never "nothing lost"
            raise PromptGateError(f"{d / OUTCOMES_NAME} is missing: the gate can't be decided without its outcomes")
        issues, fps = read_outcomes(d)
        retention = read_retention(d)
        # only what this run was given: nothing here can tell who wrote a waiver kept in the file
        waivers: dict[str, str] = {}
        for w in args.waive:
            key, sep, why = w.partition("=")
            if not sep:
                raise PromptGateError(f"--waive {w!r}: want UNIT::ISSUE=WHY")
            waivers[key.strip()] = why.strip()
        dropped = {str(k): v for k, v in dict(prev.get("waivers") or {}).items() if k not in waivers}
        result = decide(issues, fps, prev["incumbent"], prev["candidate"], waivers, retention,
                        rerun_failures=prev.get("rerun_failures"))
    except (OSError, ValueError, KeyError) as exc:
        print(f"prompt-gate: {exc}", file=sys.stderr)
        return 2
    write(d, issues, fps, result, extra={k: prev[k] for k in KEPT if k in prev})
    for key, why in sorted(dropped.items()):
        print(f"prompt-gate: dropped a waiver kept in {d / GATE_NAME}: {key}: {why}. If you accept that loss, give it "
              "again with --waive", file=sys.stderr)
    print(json.dumps({**{k: result[k] for k in ("status", "reason", "gain", "loss", "medium_known", "sample_n",
                                                 "medium_recall", "blocking") if k in result},
                      "waivers": waivers, "waivers_dropped": sorted(dropped)}, indent=1))
    return 0 if result["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
