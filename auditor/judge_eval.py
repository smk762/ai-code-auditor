"""Check the eval judge against known answers (#634): how many known-real findings it calls real, and how many
known-false ones it calls false, kept apart.

``scripts/model_eval.py``'s Opus judge labels every finding ``real`` / ``false_positive`` / ``unclear``, and the
prompt gate and model choices rest on those labels. Raw agreement hides a judge that leans one way: when most
findings are one class, a judge that always says that class scores high and catches none of the other. So the
judge is scored on two sets apart, each with a Wilson 95% interval:

- **known real**: the prompt gate's retention set (``prompt_retention.eligible``), MEDIUM+ bugs a ``repro`` test
  proved, each at the ``dev`` commit that still had the bug. The rate is the share the judge calls ``real``.
- **known false**: LLM-scan packs whose latest agent feedback is ``false_positive`` with a reason
  (:func:`known_false`), each at the mirror's ``dev`` as it stood when the agent wrote that feedback, which is
  the code the agent read. The rate is the share the judge calls ``false_positive``.

``unclear`` counts against both rates (an unclear answer settles nothing in the gate) and is reported on its own;
a call that errored or didn't parse is left out of the rates and counted as ``failed``. Below ``MIN_PER_SET``
judged cases a set's rate is ``insufficient``, with no interval.

The known-false labels are an agent's reading, not a person's, so the report says so, and the sample
(``sample.json``) lists each case's pack and feedback for a person to spot-check. Like the fixer eval, this is
a report: nothing that resolves, closes or measures packs reads it.

Each case is put to the judge alone, with the code and context the scan saw and no reviewer's instructions,
exactly as ``model_eval`` shows a unit when the compared prompts differ. Mirrors are read with ``git`` read
commands only.
"""
from __future__ import annotations

import json
import re
import subprocess
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from auditor.agent_pack import load_pack
from auditor.prompt_retention import Known, _relative
from auditor.recurrence_labels import wilson
from auditor.repo_scanner import SOURCE_EXTENSIONS
from auditor.textio import read_text_lenient

MIN_PER_SET = 30
MIN_REASON = 40  # a false_positive note shorter than this rarely says why the code is fine
LLM_SOURCE = "llm"
REAL, FALSE = "real", "false"
EXPECTED = {REAL: "real", FALSE: "false_positive"}
VERDICTS = ("real", "latent", "false_positive", "unclear")  # latent: the repo-reading judge's (#661)
_LABEL_CASE = re.compile(r"^`(pack-[\w.-]+)`", re.MULTILINE)
# [ \t], not \s: a blank answer must not take the first word of the next line
_LABEL_LINE = re.compile(r"^->[ \t]*label:[ \t]*(\S+)", re.MULTILINE)
_REPRO_LINE = re.compile(r"^->[ \t]*repro tests the finding\?[^:\n]*:[ \t]*(\S+)", re.MULTILINE)
_SHA = re.compile(r"[0-9a-f]{40}")


def dev_at(mirror: Path, branch: str, when: str) -> str | None:
    """The last commit on *branch* in *mirror* at or before *when* (ISO time), or None. Read-only.

    The remote-tracking ref ``refs/remotes/origin/<branch>`` is the mirror's history, and the local
    ``refs/heads/<branch>`` stands in for it only when that ref does not exist at all. A remote ref that
    exists but has no commit at or before *when* gives None: its history is not the local branch's, and the
    caller would otherwise get a commit from a history it did not ask for without any sign of the switch.
    """
    if not re.fullmatch(r"[\w./-]+", branch) or branch.startswith("-"):
        return None
    try:
        datetime.fromisoformat(when)
    except ValueError:
        return None
    for ref in (f"refs/remotes/origin/{branch}", f"refs/heads/{branch}"):
        try:
            if subprocess.run(["git", "--no-optional-locks", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                              cwd=mirror, capture_output=True, timeout=30, check=False).returncode != 0:
                continue  # the ref is absent: only then may the next ref stand in for it
            r = subprocess.run(["git", "--no-optional-locks", "rev-list", "-1", f"--before={when}", ref, "--"],
                               cwd=mirror, capture_output=True, timeout=30, check=False, encoding="utf-8",
                               errors="replace")
        except (OSError, subprocess.SubprocessError):
            return None
        sha = r.stdout.strip()
        if r.returncode == 0 and _SHA.fullmatch(sha):
            return sha
        return None  # the ref exists but has no commit at or before *when*: never the other ref's history
    return None


def _latest(path: Path) -> dict[str, Any] | None:
    last = None
    for line in read_text_lenient(path).split("\n"):  # as pack_feedback reads it: a message can hold U+2028
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            last = row
    return last


def known_false(output_dir: str | Path, mirrors: dict[str, Path]) -> tuple[list[Known], Counter[str]]:
    """LLM-scan packs an agent last called ``false_positive`` with a reason, each at ``dev`` when it said so, in
    pack-id order. A pack later resolved contradicts the label and is left out. ``Known.base_sha`` holds that
    commit, so ``prompt_retention.sample`` cuts the unit as it does for the real set. Returns what was skipped
    and why as well."""
    from auditor.pack_feedback import (
        DIR_NAME,  # this module is a report: it may read feedback (#634)
    )

    root = Path(output_dir) / DIR_NAME
    out: list[Known] = []
    skipped: Counter[str] = Counter()
    for path in sorted(root.glob("*.jsonl")) if root.is_dir() else []:
        row = _latest(path)
        if not row or row.get("category") != "false_positive":
            continue
        if len(" ".join(str(row.get("message") or "").split())) < MIN_REASON:
            skipped["no reason given"] += 1
            continue
        pid = str(row.get("pack_id") or "")
        p = load_pack(output_dir, pid)
        if not p:
            skipped["pack missing"] += 1
            continue
        if str((p.get("provenance") or {}).get("source") or "") != LLM_SOURCE:
            continue  # the judge only ever labels LLM findings
        if p.get("status") == "resolved":
            skipped["resolved since"] += 1
            continue
        repo, loc, narrative = p.get("repo") or {}, p.get("location") or {}, p.get("narrative") or {}
        name = str(repo.get("name") or "")
        rel = _relative(str(loc.get("file_path") or ""), str(repo.get("path") or ""))
        if not rel or Path(rel).suffix not in SOURCE_EXTENSIONS:
            skipped["not a scanned source file"] += 1
            continue
        if name not in mirrors:
            skipped["no mirror"] += 1
            continue
        sha = dev_at(mirrors[name], str(repo.get("base_branch") or "dev"), str(row.get("at") or ""))
        if not sha:
            skipped["no commit at feedback time"] += 1
            continue
        try:
            line = int(loc.get("line") or 0)
        except (TypeError, ValueError):
            line = 0
        out.append(Known(pack=pid, repo=name, severity=str((p.get("priority") or {}).get("severity") or "").upper(),
                         title=str(narrative.get("title") or ""), description=str(narrative.get("description") or ""),
                         rel_path=rel, line=line, symbol=str(loc.get("evidence") or loc.get("symbol") or ""),
                         base_sha=sha))
    return sorted(out, key=lambda k: k.pack), skipped


def finding(known: Known) -> dict[str, Any]:
    """The case as the judge sees a finding: one, anonymised."""
    return {"id": "F1", "severity": known.severity or "MEDIUM", "line": known.line, "title": known.title,
            "description": known.description}


def verdict(judgement: dict[str, Any] | None) -> str:
    """The judge's verdict on F1, or "" when the call failed, didn't parse or skipped it."""
    for f in (judgement or {}).get("findings") or []:
        if isinstance(f, dict) and f.get("id") == "F1" and f.get("verdict") in VERDICTS:
            return str(f["verdict"])
    return ""


def labels_from_checklist(text: str) -> dict[str, dict[str, str]]:
    """A person's labels from a filled-in ``LABEL_THESE.md``: ``{pack: {"label", "repro"}}`` for each case whose
    label is one of ``VERDICTS``; a blank or unknown label is left out (not labelled is not a label)."""
    out: dict[str, dict[str, str]] = {}
    for chunk in re.split(r"^## ", text, flags=re.MULTILINE)[1:]:
        pack, label, repro = _LABEL_CASE.search(chunk), _LABEL_LINE.search(chunk), _REPRO_LINE.search(chunk)
        lab = (label.group(1) if label else "").strip().strip("*`").lower()
        if pack and lab in VERDICTS:
            out[pack.group(1)] = {"label": lab, "repro": (repro.group(1) if repro else "").strip().lower()}
    return out


def by_label(rows: Iterable[dict[str, Any]], labels: dict[str, dict[str, str]]) -> dict[str, Any]:
    """The judge against a person's labels, on the cases a person labelled: per label, how many the judge
    matched, and the confusion matrix. A failed call is counted apart, never as a verdict."""
    per: dict[str, Counter[str]] = {v: Counter() for v in VERDICTS}
    for r in rows:
        lab = (labels.get(str(r.get("pack"))) or {}).get("label")
        if lab in per:  # a label outside VERDICTS (a typo, another casing) is not a verdict
            per[lab][str(r.get("verdict") or "")] += 1
    out: dict[str, dict[str, Any]] = {}
    for lab, got in per.items():
        n = sum(v for k, v in got.items() if k)
        out[lab] = {"n": n, "right": got.get(lab, 0), "failed": got.get("", 0),
                    "verdicts": {v: got.get(v, 0) for v in VERDICTS}}
    n_all = sum(o["n"] for o in out.values())
    right = sum(o["right"] for o in out.values())
    return {"per_label": out, "n": n_all, "agreement": round(right / n_all, 4) if n_all else None,
            "ci95": wilson(right, n_all)}


def score(rows: Iterable[dict[str, Any]], labels: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    """Per set: judged cases, how many the judge got right, the rate with its interval, and the verdict counts.
    Each row has ``set`` (``real`` or ``false``) and ``verdict`` ("" for a failed call). ``latent`` and
    ``unclear`` count as wrong on both sets, so neither can be a free answer. With a person's *labels*, the
    labelled cases are also scored against those (``person``)."""
    rows = list(rows)
    sets: dict[str, Any] = {}
    for s in (REAL, FALSE):
        verdicts = Counter(str(r.get("verdict") or "") for r in rows if r.get("set") == s)
        unknown = sum(count for value, count in verdicts.items() if value and value not in VERDICTS)
        n = sum(v for k, v in verdicts.items() if k)
        k = verdicts.get(EXPECTED[s], 0)
        breakdown = {v: verdicts.get(v, 0) for v in VERDICTS}
        if unknown:
            breakdown["unknown"] = unknown
        enough = n >= MIN_PER_SET
        sets[s] = {"n": n, "right": k, "failed": verdicts.get("", 0),
                   "verdicts": breakdown,
                   "rate": round(k / n, 4) if enough else None, "ci95": wilson(k, n) if enough else None,
                   "status": "measured" if enough else "insufficient"}
    out = {"min_per_set": MIN_PER_SET, "known_real": sets[REAL], "known_false": sets[FALSE],
           "known_false_labels": "agent pack feedback (false_positive), not a person's labels"}
    if labels:
        out["person"] = by_label(rows, labels)
    return out


def markdown(result: dict[str, Any], model: str) -> str:
    def line(name: str, what: str, s: dict[str, Any]) -> str:
        if s["status"] != "measured":
            return f"| {name} | {s['n']} | insufficient (< {result['min_per_set']}) | - | {s['failed']} |"
        lo, hi = s["ci95"]
        return f"| {name} | {s['n']} | {s['right']} {what} ({s['rate']:.0%}) | {lo:.0%}–{hi:.0%} | {s['failed']} |"

    r, f = result["known_real"], result["known_false"]
    return "\n".join([
        f"# Judge check ({model})", "",
        "| Set | Judged | Right | 95% interval | Failed calls |", "|---|---|---|---|---|",
        line("Known real (repro-proven MEDIUM+)", "called real", r),
        line("Known false (agent said false_positive)", "called false_positive", f), "",
        (f"Verdicts on known real: {r['verdicts']}. On known false: {f['verdicts']}. `latent` and `unclear` "
         "count as wrong on both sets."), "",
        (f"Known-false labels are {result['known_false_labels']}: spot-check `sample.json` before reading the "
         "second row as the judge's error."), "", *_person_lines(result.get("person"))])


def _person_lines(person: dict[str, Any] | None) -> list[str]:
    if not person or not person["n"]:
        return []
    lo, hi = person["ci95"]
    lines = [f"## Against a person's labels ({person['n']} cases)", "",
             f"Agreement {person['agreement']:.0%} ({lo:.0%}–{hi:.0%}).", "",
             "| Person said | Cases | Judge agreed | Judge said |", "|---|---|---|---|"]
    for lab, o in person["per_label"].items():
        if o["n"] or o["failed"]:
            said = ", ".join(f"{k} {v}" for k, v in o["verdicts"].items() if v)
            lines.append(f"| {lab} | {o['n']} | {o['right']} | {said} |")
    return [*lines, ""]


def sample_rows(picked: list[tuple[Known, Any]], s: str) -> list[dict[str, Any]]:
    return [{"set": s, **asdict(k), "unit": u.id} for k, u in picked]
