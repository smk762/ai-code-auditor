"""Detection test (#167): review one merged PR, then try to prove or refute each finding in isolation.

A finding is provisionally confirmed only when the verifier's test fails on the PR's code, passes with its
minimal fix, and no test that passed before breaks. A person still has to agree that it is a real bug.
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(SRC / "scripts"))
import fixer_eval_run as fr

from auditor.fixer_eval import _git, export

JUDGE = """
import sys, json
sys.path.insert(0, '/src')
from pathlib import Path
from auditor import evidence
from auditor.fixer_eval import _snapshot, python_for
import shutil
base, tree, venvs = Path('/tmp/b/repo'), Path('/tmp/t/repo'), Path('/out/venvs')
shutil.copytree('/base', base); shutil.copytree('/cand', tree)
b, a = _snapshot(base), _snapshot(tree)
changed = sorted(k for k in b.keys() | a.keys() if b.get(k) != a.get(k) and not k.endswith('_version.py'))
tests = [c for c in changed if evidence.is_test_file(c)]
code = [c for c in changed if c not in tests]
res = evidence.python_repro(tree, lambda: shutil.copytree(base, '/tmp/f/repo', dirs_exist_ok=True) and Path('/tmp/f/repo'),
                            tests, cache_dir=venvs, timeout_s=300)
broke = []
if res.repro:
    run = lambda t: evidence._pytest(*python_for(t, 'src/argus_mask/config.py', venvs), [], 600)[0]
    x, y = run(base), run(tree)
    broke = sorted(k for k, v in x.items() if v == 'passed' and y.get(k) != 'passed')
print('@@' + json.dumps({'tests': tests, 'code': code, 'repro': res.repro, 'notes': res.notes, 'broke': broke,
                         'proven': bool(res.repro and code and not broke)}))
"""


def review(work: Path, args: argparse.Namespace) -> dict:
    cmd = ["docker", "run", *fr.HARD, "--network", fr.NET, "-e", "ANTHROPIC_API_KEY=none", "-e",
           "AI_AUDIT_LLM_PROVIDER=anthropic", "-e", "AI_AUDIT_LLM_MODEL=claude-haiku-5-5", "-e",
           f"AI_AUDIT_LLM_ENDPOINT=http://{fr.PROXY}:8080/run/{args.tag}-review/v1/messages", "-e",
           "AI_AUDIT_SPEND_DB=/tmp/spend.db", "-e", "AI_AUDIT_LLM_CACHE=0", "-e",
           "AI_AUDIT_LLM_API_KEY_ENV=ANTHROPIC_API_KEY", "-v", f"{SRC}:/src:ro", "-v", f"{work}:/work", "-w", "/src",
           "--entrypoint", "python", fr.IMAGE, "/src/scripts/detect_review.py"]
    r = subprocess.run(cmd, text=True, capture_output=True, timeout=1800, check=False)
    (work / "review.log").write_text(r.stdout + r.stderr)
    line = next((x for x in r.stdout.splitlines() if x.startswith("@@")), None)
    if line is None:
        raise SystemExit(r.stderr[-1500:])
    return json.loads(line[2:])


def verify(i: int, f: dict, work: Path, args: argparse.Namespace) -> dict:
    d = work / f"f{i}"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir()
    for n in ("repo", "base"):
        export(args.git, args.merge, d / n)
    rel = str(f.get("file_path", "")).replace("/work/repo/", "")
    text = (f"A reviewer claims the repository in the current directory has this bug. Decide whether the claim is true.\n\n"
            f"File: {rel} line {f.get('line')}\nTitle: {f.get('title')}\n\n{f.get('description')}\n\n"
            "Many such claims are wrong: check the code and its callers first. If it is a real bug reachable in "
            "realistic use, add one test that fails because of it, then make the smallest fix so the test passes. "
            "Don't assert a behaviour the code never promised. If it is not a real bug, change nothing.\n"
            f"No internet, nothing can be installed. Run tests with:\n  PYTHONPATH=src:. {args.python} -m pytest -q "
            "<files>\nEnd with one line: VERDICT: REAL or VERDICT: NOT_REAL, and a one-sentence reason.")
    run = f"{args.tag}-f{i}"
    cmd = ["docker", "run", "--name", f"fixer-{run}", *fr.HARD, "--network", fr.NET, "-e",
           f"ANTHROPIC_BASE_URL=http://{fr.PROXY}:8080/run/{run}", "-e", "ANTHROPIC_API_KEY=none", "-e",
           "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1", "-v", f"{d}/repo:/work/repo", "-v",
           f"{fr.warm_copy(args, d / 'venvs')}:/out/venvs", "-v", f"{args.claude}:/usr/local/bin/claude:ro", "-w",
           "/work/repo", "--entrypoint", "claude", fr.IMAGE, "--bare", "-p", text, "--model", "claude-opus-5-5",
           "--effort", "medium", "--output-format", "stream-json", "--verbose", "--tools",
           "Bash,Read,Edit,Write,Grep,Glob", "--dangerously-skip-permissions", "--no-session-persistence"]
    r = subprocess.run(cmd, text=True, capture_output=True, timeout=1500, check=False)
    (d / "claude.json").write_text(r.stdout + r.stderr)
    try:
        final = json.loads(r.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        final = {}
    said = str(final.get("result"))
    m = re.findall(r"VERDICT:\W*(REAL|NOT_REAL)", said)
    venvs = fr.warm_copy(args, d / "jv")
    j = subprocess.run(["docker", "run", "-i", *fr.HARD, "--network", "none", "-v", f"{SRC}:/src:ro", "-v",
                        f"{d}/base:/base:ro", "-v", f"{d}/repo:/cand:ro", "-v", f"{venvs}:/out/venvs", "--entrypoint",
                        "python", fr.IMAGE, "-c", JUDGE], text=True, capture_output=True, timeout=2400, check=False)
    line = next((x for x in j.stdout.splitlines() if x.startswith("@@")), None)
    for n in ("venvs", "jv"):
        shutil.rmtree(d / n, ignore_errors=True)
    judged = json.loads(line[2:]) if line else {"judge_error": j.stderr[-600:]}
    return {"finding": f, "verdict": m[-1] if m else None, "usd": final.get("total_cost_usd"), "said": said[-500:],
            **judged}


def main() -> None:
    ap = argparse.ArgumentParser()
    for k in ("--git", "--out", "--claude", "--ledger"):
        ap.add_argument(k, type=lambda s: Path(s).resolve(), required=True)
    ap.add_argument("--merge", required=True)
    ap.add_argument("--python", required=True)
    ap.add_argument("--tag", required=True)
    ap.add_argument("--total-usd", type=float, required=True)
    ap.add_argument("--run-usd", type=float, default=1.0)
    ap.add_argument("--model", default="claude-haiku-5-5,claude-opus-5-5")
    ap.add_argument("--review-only", action="store_true")
    args = ap.parse_args()
    work = args.out / "detect" / args.tag
    if not (work / "review.json").exists():
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        export(args.git, args.merge, work / "repo")
        (work / "pr.diff").write_bytes(_git(args.git, "diff", f"{args.merge}^1", args.merge))
        fr.up(args)
        (work / "review.json").write_text(json.dumps(review(work, args), indent=1))
    else:
        fr.up(args)
    rev = json.loads((work / "review.json").read_text())
    print(len(rev["units"]), "units", len(rev["findings"]), "findings", flush=True)
    if args.review_only:
        return
    for i, f in enumerate(x for x in rev["findings"] if x.get("source") == "llm"):
        out = verify(i, f, work, args)
        with (work / "verified.jsonl").open("a") as fh:
            fh.write(json.dumps(out) + "\n")
        print(i, out["verdict"], out.get("proven"), out["usd"], f.get("title"), flush=True)


if __name__ == "__main__":
    main()
