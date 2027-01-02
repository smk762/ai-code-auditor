"""Run the paired fixer eval (#167): each (task, fixer, arm, repeat) in its own offline container, then judge it.

    python scripts/fixer_eval_run.py --tasks DIR --out DIR --claude BIN --dry-run      # the price, nothing else
    python scripts/fixer_eval_run.py --tasks DIR --out DIR --claude BIN --up --yes     # pay for it

``--tasks`` is the admission output (``scripts/fixer_eval_admit.py``): one ``<repo>.json`` per repo and
the warmed test envs under ``venvs/<repo>``. Every run prints the price of its plan first; without ``--yes``
it stops there, and ``--dry-run`` exits there without touching docker, the proxy or the network.

Arms: ``A0`` a plain bug report; ``A1`` the full brief plus an offline copy of the evidence bar. Fixers:
``model:effort`` pairs, run through Claude Code in a container whose only route out is the metering proxy
(``auditor/fixer_proxy.py``, spend lane ``fixer_eval``). Runs already in ``results.jsonl`` are not run or
paid for again. Results are a report: nothing that resolves, closes or measures packs reads them.
"""
import argparse
import json
import os
import random
import secrets
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # the repo root: ROOT below reads it back
from auditor import agent_box, limits
from auditor import fixer_eval_stats as stats
from auditor.env_loader import load_env_file
from auditor.fixer_eval import (
    ARMS,
    FixerResult,
    Task,
    attempt,
    diff_trees,
    export,
    sample,
)
from auditor.spend_ledger import model_rates
from auditor.textio import LENIENT_TEXT, decode_lenient

SRC = Path(sys.path[0])
IMAGE, NET, PROXY = "fixer-eval:pinned", "fixer-eval", "fixer-proxy"
HARD = ["--rm", "--init", "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop", "ALL", "--security-opt",
        "no-new-privileges", "--memory", "4g", "--pids-limit", "512", "-e", "HOME=/tmp"]
# the judge and A1's checker run tests through auditor/netns.py, which needs unshare: compose gives the API
# the same profile. Both arms' fixers get it, so the arms differ only in their prompt and the checker.
USERNS = ["--security-opt", f"seccomp={SRC / 'docker' / 'seccomp-userns.json'}"]
# git may read the mirror mount whoever owns it, and no other tree: the candidate's is never a trusted repository
GIT_ENV = ["-e", "GIT_CONFIG_COUNT=1", "-e", "GIT_CONFIG_KEY_0=safe.directory", "-e", "GIT_CONFIG_VALUE_0=/mirror"]
CHECK = [*HARD, *USERNS, "--network", "none", *GIT_ENV]
PILOT = Path.home() / ".local/share/fixer-eval/results.jsonl"
PROXY_KEY = Path.home() / ".local/share/fixer-eval/proxy.key"
PILOT_MODEL = "claude-opus-5-5"
CHECKER = "python /src/scripts/fixer_eval_validate.py"


def load_tasks(path: Path) -> list[Task]:
    files = sorted(path.glob("*.json")) if path.is_dir() else [path]
    return [Task(**t) for f in files for t in json.loads(f.read_text(encoding="utf-8"))["tasks"]]


# ── price ────────────────────────────────────────────────────────────────────

def pilot_per_run(ledger_db: Path, pilot: Path) -> list[float]:
    """The pilot's measured USD per fixer run (read-only on the ledger)."""
    runs = {r["run"] for r in stats.load(pilot)}
    con = sqlite3.connect(f"{ledger_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT COALESCE(note,''), cost_usd FROM spend WHERE lane = 'fixer_eval'").fetchall()
    finally:
        con.close()
    return stats.pilot_costs(rows, runs)


def scale(model: str) -> float:
    """*model*'s list price against the pilot model's; input and output must scale alike for this to hold."""
    (pi, po), (mi, mo) = model_rates(PILOT_MODEL), model_rates(model)
    if not pi or not po or abs(mi / pi - mo / po) > 1e-9:
        raise SystemExit(f"{model}: input and output prices don't scale alike, so the pilot can't price it")
    return mo / po


def price_table(n_tasks: int, n_min: int, fixers: list[str], costs: list[float], args: argparse.Namespace) -> str:
    if not costs:
        raise SystemExit("no pilot runs in the ledger to price from")
    mean, top = sum(costs) / len(costs), max(costs)
    lines = [(f"Pilot: {len(costs)} runs of {PILOT_MODEL} (medium), USD/run mean {mean:.3f}, max {top:.3f}; "
              "standard rate (fixer runs can't use the Batch API). Other models scaled by list price, same tokens."),
             f"{'plan':<14}{'fixer':<28}{'tasks':>6}{'runs':>6}{'$/run':>8}{'expected':>10}{'high':>9}{'cap':>9}"]
    for label, n in (("full", n_tasks), (f"min ({n_min})", min(n_min, n_tasks))):
        per = {f: mean * scale(f.split(":")[0]) for f in fixers}
        hi = {f: top * scale(f.split(":")[0]) for f in fixers}
        for r in stats.price(n, fixers=per, high=hi, arms=len(args.arms.split(",")), repeats=args.repeats,
                             run_cap=args.run_usd):
            high = "n/a" if r["high_usd"] is None else f"{r['high_usd']:.2f}"
            lines.append(f"{label:<14}{r['fixer']:<28}{r['tasks']:>6}{r['runs']:>6}{r['usd_per_run']:>8.3f}"
                         f"{r['expected_usd']:>10.2f}{high:>9}{r['cap_bound_usd']:>9.2f}")
    lines.append("Judging and admission call no model. Proxy caps: --total-usd (lifetime, this lane) and --run-usd.")
    return "\n".join(lines)


# ── the fixer and the judge, in containers ───────────────────────────────────

def proxy_key(path: Path | None = None) -> str:
    """The key a fixer must send the proxy (``FIXER_PROXY_KEY``): made once, kept 0600 outside the repo, so
    a later run without ``--up`` reaches the proxy that ``--up`` started. Never put on a command line."""
    path = path or PROXY_KEY
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary_path = Path(temporary)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(secrets.token_urlsafe(32))
                f.flush()
                os.fsync(f.fileno())
            try:
                os.link(temporary_path, path)
            except FileExistsError:
                pass
        finally:
            temporary_path.unlink(missing_ok=True)
    key = _read_key_file(path).strip()
    if not key:
        raise ValueError(f"empty proxy key in {path}")
    return key


def _read_key_file(path: Path) -> str:
    """The key file's text, refused unless it is a regular file that only its owner can read. The mode is
    checked on the open descriptor (O_NOFOLLOW: a planted symlink is not followed), so a key that a manual
    copy, a restore or a backup tool left at 0644 is never used."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077:
            raise ValueError(f"{path} must be a regular file only its owner can read (chmod 600), "
                             f"not mode {stat.S_IMODE(st.st_mode):o}")
        return decode_lenient(f.read())


_DOCKER_TIMEOUT_S = 120
_DOCKER_QUICK_TIMEOUT_S = 30


def network() -> None:
    """The fixers' network, made when missing; exits with the reason when it is one the host has an address on.
    Every paid run calls it, with ``--up`` or without: a run without it uses the network an earlier one made."""
    try:
        agent_box.isolated_network(NET, run=subprocess.run, recreate=(
            f"once no eval is running, run `docker rm -f {PROXY}`, `docker network rm {NET}` and this again with --up"))
    except agent_box.BoxRefused as exc:
        raise SystemExit(str(exc)) from None
    except (subprocess.SubprocessError, OSError) as exc:  # docker's own reason is in stderr, which str(exc) leaves out
        why = (getattr(exc, "stderr", "") or str(exc)).strip()
        raise SystemExit(f"docker network {NET} couldn't be set up: {why}") from None


def up(args: argparse.Namespace, models: str) -> None:
    network()
    limits.load()  # refuses a broken link or a bad file here: left out below, the proxy would run on the default caps
    subprocess.run(["docker", "rm", "-f", PROXY], capture_output=True, check=False, timeout=_DOCKER_QUICK_TIMEOUT_S)
    # The proxy's spend caps are the host's: config/limits.yaml in the mounted checkout (/src), and the host's own
    # limits file, by its directory, so an edit saved by a rename is read too.
    local = limits.local_path().resolve()
    caps = (["-v", f"{local.parent}:/limits:ro", "-e", f"{limits.LOCAL_ENV}=/limits/{local.name}"]
            if local.exists() else [])
    subprocess.run(["docker", "run", "-d", "--name", PROXY, *HARD, "-e", "ANTHROPIC_API_KEY", "-e",
                    f"FIXER_MODEL={models}", "-e", f"FIXER_TOTAL_USD={args.total_usd}", "-e",
                    f"FIXER_RUN_USD={args.run_usd}", "-e", "AI_AUDIT_SPEND_DB=/ledger/llm_spend.db",
                    # every interface of the container: no port is published to the host, and the fixers on
                    # the internal network reach it there (the module's own default is loopback). It is on
                    # the default bridge too (its route out), where the host and other containers reach it,
                    # so it serves only requests that carry FIXER_PROXY_KEY.
                    "-e", "FIXER_PROXY_BIND=0.0.0.0", "-e", "FIXER_PROXY_KEY", "-v",
                    f"{SRC}:/src:ro", "-v", f"{args.ledger}:/ledger", *caps, "-w", "/src", "--entrypoint", "python",
                    IMAGE, "-m", "auditor.fixer_proxy"], check=True, timeout=_DOCKER_TIMEOUT_S,
                   env={**os.environ, "FIXER_PROXY_KEY": proxy_key()})
    subprocess.run(["docker", "network", "connect", NET, PROXY], check=True, timeout=_DOCKER_QUICK_TIMEOUT_S)
    wait_running(PROXY)


def wait_running(name: str, *, settle_s: float = 3.0, poll_s: float = 0.5) -> None:
    """Return once container *name* has stayed running for *settle_s*; raise with its last log lines when it
    exits first. ``docker run -d`` succeeds as soon as the container starts, so a proxy that dies at startup (no
    key, a bad limits.yaml, an unwritable ledger) would otherwise send every fixer to a dead endpoint."""
    deadline = time.monotonic() + settle_s
    while True:
        r = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", name], capture_output=True, text=True,
                           check=False, timeout=_DOCKER_QUICK_TIMEOUT_S)
        if r.returncode != 0 or (r.stdout or "").strip() != "true":
            logs = subprocess.run(["docker", "logs", "--tail", "20", name], capture_output=True, text=True,
                                  check=False, timeout=_DOCKER_QUICK_TIMEOUT_S)
            raise RuntimeError(f"{name} is not running after start: "
                               f"{((logs.stderr or "") + (logs.stdout or "")).strip()[-800:] or (r.stderr or "").strip()}")
        if time.monotonic() >= deadline:
            return
        time.sleep(poll_s)


def _env_dir(cache: Path, venv: str) -> str:
    """The cache's top-level directory that holds `venv`. An absolute venv (as `_record_env` writes for an
    interpreter it can't relate to the cache) is taken relative to the cache; one outside it is refused, so a
    copy never targets "/" or anything beyond the cache."""
    path = Path(venv)
    if path.is_absolute():
        try:
            path = path.relative_to(cache) if path.is_relative_to(cache) else path.resolve().relative_to(
                cache.resolve())
        except ValueError:
            raise ValueError(f"task env {venv!r} is outside the venv cache {cache}") from None
    if not path.parts or path.parts[0] in ("", ".", "..") or ".." in path.parts:
        raise ValueError(f"task env {venv!r} is outside the venv cache {cache}")
    return path.parts[0]


def venv_copy(args: argparse.Namespace, task: Task, dest: Path) -> Path:
    """This run's own copy of its task's test env: the cache needs a writable lock, and no run may touch
    another's. Only the task's env (and uv's interpreters, which a non-default env links to) is copied:
    a repo's whole cache can be tens of GB. Paths inside the env are the container's, so they still hold."""
    cache = args.tasks / "venvs" / task.repo
    env = _env_dir(cache, task.venv) if task.venv else ""
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    # ".uv-python" in a cache built before #1294, ".uv-python-<hash of its path>" since
    for name in ({env, *(p.name for p in cache.glob(".uv-python*"))} if task.venv
                 else {p.name for p in cache.iterdir()}):
        if (cache / name).is_dir():
            shutil.copytree(cache / name, dest / name, symlinks=True)
    return dest


def remove_tree(path: Path) -> None:
    """Delete *path* after a container wrote into it. A file the container made under another uid can't be
    unlinked by the host user, and rmtree(ignore_errors=True) would skip it with no sign. Such leftovers are
    removed by a throwaway root container that mounts only their parent, and a warning says if any remain."""
    shutil.rmtree(path, ignore_errors=True)
    if not path.exists():
        return
    name = f"fixer-eval-rm-{secrets.token_hex(8)}"
    try:
        subprocess.run(["docker", "run", "--rm", "--name", name, "--user", "0:0", "--network", "none",
                        "--entrypoint", "sh", "-v", f"{path.parent}:/rm", IMAGE, "-c",
                        f"rm -rf /rm/{shlex.quote(path.name)}"], capture_output=True, check=False, timeout=600)
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False, timeout=60)
    if path.exists():
        print(f"warning: could not remove {path}; its files are left behind", file=sys.stderr, flush=True)


class ClaudeCodeFixer:
    """Claude Code in a container on the proxy's internal network: no real key (only the proxy's access key),
    no host env, only the base tree."""

    def __init__(self, model: str, effort: str, run: str, args: argparse.Namespace, *, checker: bool) -> None:
        self.name = f"{model}:{effort}"
        self.model, self.effort, self.run, self.args, self.checker = model, effort, run, args, checker

    def fix(self, task: Task, prompt: str, tree: Path) -> FixerResult:
        work = tree.parent.parent
        base = work / "base" / "repo"
        shutil.rmtree(base.parent, ignore_errors=True)
        export(self.args.mirrors / task.repo, task.base_sha, base)
        name = f"fixer-{self.run}"[:100]
        cmd = ["docker", "run", "--name", name, *HARD, *USERNS, "--network", NET, "-e",
               f"ANTHROPIC_BASE_URL=http://{PROXY}:8080/run/{self.run}", "-e", "ANTHROPIC_API_KEY", "-e",
               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1", "-v", f"{tree}:/work/repo", "-v",
               f"{venv_copy(self.args, task, work / 'venvs')}:/out/venvs", "-v",
               f"{self.args.claude}:/usr/local/bin/claude:ro"]
        if self.checker:
            cmd += ["-v", f"{base}:/base:ro", "-v", f"{SRC}:/src:ro"]
        cmd += ["-w", "/work/repo", "--entrypoint", "claude", IMAGE, "--bare", "-p", prompt, "--model", self.model,
                "--effort", self.effort, "--output-format", "stream-json", "--verbose", "--tools",
                "Bash,Read,Edit,Write,Grep,Glob", "--dangerously-skip-permissions", "--no-session-persistence"]
        t0 = time.monotonic()
        final: dict = {}
        try:
            # the fixer's API key is the proxy's access key, never the real one (that stays in the proxy)
            r = subprocess.run(cmd, **LENIENT_TEXT, capture_output=True, timeout=self.args.minutes * 60, check=False,
                               env={**os.environ, "ANTHROPIC_API_KEY": proxy_key()})
            (work / "claude.json").write_text(r.stdout + "\n" + r.stderr)
            exit_reason = "done" if r.returncode == 0 else f"error: exit {r.returncode}"
            try:
                final = json.loads(r.stdout.strip().splitlines()[-1])
            except (json.JSONDecodeError, IndexError):
                final = {}
            if not isinstance(final, dict):  # a bare number, string or list is not a result object
                final = {}
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "kill", name], capture_output=True, check=False, timeout=_DOCKER_QUICK_TIMEOUT_S)
            exit_reason = "timeout"
        secs = time.monotonic() - t0
        remove_tree(work / "venvs")
        usage = {"usd": final.get("total_cost_usd"), "turns": final.get("num_turns"), "is_error": final.get("is_error"),
                 "tokens": final.get("usage"), "said": str(final.get("result"))[-600:]}
        return FixerResult(diff_trees(base, tree), secs, usage, exit_reason)


def judge_in_container(task: Task, cand: Path, args: argparse.Namespace) -> dict:
    # The verdict line carries a per-call tag sent on stdin, and only the last line with the tag counts. The
    # candidate's code runs in child processes (its tests, under auditor/netns.py's user namespace and
    # Landlock, with their output captured), never in this interpreter; it may print anything, a
    # verdict-looking line included. The bootstrap makes itself non-dumpable before it reads the tag, so no
    # child of the same uid can read it from /proc/<pid>/mem or reach its stdout through /proc/<pid>/fd: the
    # container drops CAP_SYS_PTRACE, and the host's ptrace_scope may be 0.
    tag = f"@@{secrets.token_hex(16)}:"
    # not an assert: -O (PYTHONOPTIMIZE) would drop it, and the guard would silently not run
    code = ("import ctypes\n"
            "if ctypes.CDLL(None,use_errno=True).prctl(4,0,0,0,0)!=0: raise SystemExit('PR_SET_DUMPABLE')\n"
            "import sys,json;sys.path.insert(0,'/src');from pathlib import Path;from auditor.fixer_eval import *;"
            "d=json.loads(sys.stdin.read());t=Task(**d['task']);w=Path('/tmp/w');w.mkdir();"
            "r=judge(t,Path('/cand'),Path('/mirror'),w,Path('/out/venvs'));print(d['tag']+json.dumps(r),flush=True)")
    venvs = venv_copy(args, task, cand.parent.parent / "judge-venvs")
    name = f"fixer-judge-{secrets.token_hex(6)}"
    try:
        r = subprocess.run(["docker", "run", "-i", "--name", name, *CHECK, "-v", f"{SRC}:/src:ro", "-v",
                            f"{cand}:/cand:ro", "-v", f"{args.mirrors / task.repo}:/mirror:ro", "-v",
                            f"{venvs}:/out/venvs", "--entrypoint", "python", IMAGE, "-c", code],
                           input=json.dumps({"task": asdict(task), "tag": tag}), **LENIENT_TEXT,
                           capture_output=True, timeout=2400, check=False)
    except subprocess.TimeoutExpired:
        # the timeout kills only the docker client: remove the container before its venv mount goes
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False, timeout=_DOCKER_QUICK_TIMEOUT_S)
        return {"correct": None, "judge_error": "judge timed out after 2400s"}
    finally:
        remove_tree(venvs)
    lines = [x for x in r.stdout.splitlines() if x.startswith(tag)]
    try:
        return json.loads(lines[-1][len(tag):])
    except (IndexError, json.JSONDecodeError):
        return {"correct": None, "judge_error": r.stderr[-800:]}


def image_id() -> str:
    r = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", IMAGE], capture_output=True, text=True,
                       check=False, timeout=_DOCKER_QUICK_TIMEOUT_S)
    if r.returncode != 0:
        raise RuntimeError(f"docker image inspect {IMAGE} failed: {(r.stderr or '').strip()}")
    return r.stdout.strip()


def _fixers(value: str) -> str:
    """``--fixers``, refused before anything is priced or started when a pair isn't ``model:effort``."""
    for pair in value.split(","):
        model, _, effort = pair.partition(":")
        if not model or not effort or ":" in effort:
            raise argparse.ArgumentTypeError(f"{pair!r} is not model:effort (such as claude-opus-5-5:medium)")
    return value


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", type=lambda s: Path(s).resolve(), required=True, help="admission output dir")
    ap.add_argument("--out", type=lambda s: Path(s).resolve(), required=True)
    ap.add_argument("--claude", type=lambda s: Path(s).resolve(), required=True)
    ap.add_argument("--mirrors", type=lambda s: Path(s).resolve(), default=Path.home() / "mirrors")
    ap.add_argument("--ledger", type=lambda s: Path(s).resolve(), default=SRC / "index",
                    help="the dir holding llm_spend.db")
    ap.add_argument("--pilot", type=Path, default=PILOT, help="the pilot's results.jsonl, for the per-run price")
    ap.add_argument("--fixers", type=_fixers, default="claude-opus-5-5:medium", help="model:effort, comma-separated")
    ap.add_argument("--n", type=int, default=0, help="tasks to sample (0 = every admitted task)")
    ap.add_argument("--repeats", type=int, default=2)
    ap.add_argument("--arms", default=",".join(ARMS))
    ap.add_argument("--minutes", type=int, default=20)
    ap.add_argument("--total-usd", type=float, default=20)
    ap.add_argument("--run-usd", type=float, default=1.5)
    ap.add_argument("--seed", default="2026-12-03")
    ap.add_argument("--tag", default="eval")
    ap.add_argument("--max-runs", type=int, default=0)
    ap.add_argument("--runs-log", type=lambda s: Path(s).resolve(), default=SRC / "reports" / "pack_loop",
                    help="the pack loop's daily run logs: tasks whose pack a session failed on first are reported apart")
    ap.add_argument("--up", action="store_true", help="start the proxy and its network first")
    ap.add_argument("--dry-run", action="store_true", help="print the price and exit: no docker, no model call")
    ap.add_argument("--yes", action="store_true", help="run (and pay) after printing the price")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse(argv)
    admitted = [t for t in load_tasks(args.tasks) if t.verdict == "admitted"]
    chosen = sample(admitted, args.n or len(admitted), args.seed)
    fixers = args.fixers.split(",")
    print(price_table(len(chosen), stats.MIN_TASKS, fixers, pilot_per_run(args.ledger / "llm_spend.db", args.pilot),
                      args))
    if args.dry_run or not args.yes:
        if not args.dry_run:
            print("Not run: pass --yes to run and pay for it.")
        return
    if args.up:
        load_env_file()  # .env may name the host's limits file (AI_AUDIT_LOCAL_LIMITS); nothing else here reads it
        up(args, ",".join(sorted({f.split(":")[0] for f in fixers})))
    else:
        network()
    plan = [(t, f, arm, rep) for t in chosen for f in fixers for arm in args.arms.split(",")
            for rep in range(args.repeats)]
    random.Random(args.seed).shuffle(plan)
    log = args.out / "results.jsonl"
    args.out.mkdir(parents=True, exist_ok=True)
    done = {r["run"] for r in stats.load(log)}
    img, ran = image_id(), 0
    for t, f, arm, rep in plan:
        model, effort = f.split(":")
        run = f"{args.tag}-{model}-{effort}-{t.pack_id}-{arm}-{rep}"
        if run in done or (args.max_runs and ran >= args.max_runs):
            continue
        ran += 1
        work = args.out / "runs" / run
        shutil.rmtree(work, ignore_errors=True)
        fixer = ClaudeCodeFixer(model, effort, run, args, checker=arm == "A1")
        r = attempt(t, arm, fixer, args.mirrors / t.repo, work, python=f"/out/venvs/{t.venv}", checker=CHECKER,
                    judge_fn=lambda task, cand: judge_in_container(task, cand, args))
        r = {"run": run, "rep": rep, "tag": args.tag, "image": img, "model": model, "effort": effort, **r}
        with log.open("a") as fh:
            fh.write(json.dumps(r) + "\n")
        print(run, r["exit"], r["seconds"], (r.get("usage") or {}).get("usd"), "correct:", r["correct"], flush=True)
    hard = stats.failed_first_from(args.runs_log)
    print(json.dumps({k: v for k, v in stats.analyze(stats.load(log), hard=hard).items() if k != "tasks"}, indent=1))


if __name__ == "__main__":
    main()
