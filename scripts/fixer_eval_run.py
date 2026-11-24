"""Run the paired fixer eval (#167): each (task, arm, repeat) in its own offline container, then judge it.

    python scripts/fixer_eval_run.py --tasks tasks.json --git am --out DIR --n 5 --repeats 2 --claude BIN

Needs the proxy network up (``--up`` starts it). Arms: ``A0`` a plain bug report; ``A1`` the full brief plus
an offline copy of the evidence bar. Runs already recorded in ``results.jsonl`` are not run or paid for again.
"""
import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))
from auditor.fixer_eval import Task, export, sample

IMAGE, NET, PROXY = "fixer-eval:pinned", "fixer-eval", "fixer-proxy"
HARD = ["--rm", "--init", "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop", "ALL", "--security-opt",
        "no-new-privileges", "--memory", "4g", "--pids-limit", "512", "-e", "HOME=/tmp"]


def up(args: argparse.Namespace) -> None:
    subprocess.run(["docker", "network", "create", "--internal", NET], capture_output=True, check=False)
    subprocess.run(["docker", "rm", "-f", PROXY], capture_output=True, check=False)
    subprocess.run(["docker", "run", "-d", "--name", PROXY, *HARD, "-e", "ANTHROPIC_API_KEY", "-e",
                    f"FIXER_MODEL={args.model}", "-e", f"FIXER_TOTAL_USD={args.total_usd}", "-e",
                    f"FIXER_RUN_USD={args.run_usd}", "-e", "AI_AUDIT_SPEND_DB=/ledger/llm_spend.db", "-v",
                    f"{SRC}:/src:ro", "-v", f"{args.ledger}:/ledger", "-w", "/src", "--entrypoint", "python", IMAGE,
                    "-m", "auditor.fixer_proxy"], check=True)
    subprocess.run(["docker", "network", "connect", NET, PROXY], check=True)
    time.sleep(3)


def prompt(task: Task, arm: str, python: str) -> str:
    p = (f"Fix this bug in the repository in the current directory.\n\nFile: {task.path}\nTitle: {task.title}\n\n"
         f"{task.description}\n\nAdd or update a test that shows the bug, and keep the change scoped to it. There is "
         f"no internet access and nothing can be installed. Run tests with:\n  PYTHONPATH=src:. {python} -m pytest -q <files>\n"
         "When you are done, say whether the bug is fixed.")
    if arm == "A1":
        p += (f"\n\nRecommendation from the audit: {task.recommendation}\n\nAcceptance: a test from your change must "
              "fail on the original code and pass with it. Check that with:\n  python /src/scripts/"
              "fixer_eval_validate.py\nIf the status is not `resolved`, improve the fix or the test and check again "
              "(at most 3 checks).")
    return p


def warm_copy(args: argparse.Namespace, dest: Path) -> Path:
    """This run's own copy of the test envs: the cache needs a writable lock, and no fixer may touch another's."""
    shutil.copytree(args.out / "venvs", dest, symlinks=True)
    return dest


def judge_in_container(task: Task, cand: Path, args: argparse.Namespace) -> dict:
    code = ("import sys,json;sys.path.insert(0,'/src');from pathlib import Path;from auditor.fixer_eval import *;"
            "t=Task(**json.loads(sys.stdin.read()));w=Path('/tmp/w');w.mkdir();"
            "print('@@'+json.dumps(judge(t,Path('/cand'),Path('/am'),w,Path('/out/venvs'))))")
    venvs = warm_copy(args, cand.parent / "judge-venvs")
    r = subprocess.run(["docker", "run", "-i", *HARD, "--network", "none", "-e", "GIT_CONFIG_COUNT=1", "-e",
                        "GIT_CONFIG_KEY_0=safe.directory", "-e", "GIT_CONFIG_VALUE_0=*", "-v", f"{SRC}:/src:ro", "-v",
                        f"{cand}:/cand:ro", "-v", f"{args.git}:/am:ro", "-v", f"{venvs}:/out/venvs",
                        "--entrypoint", "python", IMAGE, "-c", code], input=json.dumps(asdict(task)), text=True,
                       capture_output=True, timeout=2400, check=False)
    shutil.rmtree(venvs, ignore_errors=True)
    line = next((x for x in r.stdout.splitlines() if x.startswith("@@")), None)
    return json.loads(line[2:]) if line else {"correct": None, "judge_error": r.stderr[-800:]}


def one(task: Task, arm: str, rep: int, args: argparse.Namespace) -> dict:
    run = f"{args.tag}-{task.pack_id}-{arm}-{rep}"
    work = args.out / "runs" / run
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    export(args.git, task.base_sha, work / "repo")
    export(args.git, task.base_sha, work / "base")
    t0 = time.monotonic()
    text = prompt(task, arm, args.python[task.base_sha[:8]])
    name = f"fixer-{run}"[:100]
    cmd = ["docker", "run", "--name", name, *HARD, "--network", NET, "-e",
           f"ANTHROPIC_BASE_URL=http://{PROXY}:8080/run/{run}", "-e", "ANTHROPIC_API_KEY=none", "-e",
           "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1", "-v", f"{work}/repo:/work/repo", "-v",
           f"{warm_copy(args, work / 'venvs')}:/out/venvs", "-v", f"{args.claude}:/usr/local/bin/claude:ro"]
    if arm == "A1":
        cmd += ["-v", f"{work}/base:/base:ro", "-v", f"{SRC}:/src:ro"]
    cmd += ["-w", "/work/repo", "--entrypoint", "claude", IMAGE, "--bare", "-p", text, "--model", args.model,
            "--effort", args.effort, "--output-format", "stream-json", "--verbose", "--tools", "Bash,Read,Edit,Write,Grep,Glob",
            "--dangerously-skip-permissions", "--no-session-persistence"]
    try:
        r = subprocess.run(cmd, text=True, capture_output=True, timeout=args.minutes * 60, check=False)
        (work / "claude.json").write_text(r.stdout + "\n" + r.stderr)
        exit_reason = f"exit {r.returncode}"
        try:
            final = json.loads(r.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            final = {}
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "kill", name], capture_output=True, check=False)
        exit_reason, final = "timeout", {}
    shutil.rmtree(work / "venvs", ignore_errors=True)
    secs = round(time.monotonic() - t0)
    return {"run": run, "pack_id": task.pack_id, "arm": arm, "rep": rep, "exit": exit_reason, "seconds": secs,
            "model": args.model, "effort": args.effort, "turns": final.get("num_turns"),
            "cli_usd": final.get("total_cost_usd"), "is_error": final.get("is_error"),
            "said": str(final.get("result"))[-600:], **judge_in_container(task, work / "repo", args)}


def main() -> None:
    ap = argparse.ArgumentParser()
    for k in ("--tasks", "--git", "--out", "--claude", "--ledger"):
        ap.add_argument(k, type=lambda s: Path(s).resolve(), required=True)
    ap.add_argument("--python", required=True, type=lambda x: dict(p.split("=", 1) for p in x.split(",")),
                    help="base sha (8)=the test env's interpreter in the container, comma-separated")
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--repeats", type=int, default=2)
    ap.add_argument("--model", default="claude-opus-5-5")
    ap.add_argument("--effort", default="medium")
    ap.add_argument("--minutes", type=int, default=20)
    ap.add_argument("--total-usd", type=float, default=20)
    ap.add_argument("--run-usd", type=float, default=1.5)
    ap.add_argument("--seed", default="2026-11-24")
    ap.add_argument("--tag", default="pilot")
    ap.add_argument("--max-runs", type=int, default=0)
    ap.add_argument("--only", type=lambda x: set(x.split(",")), help="pack ids to sample from")
    ap.add_argument("--arms", default="A0,A1")
    ap.add_argument("--up", action="store_true")
    args = ap.parse_args()
    if args.up:
        up(args)
    tasks = sample([Task(**t) for t in json.loads(args.tasks.read_text())["tasks"]
                    if not args.only or t["pack_id"] in args.only], args.n, args.seed)
    plan = [(t, arm, rep) for t in tasks for arm in args.arms.split(",") for rep in range(args.repeats)]
    random.Random(args.seed).shuffle(plan)
    log = args.out / "results.jsonl"
    done = {json.loads(x)["run"] for x in log.read_text().splitlines()} if log.exists() else set()
    ran = 0
    for t, arm, rep in plan:
        if f"{args.tag}-{t.pack_id}-{arm}-{rep}" in done or (args.max_runs and ran >= args.max_runs):
            continue
        ran += 1
        r = one(t, arm, rep, args)
        with log.open("a") as fh:
            fh.write(json.dumps(r) + "\n")
        print(r["run"], r["exit"], r["seconds"], r["cli_usd"], "correct:", r["correct"], flush=True)


if __name__ == "__main__":
    main()
