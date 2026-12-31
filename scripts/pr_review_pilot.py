#!/usr/bin/env python3
"""Pilot: would `/code-review` on feature PRs into `dev` catch what the post-merge diff audit later found?

Feature PRs (no ``Pack:`` trailer, no "Audit packs" section) carry ~75% of introduced findings (#617), and they
reach `dev` with CI only. Before a house rule asks every authoring session to run `/code-review`, this measures
it on PRs already merged, where the answer is partly known.

The answer key ("oracle") is #617's proxy: a ``diff_audit`` pack detected within ``--window-h`` hours after the
PR merged whose flagged line is one the PR added. It is a proxy in both directions: the diff audit misses bugs
and flags non-bugs, so findings the review makes that the oracle lacks go to a CSV for a person to label.

    select   pick PRs: half with oracle hits (recall), half without (extra-finding rate); writes plan.json
    run      one headless Opus session per PR: `/code-review <level> <pr>`, read-only, in a scratch clone
             checked out at the PR head. The clone is made from the mirror, so a recorded head it lacks is
             fetched from origin's ``refs/pull/<n>/head``. A PR that still has nothing to check out is
             skipped, and the skip is written to the results file.
    score    recall against the oracle, findings per PR, cost per PR; writes labels.csv for a person

`run --dry-run` prints the worst-case cost (PRs x session cap) and spends nothing. Sessions bill the login's
plan by default (``--billing plan``), as an authoring session would; ``--billing api`` puts them in the
spend ledger's ``pack_loop`` lane. Nothing here writes a mirror: the scratch clone is made from it, read-only.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import statistics
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

REPO = "ai-code-auditor"
SLUG = "smk762/ai-code-auditor"
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
LINE_TOLERANCE = 5
SESSION_CAP_USD = 4.0
PROMPT = (
    "Use the Skill tool to run the code-review skill with args \"{level} {pr}\" on pull request #{pr} of this "
    "repository. Review only: don't pass --fix or --comment, change no file, post nothing to GitHub.\n"
    "When it finishes, end your reply with every finding as one JSON array in a ```json block, each item "
    "{{\"file\": repo-relative path, \"line\": int, \"severity\": \"CRITICAL|HIGH|MEDIUM|LOW\", "
    "\"summary\": one sentence}}. An empty review is []."
)


def is_feature_pr(body: str | None) -> bool:
    """A PR no audit pack produced: no ``Pack:`` trailer and no "Audit packs" heading.

    The heading is a Markdown ATX line (``## Audit packs`` or ``### Audit packs``), the
    form ``auditor.github_schema`` and ``auditor.trailers.summary_markdown`` write into a
    PR body. A prose mention of the phrase is not a section and does not classify the PR.
    """
    return not re.search(r"^Pack:|^#+\s*Audit packs\s*$", body or "", re.MULTILINE)


def _git_unquote(path: str) -> str:
    """Decode a git C-quoted path (``core.quotePath``) to the real file name."""
    if len(path) < 2 or path[0] != '"' or path[-1] != '"':
        return path
    body = path[1:-1]
    out = bytearray()
    i = 0
    escapes = {"n": 10, "t": 9, "r": 13, '"': 34, "\\": 92, "a": 7, "b": 8, "f": 12, "v": 11}
    while i < len(body):
        if body[i] != "\\":
            out.extend(body[i].encode("utf-8"))
            i += 1
            continue
        i += 1
        if i >= len(body):
            break
        c = body[i]
        if c in escapes:
            out.append(escapes[c])
            i += 1
        elif c in "01234567":
            octal = c
            i += 1
            for _ in range(2):
                if i < len(body) and body[i] in "01234567":
                    octal += body[i]
                    i += 1
                else:
                    break
            out.append(int(octal, 8))
        else:
            out.extend(c.encode("utf-8"))
            i += 1
    return out.decode("utf-8", "replace")


def added_lines(diff: str) -> dict[str, set[int]]:
    """Lines each file gains in a ``git diff -U0``, in the new file's numbering.

    ``+++ `` is a file header only on the line right after ``--- ``, and only
    outside a hunk. An added line whose text starts with ``++ `` shows up as
    ``+++ ...`` and must not reset the path or retarget later hunks.
    Git C-quotes names with non-ASCII bytes or special characters; those
    headers are unquoted before the ``b/`` prefix is stripped.
    Git also appends a trailing tab to ``--- ``/``+++ `` headers when a path
    contains a space; strip it before unquoting and stripping ``b/``.
    """
    out: dict[str, set[int]] = {}
    path = ""
    saw_old = False
    old_left = new_left = 0
    for line in diff.splitlines():
        # Hunk body lines are owed by the ``@@`` counts, so a body line that
        # looks like ``--- ``/``+++ `` is content, not the next file header.
        if old_left > 0 or new_left > 0:
            tag = line[:1]
            if tag == "-":
                old_left -= 1
            elif tag == "+":
                new_left -= 1
            elif tag in (" ", ""):
                old_left -= 1
                new_left -= 1
            elif tag != "\\":
                old_left = new_left = 0
            if tag in ("-", "+", " ", "", "\\"):
                saw_old = False
                continue
        if line.startswith("--- "):
            saw_old = True
            continue
        if saw_old and line.startswith("+++ "):
            raw = _git_unquote(line[4:].rstrip("\t"))
            path = raw[2:] if raw.startswith("b/") else ""
            saw_old = False
            continue
        saw_old = False
        if m := re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line):
            old_left = int(m.group(2) or 1)
            start, count = int(m.group(3)), int(m.group(4) or 1)
            new_left = count
            if path:
                out.setdefault(path, set()).update(range(start, start + count))
    return out


def rel_path(file_path: str, repo_path: str = "") -> str:
    """A pack's file path relative to the repo: its ``repo.path`` prefix, else everything up to the repo's name
    (merge audits read an export whose root is a temp dir), else as given."""
    if repo_path and file_path.startswith(repo_path.rstrip("/") + "/"):
        return file_path[len(repo_path.rstrip("/")) + 1:]
    if (i := file_path.find(f"/{REPO}/")) >= 0:
        return file_path[i + len(REPO) + 2:]
    return file_path.lstrip("/")


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _mapping(value: Any) -> dict[str, Any]:
    """*value* if it is a mapping, else {}. A half-written pack may hold a scalar or a list."""
    return value if isinstance(value, dict) else {}


def load_diff_packs(packs_dir: Path) -> list[dict[str, Any]]:
    """This repo's ``diff_audit`` packs as {file, line, severity, detected_at, id, status, source}.

    One truncated or hand-edited file is skipped: the night auditor writes packs continuously, so a
    half-written file must not drop every other pack.
    """
    out = []
    for f in packs_dir.glob("pack-*.yaml"):
        try:
            text = f.read_text(errors="replace")
        except OSError as exc:
            print(f"skip pack {f.name}: {exc}", file=sys.stderr)
            continue
        if "diff_audit" not in text or REPO not in text:  # a cheap skip only: the parsed fields below decide
            continue
        try:
            p = yaml.safe_load(text) or {}
        except yaml.YAMLError as exc:
            print(f"skip pack {f.name}: {exc}", file=sys.stderr)
            continue
        if not isinstance(p, dict):
            print(f"skip pack {f.name}: not a mapping", file=sys.stderr)
            continue
        repo = _mapping(p.get("repo"))
        if p.get("kind") != "diff_audit" or repo.get("name") != REPO:
            continue
        loc = p.get("location") or {}
        if not isinstance(loc, dict):
            print(f"skip pack {f.name}: location is not a mapping", file=sys.stderr)
            continue
        if not loc.get("line"):
            continue
        try:
            line = int(loc["line"])
        except (TypeError, ValueError):
            print(f"skip pack {f.name}: line is not an int", file=sys.stderr)
            continue
        prov, priority = _mapping(p.get("provenance")), _mapping(p.get("priority"))
        file_path, repo_path = loc.get("file_path", ""), repo.get("path", "")
        if not isinstance(file_path, str) or not isinstance(repo_path, str):
            print(f"skip pack {f.name}: file path is not a string", file=sys.stderr)
            continue
        out.append({"id": p.get("work_item_id", f.stem), "file": rel_path(file_path, repo_path),
                    "line": line, "severity": str(priority.get("severity", "")).upper(),
                    "detected_at": prov.get("detected_at", ""), "status": p.get("status", ""),
                    "source": prov.get("source", "")})
    return out


def oracle_for(pr: dict[str, Any], added: dict[str, set[int]], packs: list[dict[str, Any]],
               window_h: float) -> list[dict[str, Any]]:
    """Packs detected within *window_h* hours after *pr* merged that flag a line it added, less those closed
    ``wontfix`` (judged not a bug) and those a static scanner raised (semgrep, bandit: a rule hit near a line
    is not the bug a reviewer would name, and the 2026-12-10 calibration matched one by line alone).
    ``obsolete`` stays: the pack GC closes those for a gone file or a duplicate, which says nothing about the
    finding."""
    merged = _parse_time(pr["mergedAt"])
    hits = []
    for p in packs:
        if not p["detected_at"] or p.get("status") == "wontfix" or p.get("source", "llm") != "llm":
            continue
        if not merged <= _parse_time(p["detected_at"]) <= merged + timedelta(hours=window_h):
            continue
        if p["line"] in added.get(p["file"], ()):
            hits.append(p)
    return hits


def choose(prs: list[dict[str, Any]], n: int, seed: int) -> list[dict[str, Any]]:
    """Up to n/2 PRs with oracle hits and the rest without, drawn with *seed*; fewer seeded ones leave room."""
    rng = random.Random(seed)
    seeded = [p for p in prs if p["oracle"]]
    clean = [p for p in prs if not p["oracle"]]
    rng.shuffle(seeded)
    rng.shuffle(clean)
    take = seeded[: n // 2]
    take += clean[: n - len(take)]
    return sorted(take, key=lambda p: p["number"])


def parse_findings(text: str) -> list[dict[str, Any]] | None:
    """The last ```json array in a session's reply; None when there is none that parses."""
    for block in reversed(re.findall(r"```json\s*(.*?)```", text or "", re.DOTALL)):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if isinstance(data, list):
            return [f for f in data if isinstance(f, dict)]
    return None


def matches(finding: dict[str, Any], oracle_pack: dict[str, Any], tol: int = LINE_TOLERANCE) -> bool:
    raw_line = finding.get("line")
    if raw_line is None:
        return False
    try:
        line = int(raw_line)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: json.loads accepts Infinity, and int(float("inf")) raises it.
        return False
    # Strip only the literal "./" prefix: lstrip("./") would also eat the leading dot of ".github/..." or ".env".
    path = str(finding.get("file") or "").removeprefix("./")
    return path == str(oracle_pack["file"]).removeprefix("./") and abs(line - oracle_pack["line"]) <= tol


def assign_catches(findings: list[dict[str, Any]], oracle: list[dict[str, Any]]) -> list[bool]:
    """Which oracle entries a review caught, crediting each finding to at most one entry.

    ``matches`` is true for every oracle line within ``LINE_TOLERANCE``, so one finding can
    sit on two overlapping entries. Counting each of those as a catch inflates recall and
    ``caught_resolved``. This is a maximum one-to-one assignment: a finding and an entry are
    paired at most once, so the number caught cannot exceed either side (and so ``<= total``).
    """
    edges = [[j for j, entry in enumerate(oracle) if matches(f, entry)] for f in findings]
    paired = [-1] * len(oracle)

    def augment(finding_i: int, seen: list[bool]) -> bool:
        for oracle_i in edges[finding_i]:
            if seen[oracle_i]:
                continue
            seen[oracle_i] = True
            prior = paired[oracle_i]
            if prior == -1 or augment(prior, seen):
                paired[oracle_i] = finding_i
                return True
        return False

    for finding_i in range(len(findings)):
        augment(finding_i, [False] * len(oracle))
    return [pair != -1 for pair in paired]


def _sh(*cmd: str, cwd: Path | None = None, env: dict[str, str] | None = None, timeout: float = 120) -> str:
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, env=env,
                          encoding="utf-8", errors="replace", timeout=timeout).stdout


def _commit(ref: str, clone: Path) -> str | None:
    """The commit *ref* names in *clone*, or None when that clone does not have it."""
    if not ref:
        return None
    try:
        sha = _sh("git", "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", cwd=clone).strip()
    except subprocess.CalledProcessError:
        return None
    return sha or None


def _clone_origin_url() -> str:
    """Where the scratch clone fetches a PR head the mirror does not hold. The mirror itself is never written."""
    return f"https://github.com/{SLUG}.git"


def review_commit(pr: dict[str, Any], clone: Path) -> tuple[str | None, str]:
    """The commit to review, and a skip reason when there is none.

    Prefer the recorded head. The scratch clone is made from the mirror and only has the refs the mirror
    holds, so a squash- or rebase-merged PR's head is often missing from it. Fetch origin's
    ``refs/pull/<number>/head`` and use that commit when it is the recorded head. Otherwise use the
    merge's second parent, which exists only for a true merge. The reason names the clone: that is
    where the check runs.
    """
    head = str(pr.get("head") or "")
    found = _commit(head, clone)
    if found:
        return found, ""
    fetch_note = ""
    number = pr.get("number")
    if head and number is not None:
        try:
            n = int(number)
        except (TypeError, ValueError):
            fetch_note = "recorded head is not in the clone"
        else:
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
            try:
                _sh("git", "fetch", "-q", "--no-tags", "origin", f"refs/pull/{n}/head", cwd=clone, env=env)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):  # a stalled fetch is a failed fetch
                fetch_note = f"recorded head is not in the clone and refs/pull/{n}/head could not be fetched"
            else:
                fetched = _commit("FETCH_HEAD", clone)
                # A full oid matches exactly. A recorded prefix of at least 7 hex digits matches that tip.
                fetched_l = fetched.lower() if fetched else ""
                head_l = head.lower()
                if fetched_l and (fetched_l == head_l or (len(head_l) >= 7 and fetched_l.startswith(head_l))):
                    return fetched, ""
                found = _commit(head, clone)
                if found:
                    return found, ""
                fetch_note = f"recorded head is not in the clone and fetched refs/pull/{n}/head does not match it"
    parent = _commit(f"{pr['merge']}^2", clone)
    if parent:
        return parent, ""
    if fetch_note:
        return None, fetch_note
    if head:
        return None, "recorded head is not in the clone"
    return None, "no recorded head and the merge has no second parent in the clone"


def cmd_select(a: argparse.Namespace) -> int:
    mirror = Path(a.mirror).expanduser()
    prs = json.loads(_sh("gh", "pr", "list", "--repo", SLUG, "--state", "merged", "--base", "dev", "--limit",
                         "1000", "--search", f"merged:{a.since}..{a.until}",
                         "--json", "number,title,mergedAt,mergeCommit,headRefOid,additions,body,author"))
    packs = load_diff_packs(Path(a.packs_dir))
    pool = []
    for pr in prs:
        sha = (pr.get("mergeCommit") or {}).get("oid", "")
        if (not is_feature_pr(pr.get("body")) or not sha or pr["additions"] > a.max_additions
                or (pr.get("author") or {}).get("is_bot")):
            continue
        try:
            added = added_lines(_sh("git", "-C", str(mirror), "diff", "-U0", "--no-renames", f"{sha}^1", sha))
        except subprocess.CalledProcessError:
            continue  # merge commit not in the mirror yet
        hits = oracle_for(pr, added, packs, a.window_h)
        pool.append({"number": pr["number"], "title": pr["title"], "mergedAt": pr["mergedAt"], "merge": sha,
                     "head": pr.get("headRefOid") or "", "additions": pr["additions"], "oracle": hits})
    plan = choose(pool, a.n, a.seed)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "plan.json").write_text(json.dumps({"since": a.since, "until": a.until, "window_h": a.window_h,
                                               "seed": a.seed, "pool": len(pool),
                                               "pool_with_oracle": sum(bool(p["oracle"]) for p in pool),
                                               "prs": plan}, indent=1) + "\n")
    print(f"{len(pool)} feature PRs in range, {sum(bool(p['oracle']) for p in pool)} with oracle hits; "
          f"chose {len(plan)} ({sum(bool(p['oracle']) for p in plan)} seeded) -> {out / 'plan.json'}")
    return 0


def cmd_run(a: argparse.Namespace) -> int:
    out = Path(a.out)
    plan = json.loads((out / "plan.json").read_text(encoding="utf-8"))["prs"]
    results_path = out / f"results-{a.level}.jsonl"
    done = {
        row["number"]
        for x in (results_path.read_text(encoding="utf-8").splitlines() if results_path.exists() else ())
        if x.strip() and not (row := json.loads(x)).get("is_error")
    }
    todo = [p for p in plan if p["number"] not in done][: a.limit or None]
    lines = sum(p["additions"] for p in todo)
    print(f"{len(todo)} PR(s) to review at {a.level} ({lines} added lines), {a.model}, billing={a.billing}; "
          f"worst case {len(todo)} x ${a.cap:.2f} = ${len(todo) * a.cap:.2f}"
          + (" (plan usage, not ledger dollars)" if a.billing == "plan" else " (pack_loop lane)"))
    if a.dry_run or not todo:
        return 0
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from auditor import pack_loop

    with tempfile.TemporaryDirectory(prefix="pr-review-pilot-") as tmp:
        clone = Path(tmp) / REPO
        _sh("git", "clone", "-q", "--no-checkout", str(Path(a.mirror).expanduser()), str(clone))
        _sh("git", "remote", "set-url", "origin", _clone_origin_url(), cwd=clone)
        for pr in todo:
            commit, reason = review_commit(pr, clone)
            if commit is None:
                # Same results file as a finished review, so a resume and `score` both see the skip.
                print(f"#{pr['number']}: skipped, {reason}")
                skipped = {"number": pr["number"], "level": a.level, "model": a.model, "billing": a.billing,
                           "skipped": True, "reason": reason, "is_error": False, "cost_usd": None,
                           "num_turns": None, "tokens": None, "findings": None}
                with results_path.open("a") as fh:
                    fh.write(json.dumps(skipped) + "\n")
                continue
            _sh("git", "checkout", "-q", "--detach", "--force", commit, cwd=clone)
            _sh("git", "clean", "-q", "-ffdx", cwd=clone)  # what the last review wrote is not part of this PR
            res = pack_loop.run_session(a.binary, PROMPT.format(level=a.level, pr=pr["number"]), clone,
                                        budget_usd=a.cap, model=a.model, timeout_s=a.timeout_s,
                                        note=f"pr-review-pilot:{pr['number']}:{a.level}", billing=a.billing)
            row = {"number": pr["number"], "level": a.level, "model": a.model, "billing": a.billing,
                   "is_error": bool(res.get("is_error")), "cost_usd": res.get("total_cost_usd"),
                   "num_turns": res.get("num_turns"), "tokens": pack_loop.session_tokens(res),
                   "findings": parse_findings(str(res.get("result") or "")),
                   "result_tail": str(res.get("result") or "")[-4000:]}
            with results_path.open("a") as fh:
                fh.write(json.dumps(row) + "\n")
            print(f"#{pr['number']}: {'error' if row['is_error'] else 'ok'} cost={row['cost_usd']} "
                  f"findings={None if row['findings'] is None else len(row['findings'])}")
    return 0


def cmd_score(a: argparse.Namespace) -> int:
    out = Path(a.out)
    plan = {p["number"]: p for p in json.loads((out / "plan.json").read_text(encoding="utf-8"))["prs"]}
    # Prefer a successful row: a later error or skip must not discard an earlier success,
    # while a successful retry supersedes an earlier error row.
    rows_by_pr = {}
    for x in (out / f"results-{a.level}.jsonl").read_text(encoding="utf-8").splitlines():
        if not x.strip():
            continue
        row = json.loads(x)
        previous = rows_by_pr.get(row["number"])
        success = not row.get("skipped") and not row["is_error"] and row["findings"] is not None
        previous_success = (previous is not None and not previous.get("skipped")
                            and not previous["is_error"] and previous["findings"] is not None)
        if previous is None or success or not previous_success:
            rows_by_pr[row["number"]] = row
    rows = list(rows_by_pr.values())
    # A results file can outlive its plan (`select` ran again): a row for a PR the plan lacks is reported, not scored.
    unplanned = [r["number"] for r in rows if r["number"] not in plan]
    rows = [r for r in rows if r["number"] in plan]
    skipped = [r for r in rows if r.get("skipped")]
    rows = [r for r in rows if not r.get("skipped")]
    ok = [r for r in rows if not r["is_error"] and r["findings"] is not None]
    min_sev = SEVERITIES.index(a.min_severity)
    caught = total = caught_confirmed = confirmed = 0
    labels = []
    for r in ok:
        oracle = [p for p in plan[r["number"]]["oracle"]
                  if p["severity"] in SEVERITIES[: min_sev + 1] and p.get("status") != "wontfix"
                  and p.get("source", "llm") == "llm"]
        # One finding must not count against every overlapping oracle entry.
        hit = assign_catches(r["findings"], oracle)
        total += len(oracle)
        caught += sum(hit)
        confirmed += sum(o.get("status") == "resolved" for o in oracle)
        caught_confirmed += sum(h and o.get("status") == "resolved" for h, o in zip(hit, oracle, strict=True))
        for f in r["findings"]:
            hit = next((o["id"] for o in plan[r["number"]]["oracle"] if matches(f, o)), "")
            labels.append({"pr": r["number"], "file": f.get("file"), "line": f.get("line"),
                           "severity": f.get("severity"), "summary": f.get("summary"), "oracle_pack": hit,
                           "label": ""})
    costs = [float(r["cost_usd"]) for r in ok if r.get("cost_usd") is not None]
    with (out / f"labels-{a.level}.csv").open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(labels[0]) if labels else ["pr"])
        w.writeheader()
        w.writerows(labels)
    seeded = [r for r in ok if plan[r["number"]]["oracle"]]
    summary = {
        "level": a.level, "reviewed": len(ok), "errors": len(rows) - len(ok),
        "skipped": len(skipped), "skipped_prs": [r.get("number") for r in skipped], "not_in_plan": unplanned,
        f"oracle_{a.min_severity}+": total, "caught": caught, "recall": round(caught / total, 2) if total else None,
        "resolved_oracle": confirmed, "caught_resolved": caught_confirmed,
        "findings_per_pr": round(len(labels) / len(ok), 2) if ok else None,
        "findings_per_pr_seeded": round(sum(len(r["findings"]) for r in seeded) / len(seeded), 2) if seeded else None,
        "findings_per_pr_clean": round(sum(len(r["findings"]) for r in ok if r not in seeded) / (len(ok) - len(seeded)), 2)
        if len(ok) > len(seeded) else None,
        "cost_usd_mean": round(statistics.mean(costs), 2) if costs else None,
        "cost_usd_median": round(statistics.median(costs), 2) if costs else None,
        "labels_csv": str(out / f"labels-{a.level}.csv"),
    }
    print(json.dumps(summary, indent=1))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", default="reports/pr_review_pilot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("select")
    s.add_argument("--since", required=True, help="merged on or after, YYYY-MM-DD")
    s.add_argument("--until", required=True, help="merged on or before, YYYY-MM-DD")
    s.add_argument("--n", type=int, default=20)
    s.add_argument("--seed", type=int, default=617)
    s.add_argument("--window-h", type=float, default=48)
    s.add_argument("--max-additions", type=int, default=1500, help="skip bigger PRs (cost outliers)")
    s.add_argument("--packs-dir", default="reports/agent_packs")
    s.add_argument("--mirror", default=f"~/mirrors/{REPO}")
    r = sub.add_parser("run")
    r.add_argument("--level", default="high", choices=("low", "medium", "high", "xhigh"))
    r.add_argument("--model", default="claude-opus-5-5")
    r.add_argument("--billing", default="plan", choices=("plan", "api"))
    r.add_argument("--cap", type=float, default=SESSION_CAP_USD, help="USD cap per session (--max-budget-usd)")
    r.add_argument("--limit", type=int, default=0, help="review at most this many PRs this run (0: all)")
    r.add_argument("--timeout-s", type=int, default=3600)
    r.add_argument("--binary", default="claude")
    r.add_argument("--mirror", default=f"~/mirrors/{REPO}")
    r.add_argument("--dry-run", action="store_true")
    c = sub.add_parser("score")
    c.add_argument("--level", default="high")
    c.add_argument("--min-severity", default="MEDIUM", choices=SEVERITIES)
    a = ap.parse_args(argv)
    return {"select": cmd_select, "run": cmd_run, "score": cmd_score}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
