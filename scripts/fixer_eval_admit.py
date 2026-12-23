"""Task admission for the fixer eval (#167), every repo, no model calls.

    python scripts/fixer_eval_admit.py --out ~/.local/share/fixer-eval/admit [--repos a,b] [--jobs 4]

For each repo with ``repro``-proven packs, two containers from the eval's image, with the mirror mounted
read-only (only ``git rev-list``/``show``/``archive`` read it):

1. **warm**, with a network: find each task's reference commit, export its base and build its test envs
   (installs need the package index). No test runs here.
2. **admit**, ``--network none``: the controls. The no-op (base plus the hidden tests) must fail every
   hidden test and the reference (plus the cited file's fix) must pass them, twice. Tests also run
   through ``auditor/netns.py`` as validate_patch's do.

Writes ``<out>/<repo>.json`` (tasks and verdicts; it quotes pack titles, so keep ``--out`` outside git) and
the warmed envs under ``<out>/venvs/<repo>``, which the runner copies into each fixer's container.
"""
import argparse
import json
import logging
import os
import re
import secrets
import signal
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# the scripts dir first, so the repo root ends up at sys.path[0] (ROOT below reads it back)
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fixer_eval_run import CHECK, GIT_ENV, HARD, IMAGE

from auditor.textio import LENIENT_TEXT

logger = logging.getLogger(__name__)

SRC = Path(sys.path[0])
PACKS = Path.home() / "ai-code-auditor" / "reports" / "agent_packs"


def repos_with_repro(packs: Path) -> Counter:
    from auditor import yamlio
    from auditor.evidence import proves_a_bug

    out: Counter = Counter()
    for f in packs.glob("pack-*.yaml"):
        p = yamlio.safe_load(f.read_text(encoding="utf-8")) or {}
        ev = (p.get("verification") or {}).get("evidence") or {}
        if p.get("status") == "resolved" and proves_a_bug(ev):
            out[(p.get("repo") or {}).get("name")] += 1
    return out


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess | None:
    """``docker run`` *cmd* under a name; None on timeout, after removing the container (the timeout kills
    only the docker client, and the container would keep running and writing into ``--out``)."""
    name = f"fixer-admit-{secrets.token_hex(6)}"
    cmd = [*cmd[:2], "--name", name, *cmd[2:]]
    try:
        return subprocess.run(cmd, capture_output=True, **LENIENT_TEXT, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        _remove_container(name)
        return None


# A stuck docker daemon must not hang admission. Long enough for a live daemon to remove a container.
_RM_TIMEOUT_S = 60.0


def _remove_container(name: str, timeout: float = _RM_TIMEOUT_S) -> bool:
    """``docker rm -f`` *name*, bounded. The wait has a timeout, and so does the wait after the kill: a
    grandchild holding the pipe (or a client in uninterruptible sleep) must not hang the caller."""
    # Not a context manager: ``Popen.__exit__`` waits with no timeout, which is the hang this avoids.
    proc = subprocess.Popen(["docker", "rm", "-f", name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        proc.wait(timeout=timeout)
        if proc.returncode == 0:
            return True
        logger.warning("docker rm -f %s failed with code %s", name, proc.returncode)
        return False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # the client and whatever it started in its group
        except OSError:
            pass
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            logger.warning("docker rm -f %s timed out after SIGKILL", name)
            return False
        if proc.returncode == 0:
            return True
        logger.warning("docker rm -f %s timed out and was killed", name)
        return False


_REPO_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _checked_repo(repo: str) -> str:
    """*repo* as a single path segment, or ValueError: it is joined under ``--out`` and ``--mirrors``."""
    if repo in {".", ".."} or not _REPO_NAME.fullmatch(repo):
        raise ValueError(f"not a repo name: {repo!r}")
    return repo


def one(repo: str, args: argparse.Namespace) -> dict:
    repo = _checked_repo(repo)
    venvs = args.out / "venvs" / repo
    venvs.mkdir(parents=True, exist_ok=True)
    mounts = ["-v", f"{SRC}:/src:ro", "-v", f"{args.packs}:/packs:ro", "-v", f"{args.mirrors / repo}:/mirror:ro",
              "-v", f"{venvs}:/out/venvs", "-v", f"{args.out}:/out/admit", "-w", "/src", "--entrypoint", "python"]
    base = ["-m", "auditor.fixer_eval", "--repo", repo, "--packs", "/packs", "--mirror", "/mirror",
            "--venvs", "/out/venvs"]
    warm = _run(["docker", "run", *HARD, *GIT_ENV, *mounts, IMAGE, *base, "--out",
                 f"/out/admit/warm/{repo}.json", "--warm-only"], args.hours * 3600)
    if warm is None:
        return {"repo": repo, "error": f"warm: timed out after {args.hours}h"}
    if warm.returncode:
        return {"repo": repo, "error": f"warm: {warm.stderr[-400:]}"}
    r = _run(["docker", "run", *CHECK, *mounts, IMAGE, *base, "--out", f"/out/admit/{repo}.json"], args.hours * 3600)
    if r is None:
        return {"repo": repo, "error": f"admit: timed out after {args.hours}h"}
    if r.returncode:
        return {"repo": repo, "error": f"admit: {r.stderr[-400:]}"}
    return json.loads(r.stdout.strip().splitlines()[-1])


def _one_safely(repo: str, args: argparse.Namespace) -> dict:
    """:func:`one`, with any failure reported as that repo's error so the other repos and the summary go on."""
    try:
        return one(repo, args)
    except Exception as exc:  # noqa: BLE001 — one repo's failure must not end a multi-hour run
        return {"repo": repo, "error": f"{type(exc).__name__}: {exc}"[:400]}


def summary(out: Path) -> dict:
    rows = {}
    for f in sorted(out.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        rows[d["repo"]] = {"admitted": d["verdicts"].get("admitted", 0),
                           "excluded": {**d["excluded"], **{k: v for k, v in d["verdicts"].items() if k != "admitted"}}}
    return rows


def repo_list(s: str) -> list[str]:
    """``--repos a, b,,a``: the names stripped, blanks and repeats dropped (``' b'`` names no mirror)."""
    return list(dict.fromkeys(x.strip() for x in s.split(",") if x.strip()))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=lambda s: Path(s).expanduser().resolve(), required=True)
    ap.add_argument("--packs", type=lambda s: Path(s).expanduser().resolve(), default=PACKS)
    ap.add_argument("--mirrors", type=lambda s: Path(s).expanduser().resolve(), default=Path.home() / "mirrors")
    ap.add_argument("--repos", type=repo_list, help="default: every repo with a repro pack")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--hours", type=float, default=6, help="timeout per repo and phase")
    ap.add_argument("--summary", action="store_true", help="print the per-repo summary of an earlier run")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    if not args.summary:
        repos = [_checked_repo(r) for r in (args.repos or [r for r, _ in repos_with_repro(args.packs).most_common()
                                                           if r and (args.mirrors / r).is_dir()])]
        with ThreadPoolExecutor(args.jobs) as pool:
            for res in pool.map(lambda r: _one_safely(r, args), repos):
                print(json.dumps(res), flush=True)
    print(json.dumps(summary(args.out), indent=1))


if __name__ == "__main__":
    main()
