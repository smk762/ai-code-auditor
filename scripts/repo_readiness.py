#!/usr/bin/env python3
"""Scan-readiness + README-drift audit per ecosystem repo, at the tip of origin/dev.

    python scripts/repo_readiness.py --snapshot-dir /tmp/snap            # deterministic checks only
    python scripts/repo_readiness.py --snapshot-dir /tmp/snap --llm      # + Sonnet README-vs-code review
    python scripts/repo_readiness.py --repos argus-cortex,argus-lens --llm

--repos is a comma list; each name is stripped. A requested name that is not an
enabled configured repo (typo, or disabled), or a list that names no repo, stops the
run with exit 1 before any snapshot or model call, so a typo never pays for a
partial audit that looks complete.

Never touches working trees: each repo is `git fetch`ed (remote refs only) and origin/<branch>
is exported with `git archive` into --snapshot-dir. Writes reports/repo_readiness/<run>/:
<repo>.json (all findings), issues/<repo>.md (draft issue body), summary.md.

Deterministic checks: README age vs code churn, docs present, opsec hits in published docs
(private/link-local IPs, home/server paths, emails), env vars / HTTP routes / CLI entry points
the code defines but no doc mentions, `__all__` and docstring coverage, oversize or vendored files
inside the scanned tree, agent/planning files at the root.
LLM check (default Sonnet 5.5, effort high, full source): README claims that are stale, wrong or
missing. --model / --effort swap the reviewer; add new models' prices to config/models.yaml.
The 2026-11-13 run over 22 repos cost $10.47 (~3M input tokens).
Spend is recorded on ledger lane "wiki" with note prefix "baseline:".

Draft issues for public repos list opsec hits by file:line and type only (the value would be
republished in a world-readable issue); private repos' drafts quote the value to make the fix easy.
"""
from __future__ import annotations

import argparse
import ast
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anthropic

from auditor import secret_screen
from auditor.config import load_ecosystem_config
from auditor.llm_client import anthropic_sdk_client, anthropic_stream, cut_short
from auditor.repo_resolver import resolve_repo_path
from auditor.repo_scanner import IGNORE_DIRS, SOURCE_EXTENSIONS
from auditor.safe_paths import extract_tar, tree_file
from auditor.textio import LENIENT_TEXT

ROOT = Path(__file__).resolve().parents[1]

LANE, NOTE = "wiki", "baseline: repo readiness audit"
MODEL, EFFORT = "claude-sonnet-5-5", "high"
MAX_FILE_CHARS = 200_000
SKIP_DIRS = {"vendor", "vendored", "third_party"}
DOC_NAMES = re.compile(r"^(README|CHANGELOG|CONTRIBUTING|DESIGN|spec)[^/]*\.md$|^docs/.+\.md$", re.I)
AGENT_FILES = {"CLAUDE.md", "AGENTS.md", "TODO.md", ".cursorrules"}

PRIVATE_IP = re.compile(r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01])|169\.254)\.\d{1,3}\.\d{1,3}\b")
HOME_PATH = re.compile(r"(?<![\w.])(?:/home/[\w.-]+|/Users/[\w.-]+|/root/|/srv/|/mnt/[\w.-]+)")
EMAIL = re.compile(r"\b[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")
EMAIL_OK = re.compile(r"@(?:example\.(?:com|org)|users\.noreply\.github\.com)$|^noreply@", re.I)
PY_ENV = re.compile(r"""os\.(?:getenv|environ\.get)\(\s*['"]([A-Z][A-Z0-9_]+)['"]|os\.environ\[\s*['"]([A-Z][A-Z0-9_]+)['"]\s*\]""")
JS_ENV = re.compile(r"process\.env\.([A-Z][A-Z0-9_]+)|process\.env\[\s*['\"]([A-Z][A-Z0-9_]+)['\"]\s*\]")
PY_ROUTE = re.compile(r"""@\w+\.(get|post|put|patch|delete|websocket|route)\(\s*['"]([^'"]+)['"]""")
STARLETTE_ROUTE = re.compile(r"""\b(?:Route|WebSocketRoute|Mount)\(\s*['"]([^'"]+)['"]""")
CLI_CMD = re.compile(r"""(?:add_parser|\.command)\(\s*(?:name\s*=\s*)?['"]([\w-]+)['"]""")

REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "readme_freshness": {"type": "integer"},
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["incorrect", "stale", "missing", "unclear"]},
                    "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                    "readme_says": {"type": "string"},
                    "code_shows": {"type": "string"},
                    "evidence": {"type": "string"},
                    "fix": {"type": "string"},
                },
                "required": ["kind", "severity", "readme_says", "code_shows", "evidence", "fix"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["readme_freshness", "summary", "findings"],
    "additionalProperties": False,
}

REVIEW_PROMPT = """You are reviewing whether a repository's README (and docs) still match its \
code at the tip of `dev`. The docs and the full source are below.

Report only concrete, checkable problems:
- incorrect: the docs state something the code contradicts (wrong flag, env var, default, route, \
command, function name, install step, version, behaviour).
- stale: the docs describe something that no longer exists or has been renamed.
- missing: an important user-facing capability, command, route, env var or config the code has \
and the docs never mention. Only things a user or integrator needs; not internals.
- unclear: the docs are ambiguous in a way that would lead a user to do the wrong thing.

For each: quote what the docs say (or "(not mentioned)"), state what the code shows, give \
evidence as path:Lx-Ly from the line-numbered source, and a one-line fix. Severity high = a user \
following the docs would fail or be misled; medium = notable gap; low = minor. Do not report \
style, tone, typos or formatting. Do not pad: if the docs are accurate, return few or no findings.
readme_freshness: 1 (badly out of date) to 5 (accurate and complete). summary: 2-3 sentences.

Deterministic pre-checks already found (you may confirm, refine or ignore them):
{prechecks}

{docs}

{source}"""


def sh(args: list[str], cwd: Path | None = None, check: bool = True, timeout: float = 120) -> str:
    r = subprocess.run(args, cwd=cwd, capture_output=True, timeout=timeout, **LENIENT_TEXT)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(args)}: {r.stderr.strip()[:300]}")
    return r.stdout.strip()


def snapshot(repo, dest: Path) -> dict:
    """fetch + export origin/<branch> without touching the working tree."""
    src = resolve_repo_path(repo)
    branch = repo.branch or "dev"
    sh(["git", "fetch", "--quiet", "--", "origin", branch], cwd=src)  # --: a branch is never read as an option
    ref = f"origin/{branch}"
    sha = sh(["git", "rev-parse", ref], cwd=src)
    out = dest / repo.name
    if out.exists():
        import shutil
        shutil.rmtree(out)
    out.mkdir(parents=True)
    # Export the resolved sha, not the ref: a fetch in between would move origin/<branch>.
    data = subprocess.run(
        ["git", "archive", "--format=tar", sha], cwd=src, capture_output=True, check=True, timeout=120
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        extract_tar(tf, out)
    return {"path": out, "sha": sha, "ref": ref, "git": src}


def git_info(snap: dict) -> dict:
    g, ref = snap["git"], snap["ref"]
    readme = next((p.name for p in sorted(snap["path"].glob("README*"))), None)
    info: dict[str, Any] = {"readme": readme}
    if not readme:
        return info
    last = sh(["git", "log", "-1", "--format=%H %cI", ref, "--", readme], cwd=g)
    if last:
        rsha, rdate = last.split()
        info["readme_last_commit"] = rsha[:10]
        info["readme_last_date"] = rdate[:10]
        info["days_since_readme"] = (datetime.now(timezone.utc) - datetime.fromisoformat(rdate)).days
        info["code_commits_since_readme"] = int(sh(
            ["git", "rev-list", "--count", f"{rsha}..{ref}", "--", ".", f":!{readme}", ":!docs", ":!*.md"],
            cwd=g) or 0)
    return info


def walk(root: Path) -> tuple[list[Path], list[Path], list[str]]:
    src, docs, oversize = [], [], []
    ignored = IGNORE_DIRS | SKIP_DIRS
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in ignored)
        for name in sorted(filenames):
            p = Path(dirpath) / name
            parts = p.relative_to(root).parts
            rel = p.relative_to(root).as_posix()
            # A link out of the tree must never be read into a report or prompt; a dangling one can't be read at all.
            if p.is_symlink() and tree_file(root, rel) is None:
                continue
            if DOC_NAMES.search(rel) and len(parts) <= 2:
                docs.append(p)
            if p.suffix in SOURCE_EXTENSIONS:
                size = p.stat().st_size
                if size > MAX_FILE_CHARS:
                    oversize.append(f"{rel} ({size // 1000} kB)")
                    continue
                src.append(p)
    return src, docs, oversize


def prechecks(root: Path) -> dict:
    src, docs, oversize = walk(root)
    doc_text = "\n".join(d.read_text(encoding="utf-8", errors="replace") for d in docs)
    out: dict[str, Any] = {
        "docs": [d.relative_to(root).as_posix() for d in docs],
        "oversize_in_tree": oversize,
        "agent_files": sorted(f for f in AGENT_FILES if (root / f).exists()),
        "source_files": len(src),
    }
    opsec = []
    for d in docs:
        for i, line in enumerate(d.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            rel = d.relative_to(root).as_posix()
            for rx, what in ((PRIVATE_IP, "private IP"), (HOME_PATH, "home/server path")):
                for m in rx.finditer(line):
                    opsec.append(f"{rel}:L{i} {what}: {m.group(0)}")
            for m in EMAIL.finditer(line):
                if not EMAIL_OK.search(m.group(0)):
                    opsec.append(f"{rel}:L{i} email: {m.group(0)}")
    out["opsec"] = opsec

    env, routes, cmds = {}, {}, {}
    py_files = mod_doc = 0
    pub_defs = pub_doc = 0
    init_all: dict[str, bool] = {}
    for f in src:
        text = f.read_text(encoding="utf-8", errors="replace")
        rel = f.relative_to(root).as_posix()
        is_test = bool(re.search(r"(^|/)(tests?|__tests__)/|(^|/)test_|_test\.|\.(test|spec)\.", rel))
        if is_test:
            continue
        for m in PY_ENV.finditer(text) if f.suffix == ".py" else JS_ENV.finditer(text):
            name = m.group(1) or m.group(2)
            env.setdefault(name, f"{rel}:L{text.count(chr(10), 0, m.start()) + 1}")
        if f.suffix == ".py":
            for m in PY_ROUTE.finditer(text):
                routes.setdefault(f"{m.group(1).upper()} {m.group(2)}", f"{rel}:L{text.count(chr(10), 0, m.start()) + 1}")
            for m in STARLETTE_ROUTE.finditer(text):
                routes.setdefault(m.group(1), f"{rel}:L{text.count(chr(10), 0, m.start()) + 1}")
            for m in CLI_CMD.finditer(text):
                cmds.setdefault(m.group(1), f"{rel}:L{text.count(chr(10), 0, m.start()) + 1}")
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError, RecursionError):  # 3.11 raises ValueError on NUL bytes
                continue
            py_files += 1
            mod_doc += bool(ast.get_docstring(tree))
            for n in tree.body:
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and not n.name.startswith("_"):
                    pub_defs += 1
                    pub_doc += bool(ast.get_docstring(n))
            if f.name == "__init__.py" and "/" in rel and rel.count("/") <= 2:
                # `__all__ = [...]`, `__all__: list[str] = [...]` and `__all__ += [...]` all define it.
                init_all[rel] = any(
                    isinstance(t, ast.Name) and t.id == "__all__"
                    for n in tree.body
                    for t in (
                        n.targets if isinstance(n, ast.Assign)
                        else [n.target] if isinstance(n, (ast.AnnAssign, ast.AugAssign))
                        else []
                    )
                )

    def undocumented(items: dict[str, str], key=lambda k: k) -> dict[str, str]:
        return {k: v for k, v in sorted(items.items()) if key(k) not in doc_text}

    out["env_vars"] = len(env)
    out["undocumented_env"] = undocumented(env)
    out["routes"] = len(routes)
    out["undocumented_routes"] = undocumented(routes, key=lambda k: k.split()[-1])
    pyproject = root / "pyproject.toml"
    scripts = {}
    if pyproject.exists():
        import tomllib
        try:
            scripts = tomllib.loads(pyproject.read_text()).get("project", {}).get("scripts", {}) or {}
        except tomllib.TOMLDecodeError:
            pass
    out["entry_points"] = sorted(scripts)
    out["undocumented_entry_points"] = [s for s in sorted(scripts) if s not in doc_text]
    out["cli_subcommands"] = len(cmds)
    out["undocumented_subcommands"] = undocumented(cmds, key=lambda k: f" {k}")
    out["python_files"] = py_files
    out["module_docstring_pct"] = round(100 * mod_doc / py_files) if py_files else None
    out["public_def_docstring_pct"] = round(100 * pub_doc / pub_defs) if pub_defs else None
    out["package_init_without_all"] = sorted(k for k, v in init_all.items() if not v)
    return out


def numbered(text: str) -> str:
    # newlines only, as an editor counts: splitlines() also breaks at a form feed and other separators
    lines = text.removesuffix("\n").split("\n") if text else []
    return "\n".join(f"{i:>5}| {line}" for i, line in enumerate(lines, 1))


def llm_review(cl: Any, root: Path, pre: dict) -> dict:
    src, docs, _ = walk(root)
    docs_txt = "\n".join(f"===== DOC {d.relative_to(root).as_posix()} =====\n{numbered(d.read_text(encoding='utf-8', errors='replace'))}"
                         for d in docs) or "(no README or docs)"
    src_txt = "\n".join(f"===== {f.relative_to(root).as_posix()} =====\n{numbered(f.read_text(encoding='utf-8', errors='replace'))}"
                        for f in src)
    pre_txt = json.dumps({k: pre[k] for k in ("undocumented_env", "undocumented_routes",
                                             "undocumented_entry_points", "undocumented_subcommands")}, indent=1)
    t0 = time.time()
    try:
        msg, usd = anthropic_stream(
            LANE, MODEL, note=NOTE, client=cl, max_tokens=32000,
            output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": REVIEW_SCHEMA}},
            # every source and doc file of the repo: committed credentials replaced (auditor/secret_screen.py)
            messages=secret_screen.screen_request(
                [{"role": "user", "content": REVIEW_PROMPT.format(prechecks=pre_txt, docs=docs_txt, source=src_txt)}],
                where=f"readiness {root.name}"),
        )
    except anthropic.APIError as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    text = "".join(b.text for b in msg.content if b.type == "text")
    try:
        review = json.loads(text)
    except json.JSONDecodeError:
        return {"error": "truncated" if cut_short(msg.stop_reason) else "parse", "cost": usd}
    return {**review, "cost": usd, "input_tokens": msg.usage.input_tokens, "latency_s": round(time.time() - t0, 1)}


_OPSEC_HIT = re.compile(r"^(?P<where>\S+:L\d+ [^:]+): (?P<value>.*)$", re.S)


def _opsec_item(hit: str, public: bool) -> str:
    """An opsec hit for the issue body: on a public repo, file:line and type only, never the value."""
    if not public:
        return hit
    m = _OPSEC_HIT.match(hit)
    return m.group("where") if m else "(location withheld)"


def review_findings(rev: dict | None) -> list[dict]:
    """The review's findings that can be rendered: a list of dicts, whatever shape the model returned."""
    found = rev.get("findings") if rev else None
    return [f for f in found if isinstance(f, dict)] if isinstance(found, list) else []


def issue_body(name: str, snap_sha: str, gi: dict, pre: dict, rev: dict | None, public: bool) -> str:
    from auditor import github_schema

    intro = [
        f"Audited at `dev` @ `{snap_sha[:10]}` by ai-code-auditor's scan-readiness check "
        f"(smk762/ai-code-auditor#8). The suite DeepWiki"
        + (" and the docs imported into the demo UIs (smk762/argus-studio#169) read" if public else " reads")
        + " this repo's README, docs and code, so drift here shows up there.",
    ]
    if gi.get("readme"):
        intro.append(f"README last changed {gi.get('readme_last_date', '?')} (`{gi.get('readme_last_commit', '?')}`); "
                     f"{gi.get('code_commits_since_readme', '?')} code commits on `dev` since.")
    else:
        intro.append("**No README.**")
    if rev and "findings" in rev:
        intro.append(f"README accuracy: {rev.get('readme_freshness', '?')}/5. {rev.get('summary', '')}")

    extra: list[tuple[str, str]] = []
    if findings := review_findings(rev):
        order = {"high": 0, "medium": 1, "low": 2}
        lines = [
            f"- [ ] **{f.get('severity', '?')} · {f.get('kind', '?')}**: {f.get('fix', '?')}  \n"
            f"  Docs: {f.get('readme_says', '?')}  \n  Code: {f.get('code_shows', '?')} "
            f"(`{f.get('evidence', '?')}`)"
            for f in sorted(findings, key=lambda f: order.get(str(f.get("severity", "")).lower(), 3))
        ]
        extra.append(("README / docs vs code", "\n".join(lines)))
    if pre["opsec"]:
        opsec_lines = [
            f"- [ ] `{_opsec_item(x, public)}` → replace with a placeholder (`<GPU_HOST>`, `<LAN_HOST>`, `<AGENT_HOST>`)"
            for x in pre["opsec"]
        ]
        extra.append(("Opsec (published docs must pass, see argus-studio#169 Approach 6)", "\n".join(opsec_lines)))
    undoc = [("env vars", pre["undocumented_env"]), ("HTTP routes", pre["undocumented_routes"]),
             ("CLI subcommands", pre["undocumented_subcommands"])]
    if any(v for _, v in undoc) or pre["undocumented_entry_points"]:
        undoc_lines = ["Document the user-facing ones; internal ones can stay undocumented (tick them off).", ""]
        for label, items in undoc:
            if items:
                undoc_lines.append(f"- {label}: " + ", ".join(f"`{k}` ({v})" for k, v in list(items.items())[:25])
                                   + (f" … and {len(items) - 25} more" if len(items) > 25 else ""))
        if pre["undocumented_entry_points"]:
            undoc_lines.append("- console scripts: " + ", ".join(f"`{s}`" for s in pre["undocumented_entry_points"]))
        extra.append(("Defined in code, not mentioned in any doc", "\n".join(undoc_lines)))
    struct = []
    if pre["package_init_without_all"]:
        struct.append("Add `__all__` to " + ", ".join(f"`{p}`" for p in pre["package_init_without_all"])
                      + " so the public API is explicit (the wiki reads it to say what is re-exported).")
    if pre["module_docstring_pct"] is not None and pre["module_docstring_pct"] < 60:
        struct.append(f"Module docstrings: {pre['module_docstring_pct']}% of Python files. A one-line purpose "
                      "per module makes the per-file notes much more accurate.")
    if pre["oversize_in_tree"]:
        struct.append("Move vendored/generated files out of the source tree (into `vendor/`) or exclude them: "
                      + ", ".join(f"`{x}`" for x in pre["oversize_in_tree"]))
    if not pre["docs"] or pre["docs"] == [gi.get("readme")]:
        struct.append("Consider a `docs/` folder for reference material (CLI, config, API) so the README "
                      "stays an overview; #169 imports an explicit allowlist of README sections + `docs/*.md`.")
    if struct:
        extra.append(("Make it easier to scan", "\n".join(f"- [ ] {s}" for s in struct)))
    return github_schema.render_issue_body(
        github_schema.IssueDocument(
            problem="\n\n".join(intro),
            type="enhancement",
            areas=("packs",),
            status="open",
            linked=(f"repo:{name}",),
            extra_sections=tuple(extra),
            footer=(
                "Agent/planning files (`CLAUDE.md`, `AGENTS.md`, `TODO.md`) are never published or used as wiki "
                "input; nothing to do for them."
            ),
        )
    )


def _new_run_dir(base: Path) -> Path:
    """A fresh run directory (with its issues/ subdir) under *base*. Two runs started in the same
    second get distinct directories (a -2, -3 … suffix) rather than crashing or sharing one."""
    base.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    n = 1
    while True:
        run = base / (stamp if n == 1 else f"{stamp}-{n}")
        try:
            run.mkdir()
        except FileExistsError:
            n += 1
            continue
        (run / "issues").mkdir()
        return run


def _select_repos(spec: str, configured) -> tuple[list, list[tuple[str, str]]]:
    """Enabled repos named by ``--repos``, and requested names that matched none.

    ``all`` (after strip) is every enabled repo. A comma list is stripped, so
    ``"a, b"`` is ``a`` and ``b`` rather than ``" b"``, which matches nothing and
    used to be dropped. A typo or a disabled repo is ``(name, "unknown"|"disabled")``;
    a list naming nothing at all is ``("", "empty")``. main() refuses either before any work.
    """
    enabled = [r for r in configured if r.enabled]
    if spec.strip() == "all":
        return enabled, []
    wanted = list(dict.fromkeys(part.strip() for part in spec.split(",") if part.strip()))
    if not wanted:
        return [], [("", "empty")]
    by_name = {r.name: r for r in configured}
    enabled_names = {r.name for r in enabled}
    repos = [r for r in enabled if r.name in set(wanted)]
    missing: list[tuple[str, str]] = []
    for name in wanted:
        if name in enabled_names:
            continue
        repo = by_name.get(name)
        why = "disabled" if repo is not None and not repo.enabled else "unknown"
        missing.append((name, why))
    return repos, missing


def _load_visibility(path: Path) -> dict[str, str]:
    """The ``--visibility`` JSON, checked before any repo is audited.

    A file that parses to a list or a string (a mistaken export) used to reach
    ``vis.get(name)`` for every repo: each one became an ERROR row, none was audited, and
    nothing named the file as the cause. A value other than ``PUBLIC`` or ``PRIVATE``
    reads as "not PUBLIC", so a typo silently made a repo private. Both are refused here,
    before any snapshot or paid call, with the file named.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:  # the read: missing file, or bytes that aren't UTF-8
        raise ValueError(f"{path}: {type(exc).__name__}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object of repo name -> PUBLIC|PRIVATE, "
                         f"got {type(data).__name__}")
    bad_type = sorted(k for k, v in data.items() if not isinstance(v, str))
    if bad_type:
        raise ValueError(f"{path}: value for {', '.join(bad_type)} is not a string (want PUBLIC|PRIVATE)")
    bad_val = sorted(k for k, v in data.items() if v not in ("PUBLIC", "PRIVATE"))
    if bad_val:
        detail = ", ".join(f"{k}={data[k]!r}" for k in bad_val)
        raise ValueError(f"{path}: invalid visibility for {detail} (want PUBLIC|PRIVATE)")
    return data


def main() -> int:
    global MODEL, EFFORT
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repos", default="all")
    ap.add_argument("--snapshot-dir", required=True)
    ap.add_argument("--llm", action="store_true")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--effort", default=EFFORT)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--visibility", help="JSON file {repo: PUBLIC|PRIVATE}")
    args = ap.parse_args()
    MODEL, EFFORT = args.model, args.effort

    repos, missing = _select_repos(args.repos, load_ecosystem_config().repos)
    if missing:  # before any snapshot or paid call: a rerun with the right name would pay for the rest again
        for name, why in missing:
            label = {"disabled": "disabled", "empty": "--repos names no repo"}.get(why, "not a configured repo")
            print(f"  ! {name}: {label}" if name else f"  ! {label}", file=sys.stderr, flush=True)
        print("  nothing audited: fix --repos and rerun", file=sys.stderr, flush=True)
        return 1
    try:
        vis = _load_visibility(Path(args.visibility)) if args.visibility else {}
    except ValueError as exc:
        print(f"  ! --visibility: {exc}", file=sys.stderr, flush=True)
        print("  nothing audited: fix --visibility and rerun", file=sys.stderr, flush=True)
        return 1
    run = _new_run_dir(ROOT / "reports" / "repo_readiness")
    snapdir = Path(args.snapshot_dir)
    cl = anthropic_sdk_client(max_retries=4) if args.llm else None

    def work(repo):
        snap = snapshot(repo, snapdir)
        gi = git_info(snap)
        pre = prechecks(snap["path"])
        rev = llm_review(cl, snap["path"], pre) if (cl and pre["source_files"]) else None
        return repo.name, snap["sha"], gi, pre, rev

    rows = []
    failed: dict[str, str] = {}
    failed_cost = 0.0  # paid reviews whose formatting failed still count toward the run's cost
    with ThreadPoolExecutor(args.concurrency) as pool:
        futures = {pool.submit(work, r): r.name for r in repos}
        for fut in as_completed(futures):
            try:
                name, sha, gi, pre, rev = fut.result()
            except Exception as exc:  # noqa: BLE001 — recorded as an ERROR row and a non-zero exit
                failed[futures[fut]] = f"{type(exc).__name__}: {exc}"
                print(f"  ! {futures[fut]}: {failed[futures[fut]]}", flush=True)
                continue
            try:
                # The raw (paid) result goes to disk first, so a formatting failure below can't lose it.
                (run / f"{name}.json").write_text(
                    json.dumps({"sha": sha, "git": gi, "prechecks": pre, "review": rev}, indent=1, default=str))
                public = vis.get(name) == "PUBLIC" and name.startswith("argus-")
                (run / "issues" / f"{name}.md").write_text(issue_body(name, sha, gi, pre, rev, public))
                findings = review_findings(rev)
                nf = len(findings)
                hi = sum(str(f.get("severity", "")).lower() == "high" for f in findings)
                line = (f"  {name:20} files={pre['source_files']:4} opsec={len(pre['opsec'])} "
                        f"readme={gi.get('readme') or '-'} findings={nf} (high {hi}) "
                        f"{('$%.2f' % rev.get('cost', 0)) if rev else ''} {rev.get('error', '') if rev else ''}")
            except Exception as exc:  # noqa: BLE001 — one repo's bad result is its ERROR row, not the run's end
                failed[name] = f"{type(exc).__name__}: {exc}"
                print(f"  ! {name}: {failed[name]}", flush=True)
                cost = rev.get("cost", 0) if isinstance(rev, dict) else 0
                failed_cost += cost if isinstance(cost, (int, float)) else 0
                continue
            rows.append((name, sha, gi, pre, rev, nf, hi))
            print(line, flush=True)

    rows.sort()
    L = ["# Repo scan-readiness audit\n",
         "| Repo | dev sha | README age | Code commits since | Accuracy | Findings (high) | Opsec | "
         "Undoc env | Undoc routes | Mod docstrings | Oversize |",
         "|---|---|---|---|---|---|---|---|---|---|---|"]
    total = failed_cost
    for name, sha, gi, pre, rev, nf, hi in rows:
        total += rev.get("cost", 0) if rev else 0
        L.append(f"| {name} | `{sha[:8]}` | {gi.get('days_since_readme', '–')}d | {gi.get('code_commits_since_readme', '–')} | "
                 f"{rev.get('readme_freshness', '–') if rev else '–'} | {nf} ({hi}) | {len(pre['opsec'])} | "
                 f"{len(pre['undocumented_env'])}/{pre['env_vars']} | {len(pre['undocumented_routes'])}/{pre['routes']} | "
                 f"{pre['module_docstring_pct'] if pre['module_docstring_pct'] is not None else '–'}% | {len(pre['oversize_in_tree'])} |")
    for name in sorted(failed):
        err = " ".join(failed[name].split()).replace("|", "\\|")
        L.append(f"| {name} | ERROR: {err} |" + " |" * 9)
    L.append(f"\nLLM review: {MODEL} @ {EFFORT}, full source at origin/dev. Cost ${total:.2f}.")
    if failed:
        L.append(f"\n**{len(failed)} repo(s) failed and were not audited:** {', '.join(sorted(failed))}.")
    (run / "summary.md").write_text("\n".join(L) + "\n")
    print("\n".join(L))
    print(f"\nrun dir: {run}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
