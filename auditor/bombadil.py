"""Nightly Bombadil violations as findings and agent packs (#50).

A repo whose mirror has a *scheduled* workflow that runs Bombadil is ingested from GitHub: the latest
completed run of that workflow. The workflow runs it through argus-ci's ``bombadil.yml``, the action, a
command, or a shell script of the repo's own (``./run.sh``), which is read from the mirror as text and
never run. A failure's ``bombadil-output`` artifact is downloaded and
``trace.jsonl`` parsed into one finding per violated property (``source: bombadil``,
``type: ui_property``). The title is the property name. Uncaught exceptions and HTTP 5xx are HIGH;
other properties, and the leak-check job, are MEDIUM. The file is the spec, or the route when the
workflow names no spec.

Bombadil 0.8 writes a binary trace, so such a run's artifact needs ``bombadil trace --json``'s output beside
it as ``trace.jsonl``. A repo that also fails a walk for not reaching the states its properties are about
writes what that check printed to ``reach.txt``, beside ``trace.jsonl``, only when the check is what failed.
With no violation in the trace that is one MEDIUM finding, ``reachCheck``, which says no property failed.

Each finding is an open pack. The id changes with the GitHub run, so a property that fails again on
a later night is the same pack through ``finding_match`` (same repo, same file, same title) rather
than a second one. The brief carries the replay command (``bombadil browser test --reproduce …``
with the run's options), the artifact URL, and how to build and serve the static export.

Findings are stored on the newest finished repo-audit run, which is what ``/ui/findings`` shows, and
replaced per workflow the next time that workflow is ingested. A green night drops that workflow's
findings without touching sibling workflows in the same repo. Packs are left open: a later green run
does not prove a property-test failure is gone. A property whose pack resolved in the last
``RESOLVED_HOLD_DAYS`` before the failing run keeps its finding and gets no new pack: its fix may still wait to be
merged. The run's date counts, not the ingest's: a run from before the merge says nothing about the fix.

The nightly repo audit runs this for every repo (``auditor/bombadil_nightly.py``).

Replaying a trace to decide ``validate_patch`` is a separate, opt-in check. It is not part of this
ingest and not part of the default validation path: a replay takes minutes, needs Chromium, and a
divergence is inconclusive.
"""
from __future__ import annotations

import http.client
import io
import json
import logging
import os
import posixpath
import re
import shlex
import stat
import tempfile
import urllib.error
import urllib.request
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote, urlsplit

from argus_cortex.fs import PathRefused, safe_join

from auditor import http_credential, http_open, yamlio
from auditor.contracts import Finding
from auditor.github_auth import github_token
from auditor.merge_poll import parse_github_slug

logger = logging.getLogger(__name__)

SOURCE = "bombadil"
TYPE = "ui_property"
KIND = "bombadil"
API = "https://api.github.com"
DEFAULT_ORIGIN = "http://127.0.0.1:4173/"
DEFAULT_ARTIFACT = "bombadil-output"
# A 45-minute run's screenshots ride in the same zip. Past this it is refused rather than read whole.
MAX_ZIP_BYTES = 512 * 1024 * 1024
MAX_TRACE_BYTES = 32 * 1024 * 1024
MAX_REACH_BYTES = 4 * 1024
# A repo's own script or spec, read to recognise the workflow. A longer one is not read.
MAX_SCRIPT_BYTES = 64 * 1024
# Script calls looked at in one workflow.
MAX_SCRIPTS = 50
# The first bytes of a Bombadil 0.8 trace.
_BINARY_TRACE = b"BMBDTRC"
# Script and artifact paths go into the brief's commands. No shell metacharacters.
_PLAIN_PATH = re.compile(r"^[A-Za-z0-9_.][A-Za-z0-9_./-]*\Z")
_BROWSER_TEST = re.compile(r"""\bbombadil["']?\s+browser\s+test\b""")
# Property names reach a shell in the workflow that opens the issue. Same filter here.
_PROPERTY_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# An npm script name a build step may run: `build:static`, `export-site`. No shell metacharacters.
_NPM_SCRIPT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:-]*$")
_EXPR_DEFAULT = re.compile(r"\|\|\s*'([^']+)'")
_STATUS_5XX = re.compile(r"\b5\d\d\b")
_EXCEPTION_NAMES = frozenset({
    "nouncaughtexceptions", "nouncaughtexception", "nounhandledpromiserejections",
    "nounhandledrejection",
})


class BombadilError(RuntimeError):
    """GitHub or the artifact could not be read. One repo's error does not drop the others."""


@dataclass
class Workflow:
    """A scheduled Bombadil workflow, as its file describes the run."""

    filename: str
    origin: str = DEFAULT_ORIGIN
    spec: str = ""  # repo-relative; empty when the file doesn't name one
    workdir: str = ""
    time_limit: str = ""
    artifact_name: str = DEFAULT_ARTIFACT
    build_steps: list[str] = field(default_factory=list)
    serve: str = ""
    leak_command: str = ""
    leak_script: str = ""
    # The leak check step as the jobs API names it: its ``name``, else GitHub's "Run <first line>".
    leak_step: str = ""
    # The repo's own script that runs Bombadil, from ``workdir``; empty for the action or a direct command.
    script: str = ""
    # ``--instrument-javascript``, when that script sets it: the replay needs the same one.
    instrument: str = ""

    @property
    def spec_for_replay(self) -> str:
        """The spec path the replay is run with, from the workflow's working directory.

        ``spec`` is repo-relative, so one outside ``workdir`` gets its ``..`` segments. The default is Bombadil's
        own, which is already relative to the working directory.
        """
        if not self.spec:
            return "bombadil/spec.ts"
        return posixpath.relpath(self.spec, self.workdir or ".")


@dataclass
class PropertyHit:
    name: str
    detail: str = ""
    routes: list[str] = field(default_factory=list)


@dataclass
class RunOutcome:
    """What the latest completed nightly run did. ``trace`` is empty when there is no artifact."""

    run_id: int
    conclusion: str
    created_at: str = ""  # when the schedule fired: no code merged later is in it, also when it is re-run
    artifact_url: str = ""
    trace: str = ""
    leak_failed: bool = False
    # The artifact holds a trace.jsonl. ``trace`` is empty when no state in it has a violation.
    has_trace: bool = False
    # The artifact's member that is Bombadil 0.8's binary trace, which --reproduce takes.
    binary_trace: str = ""
    # What the failed reach check printed (``reach.txt``).
    reach: str = ""


Opener = Callable[[str], bytes]


def _fold(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def severity_for(name: str, detail: str = "") -> str:
    """HIGH for an uncaught exception or a 5xx response; MEDIUM for every other property and for leaks."""
    folded = _fold(name)
    if folded in _EXCEPTION_NAMES or "uncaughtexception" in folded or "unhandledrejection" in folded:
        return "HIGH"
    if _STATUS_5XX.search(name):
        return "HIGH"
    # A 5xx in the detail counts only for an HTTP-status property: other details carry times and sizes.
    if any(word in folded for word in ("http", "status", "response")) and _STATUS_5XX.search(detail or ""):
        return "HIGH"
    if "leak" in folded:
        return "MEDIUM"
    return "MEDIUM"


def replay_command(wf: Workflow, trace: str = DEFAULT_ARTIFACT) -> str:
    """``bombadil browser test --reproduce <trace> <origin> <spec>``, plus the options the run used.

    ``--headless --no-sandbox`` are how the action drives Chromium in CI. The run's ``--time-limit`` is
    left out: Bombadil refuses it with ``--reproduce``. A script whose spec isn't known is run again instead.
    """
    if wf.script and not wf.spec:
        return f"./{wf.script}"
    options = ["--headless", "--no-sandbox"]
    if wf.instrument:
        options += ["--instrument-javascript", wf.instrument]
    return shlex.join([
        "bombadil", "browser", "test", *options, "--reproduce", trace or DEFAULT_ARTIFACT,
        wf.origin or DEFAULT_ORIGIN, wf.spec_for_replay,
    ])


def _from_workdir(wf: Workflow) -> str:
    return f"from `{wf.workdir}`" if wf.workdir and wf.workdir != "." else ""


def _brief(wf: Workflow, *, artifact_url: str, replay: str) -> str:
    """The three things the pack brief has to carry: replay, artifact, build and serve."""
    where = f" {_from_workdir(wf)}" if _from_workdir(wf) else ""
    steps = [*wf.build_steps, *([wf.serve] if wf.serve else [])]
    lines = [f"Replay: {replay}", ""]
    if artifact_url:
        lines += [f"Artifact: {artifact_url}", ""]
    lines.append(f"Build and serve the static export{where}:")
    lines += [*(steps or ["(the workflow does not name a build command)"])]
    return "\n".join(lines)


def _literal(value: Any) -> str:
    """A workflow scalar, or the default inside ``${{ … || '45m' }}``. An unresolved expression is empty.

    ``None`` is empty. ``0`` and ``False`` keep their text.
    """
    text = "" if value is None else str(value).strip()
    if not text.startswith("${{"):
        return text
    found = _EXPR_DEFAULT.search(text)
    return found.group(1) if found else ""


def _safe_rel(path: str) -> str:
    """A repo-relative path with no ``..`` and no absolute root. Empty when it isn't one."""
    text = path.strip().removeprefix("./")
    if not text or text.startswith(("/", "$")) or ".." in Path(text).parts:
        return ""
    return text


def _join_workdir(workdir: str, rel: str, *, relative: bool = False) -> str:
    """*rel* as a repo-rooted path.

    An action's input (the specification) is written either way in real workflows, from the repo root or from the
    working directory, so one that already starts with the working directory is taken as rooted. A path from a
    ``run`` step's command is always *relative* to the step's working directory: it is joined whatever it starts
    with (``app/check.mjs`` under ``app`` is ``app/app/check.mjs``). ``..`` is resolved, and a path that leaves the
    repo is empty.
    """
    rel = rel.strip().removeprefix("./")
    if not rel or rel.startswith(("/", "$")):
        return ""
    wd = _safe_rel(workdir) if workdir and workdir != "." else ""
    rooted = not wd or (not relative and (rel == wd or rel.startswith(wd + "/")))
    joined = rel if rooted else f"{wd}/{rel}"
    return _safe_rel(posixpath.normpath(joined)) if ".." in Path(rel).parts else joined


def _as_dict(value: Any) -> dict[Any, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _trigger(data: dict[Any, Any]) -> Any:
    # YAML 1.1 reads an unquoted `on:` as boolean true, so the key is True, not "on".
    if True in data:
        return data[True]
    return data.get("on")


def _scheduled(trigger: Any) -> bool:
    if trigger is True or trigger == "schedule":
        return True
    if isinstance(trigger, list):
        return any(item == "schedule" or (isinstance(item, dict) and "schedule" in item) for item in trigger)
    return isinstance(trigger, dict) and "schedule" in trigger


def _is_bombadil_job(job: dict[str, Any]) -> bool:
    uses = str(job.get("uses") or "")
    if "bombadil.yml" in uses or "bombadil-action" in uses:
        return True
    for step in job.get("steps") or []:
        if not isinstance(step, dict):
            continue
        step_uses = str(step.get("uses") or "")
        run = str(step.get("run") or "")
        if "bombadil-action" in step_uses or "bombadil browser" in run or "npx bombadil" in run:
            return True
    return False


# Cut at a shell operator. A bare split on '>' turns `2>&1` into a stray `2` argument,
# because the '&' is already past the cut and never gets a chance to act.
_SHELL_CUT = re.compile(r"\s*(\d*>>?&?\d*|\||&&?|;)")


def _command(script: str, marker: str) -> str:
    for line in script.splitlines():
        stripped = line.strip()
        if marker in stripped and stripped.startswith(("node ", "npm ")):
            return _SHELL_CUT.split(stripped, maxsplit=1)[0].strip()
    return ""


def _npm_step(run: str) -> str:
    """*run* when it is exactly ``npm ci`` or ``npm run <script>``, else empty.

    Build steps reach an agent's shell through the brief, so the check is on the argv, not a prefix:
    ``npm run build; curl … | sh`` is refused, not passed through.
    """
    if "\n" in run or "\r" in run:
        return ""
    try:
        argv = shlex.split(run)
    except ValueError:
        return ""
    if argv == ["npm", "ci"]:
        return "npm ci"
    if len(argv) == 3 and argv[:2] == ["npm", "run"] and _NPM_SCRIPT.match(argv[2]):
        return shlex.join(argv)
    return ""


def _build_steps(steps: list[Any]) -> list[str]:
    out: list[str] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        run = _npm_step(str(step.get("run") or "").strip())
        if run:
            out.append(run)
    return out


def _mirror_text(mirror: Path, rel: str) -> str:
    """The text of *rel* under *mirror*. Empty for a path that leaves it, a link anywhere on the path, anything but
    a regular file, or one over ``MAX_SCRIPT_BYTES``."""
    rel = _safe_rel(rel)
    if not rel:
        return ""
    try:
        root = mirror.resolve()
        path = safe_join(root, rel, label="script")
        # safe_join follows a link inside the mirror; a path that moved went through one.
        if path.relative_to(root) != Path(rel):
            return ""
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return ""
            raw = fh.read(MAX_SCRIPT_BYTES + 1)
    except (PathRefused, OSError, RuntimeError, ValueError):
        return ""
    return "" if len(raw) > MAX_SCRIPT_BYTES else raw.decode("utf-8", errors="replace")


# One redirection operator with the file descriptor written against it, if any (``2>``, ``&>>``, ``>|``, ``<<<``).
_SHELL_REDIR = re.compile(r"&>>?|\d*(?:<<<|<<-?|<>|<&|>&|>>|>\||[<>])")
# One word: escapes, quoted parts and plain characters, up to a blank or an unquoted operator.
_SHELL_WORD = re.compile(r"""(?:\\.|'[^']*'|"(?:\\.|[^"\\])*"|[^\s\\'";&|<>()])+""", re.S)


def _split_shell_commands(line: str) -> Iterator[tuple[str, list[str]]]:
    """Tokenised commands and subshell markers (``"("``, ``")"``) in one logical shell line, without redirections.

    Operators are read one at a time, as the shell does: ``shlex`` joins neighbours into one token (``)>``, ``;>``) and
    splits a file descriptor from its operator (``2``, ``>``). A quote that isn't closed raises ValueError."""
    cur: list[str] = []
    skip_redir_target = False
    pos = 0
    while pos < len(line):
        ch = line[pos]
        if ch.isspace():
            pos += 1
            continue
        if ch == "#":  # only at the start of a word is it a comment
            break
        subshell = line.startswith(("<(", ">("), pos)
        if not subshell and (redir := _SHELL_REDIR.match(line, pos)):
            skip_redir_target = True
            pos = redir.end()
            continue
        if subshell or ch in ";&|()":
            if cur:
                yield "cmd", cur
                cur = []
            skip_redir_target = False
            if subshell or ch in "()":
                yield "(" if subshell else ch, []
            pos += 2 if subshell else 1
            continue
        word = _SHELL_WORD.match(line, pos)
        if word is None:
            raise ValueError("no closing quotation or escaped character")
        pos = word.end()
        if skip_redir_target:
            skip_redir_target = False
            continue
        cur += shlex.split(word.group())
    if cur:
        yield "cmd", cur


def _shell_target(argv: list[str]) -> tuple[str, str]:
    """``("cmd", command_string)`` for ``bash -c ...``, ``("file", script)`` for ``bash path.sh``, else ``("", "")``."""
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            return ("file", argv[i + 1]) if i + 1 < len(argv) else ("", "")
        if not arg.startswith("-") or arg == "-":
            return ("file", arg) if arg != "-" else ("", "")
        if arg in ("-o", "+o", "--rcfile", "--init-file"):
            i += 2
            continue
        if not arg.startswith("--"):
            flags = arg[1:]
            if "c" in flags:
                offset = 2 if "o" in flags and flags.index("o") < flags.index("c") else 1
                return ("cmd", argv[i + offset]) if i + offset < len(argv) else ("", "")
            if "o" in flags:
                i += 2
                continue
        i += 1
    return "", ""


def _called_scripts(run: str, *, _cwd: str | None = "", _depth: int = 0) -> Iterator[str]:
    """Every repo script a ``run`` step executes, across ``&&``, ``||``, ``;``, ``|``, ``cd`` and ``bash -c``."""
    if _depth > 4:
        return
    cwd = _cwd
    cwd_stack: list[str | None] = []
    raw_lines = [ln for ln in run.splitlines() if not ln.lstrip().startswith("#")]
    folded = re.sub(r"\\\r?\n", " ", "\n".join(raw_lines))
    for line in folded.splitlines():
        try:
            items = list(_split_shell_commands(line))
        except ValueError:
            continue
        for kind, raw_argv in items:
            if kind == "(":
                cwd_stack.append(cwd)
                continue
            if kind == ")":
                if cwd_stack:
                    cwd = cwd_stack.pop()
                continue
            argv = list(raw_argv)
            while argv and re.match(r"[A-Za-z_]\w*=", argv[0]):
                argv.pop(0)
            if not argv:
                continue
            if argv[0] == "cd":
                target = argv[1].strip() if len(argv) > 1 else ""
                if (cwd is None or not target or target.startswith(("/", "~")) or "$" in target):
                    cwd = None
                else:
                    norm = posixpath.normpath(f"{cwd}/{target}" if cwd else target)
                    cwd = None if (norm == ".." or norm.startswith("../")) else ("" if norm == "." else norm)
                continue
            if argv[0] in {"bash", "sh"}:
                mode, target = _shell_target(argv)
                if mode == "cmd" and target:
                    yield from _called_scripts(target, _cwd=cwd, _depth=_depth + 1)
                    continue
                if mode != "file":
                    continue
                cand = target
                shell = True
            else:
                cand = argv[0]
                shell = False
            # Without a slash the shell looks a command up on PATH, not in the working directory.
            if cwd is not None and (shell or "/" in cand) and _PLAIN_PATH.match(cand):
                rel = cand.removeprefix("./")
                joined = posixpath.normpath(f"{cwd}/{rel}" if cwd else rel)
                if joined != "." and not joined.startswith("../") and joined != ".." and _PLAIN_PATH.match(joined):
                    yield joined


def _bombadil_args(script: str) -> list[str] | None:
    """The arguments of *script*'s first ``bombadil browser test``, or None when it has none. Comments don't count."""
    lines = [ln for ln in script.splitlines() if not ln.lstrip().startswith("#")]
    for line in "\n".join(lines).replace("\\\n", " ").splitlines():
        found = _BROWSER_TEST.search(line)
        if found is None:
            continue
        try:
            return shlex.split(_SHELL_CUT.split(line[found.end():], maxsplit=1)[0])
        except ValueError:
            return []
    return None


def _script_calls(data: dict[Any, Any], jobs: dict[Any, Any]) -> Iterator[tuple[dict[str, Any], str, str]]:
    """``(job, working directory, script)`` for each script a step starts. The step's directory wins, then the
    job's, then the workflow's; one that can't be read as a path in the repo is skipped."""
    def own(node: dict[Any, Any]) -> Any:
        return _as_dict(_as_dict(node.get("defaults")).get("run")).get("working-directory")

    for job in jobs.values():
        if not isinstance(job, dict):
            continue
        for step in _as_list(job.get("steps")):
            if not isinstance(step, dict) or not isinstance(step.get("run"), str):
                continue
            raw = step.get("working-directory") or own(job) or own(data) or "."
            workdir = _safe_rel(_literal(raw)).rstrip("/")
            if not workdir and str(raw).strip() != "./":
                continue
            for script in _called_scripts(step["run"]):
                yield job, "" if workdir == "." else workdir, script


def _script_workflow(data: dict[Any, Any], jobs: dict[Any, Any], filename: str,
                     mirror: Path) -> tuple[dict[str, Any], Workflow] | None:
    """The job that runs Bombadil through a script of the repo's own, and what the script says of the run."""
    for job, workdir, script in islice(_script_calls(data, jobs), MAX_SCRIPTS):
        path = _join_workdir(workdir, script, relative=True)
        args = _bombadil_args(_mirror_text(mirror, path)) if path else None
        if args is None:
            continue
        wf = Workflow(filename=filename, workdir=workdir, script=script)
        script_dir = path.rpartition("/")[0]
        for i, arg in enumerate(args):
            if arg == "--instrument-javascript" and re.fullmatch(r"[a-z,]+", "".join(args[i + 1:i + 2])):
                wf.instrument = args[i + 1]
            elif arg.startswith(("http://", "https://")) and "$" not in arg:
                wf.origin = arg
            elif arg.endswith((".ts", ".js", ".mjs")) and _PLAIN_PATH.match(arg):
                # A script usually changes to its own directory first; if not, it is in the step's.
                for base in (script_dir, workdir):
                    spec = _join_workdir(base, arg, relative=True)
                    if not wf.spec and "@antithesishq/bombadil" in _mirror_text(mirror, spec):
                        wf.spec = spec
        return job, wf
    return None


def parse_workflow(text: str, filename: str, mirror: Path | None = None) -> Workflow | None:
    """The scheduled Bombadil workflow in *text*, or None when this file isn't one.

    A pull-request Bombadil job is not nightly. A scheduled workflow that never runs Bombadil isn't either.
    With *mirror*, one whose step runs Bombadil through a script in the repo is found too.
    """
    loaded = yamlio.safe_load(text) or {}
    if not isinstance(loaded, dict) or not _scheduled(_trigger(loaded)):
        return None
    data: dict[Any, Any] = loaded
    jobs = _as_dict(data.get("jobs"))
    if not jobs:
        return None
    bombadil: dict[str, Any] | None = None
    leak_job: dict[str, Any] | None = None
    for name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        if bombadil is None and _is_bombadil_job(job):
            bombadil = job
        if leak_job is None and "leak" in str(name).lower():
            leak_job = job
    scripted: Workflow | None = None
    if bombadil is None and mirror is not None:
        by_script = _script_workflow(data, jobs, filename, mirror)
        if by_script is not None:
            bombadil, scripted = by_script
    if bombadil is None:
        return None
    with_ = _as_dict(bombadil.get("with"))
    defaults = _as_dict(bombadil.get("defaults"))
    run_defaults = _as_dict(defaults.get("run"))
    # First set directory. ``or`` would drop a configured 0 or False.
    wd_raw = run_defaults.get("working-directory")
    if wd_raw is None or wd_raw == "":
        wd_raw = with_.get("working-directory")
    workdir = _safe_rel(_literal(wd_raw))
    steps = _as_list(bombadil.get("steps"))
    spec_raw = _literal(with_.get("specification"))
    if not spec_raw:
        for step in steps:
            if isinstance(step, dict) and "bombadil-action" in str(step.get("uses") or ""):
                step_with = _as_dict(step.get("with"))
                spec_raw = _literal(step_with.get("specification"))
                origin = _literal(step_with.get("origin")) or DEFAULT_ORIGIN
                time_limit = _literal(step_with.get("time-limit"))
                break
        else:
            origin, time_limit = DEFAULT_ORIGIN, _literal(with_.get("time-limit"))
    else:
        origin = _literal(with_.get("origin")) or DEFAULT_ORIGIN
        time_limit = _literal(with_.get("time-limit"))
    spec = _join_workdir(workdir, spec_raw) if spec_raw else _join_workdir(workdir, "bombadil/spec.ts")
    uploads: list[tuple[str, str]] = []
    serve = ""
    for step in steps:
        if not isinstance(step, dict):
            continue
        step_with = _as_dict(step.get("with"))
        uses = str(step.get("uses") or "")
        if "upload-artifact" in uses and step_with.get("name"):
            uploads.append((str(step_with["name"]), str(step_with.get("path") or "")))
        if "bombadil-action" in uses:
            step_origin = _literal(step_with.get("origin"))
            if step_origin:
                origin = step_origin
            step_limit = _literal(step_with.get("time-limit"))
            if step_limit:
                time_limit = step_limit
            if not spec_raw:
                spec = _join_workdir(workdir, _literal(step_with.get("specification")) or "bombadil/spec.ts")
        found = _command(str(step.get("run") or ""), "server")
        if found.startswith("node "):
            serve = found
    # The trace's upload, not whichever upload (a server log, screenshots) comes last.
    named = [name for name, path in uploads if "bombadil" in f"{name} {path}".lower()]
    artifact = (named or [name for name, _ in uploads] or [DEFAULT_ARTIFACT])[0]
    build_command = _literal(with_.get("build-command"))  # empty for an expression with no default: nothing to run
    build = [_npm_step(build_command)] if build_command else _build_steps(steps)
    build = [s for s in build if s]
    if build_command and "npm ci" not in build:
        build = ["npm ci", *build]
    serve_dir = _literal(with_.get("serve-dir"))
    if not serve and serve_dir:
        serve = f"serve {serve_dir} on {origin}"
    if scripted is not None:
        workdir, spec, origin = scripted.workdir, scripted.spec, scripted.origin
        serve = f"./{scripted.script} (it builds, serves and walks the site, then stops the server)"
    leak_command = ""
    leak_script = ""
    leak_step = ""
    leak = _as_dict(leak_job)
    leak_steps = _as_list(leak.get("steps"))
    leak_defaults = _as_dict(leak.get("defaults"))
    leak_run = _as_dict(leak_defaults.get("run"))
    leak_own_wd = _safe_rel(_literal(leak_run.get("working-directory")))
    leak_wd = leak_own_wd or workdir
    for step in leak_steps:
        if not isinstance(step, dict):
            continue
        leak_command = _command(str(step.get("run") or ""), "check-leaks")
        if leak_command:
            script = leak_command.split()[1] if len(leak_command.split()) > 1 else ""
            # a run step's path is relative to the job's own working directory; with none set, the
            # Bombadil job's is a guess, and a path that already names it is taken as rooted
            leak_script = _join_workdir(leak_wd, script, relative=bool(leak_own_wd))
            first = next((ln.strip() for ln in str(step.get("run") or "").splitlines() if ln.strip()), "")
            leak_step = str(step.get("name") or "").strip() or f"Run {first}"
            break
    return Workflow(
        filename=filename, origin=origin or DEFAULT_ORIGIN, spec=spec, workdir=workdir,
        time_limit=time_limit, artifact_name=artifact or DEFAULT_ARTIFACT, build_steps=build,
        serve=serve, leak_command=leak_command, leak_script=leak_script, leak_step=leak_step,
        script=scripted.script if scripted else "", instrument=scripted.instrument if scripted else "",
    )


# A job, step, workflow or path segment that *is* the walk: "Bombadil", "Run Bombadil", "bombadil-nightly". Not
# "Delete old Bombadil traces".
_CALLED_BOMBADIL = re.compile(r"(?:run[ _-])?(?:nightly[ _-])?bombadil(?:[ _-](?:nightly|walk|run|tests?))?",
                              re.IGNORECASE)
# A command that starts it out of sight: an npm script, a make target, npx, or a variable for the binary.
_STARTS_BOMBADIL = re.compile(
    r"""(?:^|[;&|])[ \t]*(?:\w+=\S*[ \t]+)*(?:"""
    r"""(?:(?:npm|pnpm|yarn)[ \t]+run|make)[ \t]+(?:-C[ \t]+[^\s-]\S*[ \t]+|-\S+[ \t]+)*(?!-)[^\s;&|/]*bombadil"""
    r"""|npx[ \t]+(?:-\S+[ \t]+)*(?!-)[^\s;&|]*bombadil"""
    r"""|["']?\$\{?\w+\}?["']?[ \t]+browser[ \t]+test\b)""", re.IGNORECASE | re.MULTILINE)


def _uploads_bombadil(with_: dict[str, Any]) -> bool:
    """Whether an upload-artifact step names Bombadil or uploads a Bombadil path. A negated path (``!bombadil/**``)
    excludes it, so it doesn't count."""
    kept = [p.strip() for p in str(with_.get("path") or "").splitlines() if p.strip() and not p.strip().startswith("!")]
    return "bombadil" in f"{with_.get('name')} {' '.join(kept)}".lower()


def _meant_for_bombadil(text: str, filename: str) -> bool:
    """Whether a workflow :func:`parse_workflow` found no Bombadil command in is still a Bombadil nightly: it is
    scheduled, and its file name, or what it is called, runs or uploads, says so. A mention anywhere else (a comment,
    a label, a path it excludes or deletes) doesn't count."""
    data = _as_dict(yamlio.safe_load(text))
    if not _scheduled(_trigger(data)):
        return False

    def called(*names: Any) -> bool:
        return any(_CALLED_BOMBADIL.fullmatch(str(n or "").strip()) for n in names)

    if "bombadil" in filename.lower() or called(data.get("name")):
        return True
    jobs = _as_dict(data.get("jobs"))
    for job_id, job in jobs.items():
        job = _as_dict(job)
        if called(job_id, job.get("name")) or "bombadil" in str(job.get("uses") or "").lower():
            return True
        for step in map(_as_dict, _as_list(job.get("steps"))):
            uses, with_ = str(step.get("uses") or "").lower(), _as_dict(step.get("with"))
            if called(step.get("id"), step.get("name")) or "bombadil" in uses or (
                    "upload-artifact" in uses and _uploads_bombadil(with_)):
                return True
            if _STARTS_BOMBADIL.search(str(step.get("run") or "")):
                return True
    return any(called(*Path(workdir, script).with_suffix("").parts)
               for _, workdir, script in islice(_script_calls(data, jobs), MAX_SCRIPTS))


def _names_bombadil(path: Path) -> bool:
    try:
        return "bombadil" in f"{path.name}\n{path.read_text(encoding='utf-8', errors='replace')}".lower()
    except OSError:
        return "bombadil" in path.name.lower()


def discover(mirror: Path, unreadable: list[str] | None = None) -> list[Workflow]:
    """Scheduled Bombadil workflows under *mirror*/.github/workflows. The name of each file that names Bombadil and
    can't be read or parsed, or is meant to run it by a command that wasn't found, is added to *unreadable*."""
    root = mirror / ".github" / "workflows"
    if not root.is_dir():
        return []
    found: list[Workflow] = []
    for path in sorted(root.glob("*.yml")) + sorted(root.glob("*.yaml")):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            wf = parse_workflow(text, path.name, mirror)
        except (OSError, yamlio.yaml.YAMLError) as exc:
            logger.warning("bombadil: skip %s: %s", path, exc)
            if unreadable is not None and _names_bombadil(path):
                unreadable.append(path.name)
            continue
        if wf is not None:
            found.append(wf)
        elif _names_bombadil(path) and _meant_for_bombadil(text, path.name):
            logger.warning("bombadil: skip %s: a scheduled Bombadil workflow, but no command that runs it was found "
                           "in it or in a script it starts", path)
            if unreadable is not None:
                unreadable.append(path.name)
    return found


def _route(url: str) -> str:
    try:
        path = urlsplit(url).path or ""
    except ValueError:
        return ""
    if not path.startswith("/") or ".." in path.split("/"):
        return ""
    return path[:200]


def properties_in_trace(text: str) -> list[PropertyHit]:
    """One hit per violated property name in a ``trace.jsonl``. Later states add routes, not findings."""
    by_name: dict[str, PropertyHit] = {}
    order: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        # `bombadil trace --json` (0.8) puts the state under `metadata`; a 0.7 trace.jsonl has it at the top.
        if isinstance(entry.get("metadata"), dict):
            entry = entry["metadata"]
        state = entry.get("state")
        state_url = state.get("url") if isinstance(state, dict) else ""
        route = _route(str(entry.get("url") or state_url or ""))
        for raw in entry.get("violations") or []:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "").strip()
            if not _PROPERTY_NAME.match(name):
                continue
            try:
                detail = json.dumps(raw.get("violation"), ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                detail = ""
            detail = " ".join(detail.split())[:500]
            hit = by_name.get(name)
            if hit is None:
                hit = PropertyHit(name=name, detail=detail)
                by_name[name] = hit
                order.append(name)
            elif severity_for(name, detail) == "HIGH" and severity_for(name, hit.detail) != "HIGH":
                # The worst violation sets the severity: a 503 after a 404 is still a 5xx.
                hit.detail = detail
            if route and route not in hit.routes and len(hit.routes) < 8:
                hit.routes.append(route)
    return [by_name[name] for name in order]


def _property_line(mirror: Path | None, spec: str, name: str) -> int:
    if mirror is None or not spec:
        return 0
    path = mirror / spec
    try:
        if not path.resolve().is_relative_to(mirror.resolve()) or not path.is_file():
            return 0
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, RuntimeError, ValueError):
        return 0
    needle = re.compile(rf"\b{re.escape(name)}\b")
    for i, line in enumerate(lines, 1):
        if needle.search(line):
            return i
    return 0


def _finding(wf: Workflow, *, repo: str, name: str, severity: str, file_path: str, line: int,
             description: str, evidence: str, artifact_url: str, replay: str) -> Finding:
    return Finding(
        id="", type=TYPE, severity=severity, repo=repo, file_path=file_path, line=line, title=name,
        description=description, evidence=evidence[:2000],
        recommendation=_brief(wf, artifact_url=artifact_url, replay=replay), source=SOURCE,
    )


def findings_for(wf: Workflow, outcome: RunOutcome, *, repo: str, mirror: Path | None = None) -> list[Finding]:
    """Findings for one failed run: one per trace property, plus the leak check when that job failed.

    A run that violated nothing and failed its reach check is one finding that says so."""
    replay = replay_command(wf, f"{DEFAULT_ARTIFACT}/{outcome.binary_trace}" if outcome.binary_trace else "")
    # Both replays are relative to the working directory, and a finding's file to the repo root: say which. The leak
    # check has a working directory of its own.
    run_from = f" ({_from_workdir(wf)})" if _from_workdir(wf) else ""
    script_path = _join_workdir(wf.workdir, wf.script, relative=True) if wf.script else ""
    out: list[Finding] = []
    for hit in properties_in_trace(outcome.trace):
        file_path = wf.spec or script_path or (hit.routes[0] if hit.routes else wf.filename)
        where = ", ".join(hit.routes) if hit.routes else "the trace"
        out.append(_finding(
            wf, repo=repo, name=hit.name, severity=severity_for(hit.name, hit.detail),
            file_path=file_path, line=_property_line(mirror, wf.spec, hit.name),
            description=f"Nightly Bombadil violated `{hit.name}` at {where}.",
            evidence=hit.detail, artifact_url=outcome.artifact_url, replay=replay + run_from,
        ))
    if outcome.reach and outcome.has_trace and not outcome.trace:
        out.append(_finding(
            wf, repo=repo, name="reachCheck", severity="MEDIUM", file_path=wf.spec or script_path or wf.filename,
            line=0, description=(
                "The nightly Bombadil walk failed its reach check. No property was violated: the walk did not show "
                "every state the check requires, so the properties about the missing ones were not tested."
            ),
            evidence=outcome.reach, artifact_url=outcome.artifact_url,
            replay=(f"./{wf.script}" if wf.script else replay) + run_from,
        ))
    if outcome.leak_failed and not any(f.title == "leakCheck" for f in out):
        file_path = wf.leak_script or wf.filename
        replay_leak = wf.leak_command or "node scripts/check-leaks.mjs"
        out.append(_finding(
            wf, repo=repo, name="leakCheck", severity="MEDIUM", file_path=file_path, line=0,
            description="The nightly leak check failed after a forced GC.",
            evidence=wf.leak_command, artifact_url=outcome.artifact_url, replay=replay_leak,
        ))
    return out


_NO_VIOLATIONS = re.compile(rb'"violations"\s*:\s*\[\s*\]')
_MAX_TRACE_LINE = 4 * 1024 * 1024


def _trace_member(zf: zipfile.ZipFile) -> str:
    names = [
        n for n in zf.namelist()
        if n.endswith("trace.jsonl") and ".." not in n.split("/") and not n.startswith("/")
    ]
    return min(names, key=lambda n: (n.count("/"), len(n)), default="")


def _read_beside_trace(src: BinaryIO, outcome: RunOutcome) -> None:
    """What the artifact holds besides the violations: whether there is a ``trace.jsonl``, the ``reach.txt`` next to
    it, and Bombadil 0.8's binary trace."""
    with zipfile.ZipFile(src) as zf:
        member = _trace_member(zf)
        outcome.has_trace = bool(member)
        reach = f"{member.rpartition('/')[0]}/reach.txt".removeprefix("/")
        if member and reach in zf.namelist():
            with zf.open(reach) as fh:
                text = fh.read(MAX_REACH_BYTES).decode("utf-8", errors="replace")
            outcome.reach = " ".join("".join(c if c.isprintable() else " " for c in text).split())
        files = [i.filename for i in zf.infolist() if not i.is_dir() and _safe_rel(i.filename) == i.filename]
        for name in sorted(files, key=lambda n: (n.count("/"), n))[:50]:
            if not _PLAIN_PATH.match(name):
                continue
            with zf.open(name) as fh:
                if fh.read(len(_BINARY_TRACE)) == _BINARY_TRACE:
                    outcome.binary_trace = name
                    return


def trace_from_zip(src: BinaryIO) -> str:
    """``trace.jsonl`` from an actions artifact. The shallowest member wins, so ``shrunk/`` is not the run.

    Only the lines that carry violations are kept (they are all :func:`properties_in_trace` reads), so a
    long run's trace is read to its end instead of cut at ``MAX_TRACE_BYTES``."""
    with zipfile.ZipFile(src) as zf:
        member = _trace_member(zf)
        if not member:
            return ""
        kept: list[bytes] = []
        size = 0
        with zf.open(member) as fh:
            while line := fh.readline(_MAX_TRACE_LINE):
                if b'"violations"' not in line or _NO_VIOLATIONS.search(line):
                    continue
                size += len(line)
                if size > MAX_TRACE_BYTES:
                    logger.warning("bombadil: violations in %s past %d bytes left out", member, MAX_TRACE_BYTES)
                    break
                kept.append(line if line.endswith(b"\n") else line + b"\n")
        return b"".join(kept).decode("utf-8", errors="replace")


class GitHub:
    """The REST reads merge-poll uses, for workflow runs and their artifacts."""

    def __init__(self, token: str = "", opener: Opener | None = None, timeout_s: float = 60.0) -> None:
        self.token = token
        self._opener = opener
        self.timeout_s = timeout_s

    def get(self, path: str) -> bytes:
        if self._opener is not None:
            return self._opener(path)
        url = path if path.startswith("https://") else f"{API}{path}"
        if urlsplit(url).hostname != urlsplit(API).hostname:
            # The token is for api.github.com: an absolute URL to any other host is refused.
            raise BombadilError(f"refusing a GitHub read outside {API}: {path}")
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "ai-code-auditor-bombadil",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        # As in open_zip, the token never follows a redirect to another host (http_credential.request).
        req = http_credential.request(url, bearer=self.token, headers=headers, method="GET")
        try:
            with http_open.urlopen(req, timeout=self.timeout_s) as resp:
                return resp.read(MAX_ZIP_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise BombadilError(f"GitHub {exc.code} for {path}") from exc
        except urllib.error.URLError as exc:
            raise BombadilError(f"GitHub unreachable for {path}: {exc.reason}") from exc

    def get_json(self, path: str) -> Any:
        raw = self.get(path)
        if len(raw) > MAX_ZIP_BYTES:
            raise BombadilError(f"GitHub response over {MAX_ZIP_BYTES} bytes for {path}")
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BombadilError(f"GitHub response was not JSON for {path}") from exc

    @contextmanager
    def open_zip(self, path: str) -> Iterator[BinaryIO]:
        """The artifact zip, on disk when it came from GitHub so a large trace isn't held twice."""
        if self._opener is not None:
            yield io.BytesIO(self._opener(path))
            return
        url = f"{API}{path}"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "ai-code-auditor-bombadil",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        req = urllib.request.Request(url, headers=headers, method="GET")
        if self.token:
            # GitHub answers with a redirect to a signed storage URL on another host. urllib copies
            # ordinary headers onto the redirect, so the token goes as an unredirected header: it
            # reaches api.github.com only, never the storage host.
            req.add_unredirected_header("Authorization", f"Bearer {self.token}")
        with tempfile.TemporaryFile() as tmp:
            try:
                with http_open.urlopen(req, timeout=max(self.timeout_s, 180.0)) as resp:
                    total = 0
                    while chunk := resp.read(1 << 20):
                        total += len(chunk)
                        if total > MAX_ZIP_BYTES:
                            raise BombadilError(f"artifact over {MAX_ZIP_BYTES} bytes")
                        tmp.write(chunk)
            except urllib.error.HTTPError as exc:
                raise BombadilError(f"GitHub {exc.code} for {path}") from exc
            except urllib.error.URLError as exc:
                raise BombadilError(f"GitHub unreachable for {path}: {exc.reason}") from exc
            tmp.seek(0)
            yield tmp


def _check_slug(slug: str) -> str:
    if parse_github_slug(f"https://github.com/{slug}") != slug:
        raise BombadilError(f"not a GitHub repo: {slug!r}")
    return slug


def fetch_outcome(gh: GitHub, slug: str, wf: Workflow) -> RunOutcome | None:
    """The latest completed scheduled run. None when that workflow has no completed one yet.

    Only ``schedule`` runs count: a manual dispatch (a short time limit, another branch) is not the night's."""
    slug = _check_slug(slug)
    listed = gh.get_json(
        f"/repos/{slug}/actions/workflows/{quote(wf.filename)}/runs?per_page=1&event=schedule&status=completed"
    )
    runs = listed.get("workflow_runs") if isinstance(listed, dict) else None
    run = runs[0] if isinstance(runs, list) and runs else None
    if not isinstance(run, dict) or not run.get("id"):
        return None
    run_id = int(run["id"])
    conclusion = str(run.get("conclusion") or "")
    outcome = RunOutcome(run_id=run_id, conclusion=conclusion, created_at=str(run.get("created_at") or ""))
    if conclusion not in {"failure", "timed_out"}:
        return outcome
    jobs = gh.get_json(f"/repos/{slug}/actions/runs/{run_id}/jobs?per_page=100")
    for job in (jobs.get("jobs") if isinstance(jobs, dict) else None) or []:
        if isinstance(job, dict) and "leak" in str(job.get("name") or "").lower() and job.get("conclusion") == "failure":
            # A leak job that failed in its install or build found no leak: when the steps are listed,
            # the failed one has to be the leak check.
            steps = [s for s in _as_list(job.get("steps")) if isinstance(s, dict)]
            failed = [str(s.get("name") or "").lower() for s in steps if s.get("conclusion") == "failure"]
            leak_step = wf.leak_step.lower()
            if not steps or any("leak" in name or (leak_step and name == leak_step) for name in failed):
                outcome.leak_failed = True
    arts = gh.get_json(f"/repos/{slug}/actions/runs/{run_id}/artifacts?per_page=100")
    chosen: dict[str, Any] | None = None
    for art in (arts.get("artifacts") if isinstance(arts, dict) else None) or []:
        if isinstance(art, dict) and art.get("name") == wf.artifact_name and not art.get("expired") and art.get("id"):
            chosen = art
            break
    if chosen is None:
        return outcome
    art_id = int(chosen["id"])
    outcome.artifact_url = f"https://github.com/{slug}/actions/runs/{run_id}/artifacts/{art_id}"
    with gh.open_zip(f"/repos/{slug}/actions/artifacts/{art_id}/zip") as blob:
        outcome.trace = trace_from_zip(blob)
        _read_beside_trace(blob, outcome)
    return outcome


def _nothing_found(wf: Workflow, outcome: RunOutcome) -> str:
    """Why a failed run gave no finding."""
    if outcome.has_trace:
        return f"{wf.filename} failed with no violation in its trace"
    if outcome.binary_trace:
        return (f"{wf.filename} failed with no trace.jsonl: its artifact has only a binary trace "
                "(upload `bombadil trace --json`'s output beside it)")
    return f"{wf.filename} failed with no trace"


@dataclass(frozen=True)
class Mirror:
    repo: str
    slug: str
    path: Path


def mirrors_from_config(mirrors_path: str | Path | None = None, repos: list[str] | None = None) -> list[Mirror]:
    """Configured mirrors that are GitHub repos. *repos* limits them by mirror name."""
    from conductor.mirrors import load_mirrors_config

    cfg = load_mirrors_config(mirrors_path)
    want = set(repos or [])
    out: list[Mirror] = []
    for item in cfg.get("mirrors") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = str(item.get("url") or "").strip()
        raw_path = str(item.get("path") or "").strip()
        if not name or (want and name not in want):
            continue
        slug = parse_github_slug(url)
        if not slug or not raw_path:
            continue
        out.append(Mirror(name, slug, Path(raw_path).expanduser()))
    return out


_WORKFLOW_MAP_KEY = "bombadil_workflows"
# A run from within this long after a pack resolved makes no new one for its property: time for the fix to be reviewed
# and merged.
RESOLVED_HOLD_DAYS = 3


def _workflow_map(meta: dict[str, Any]) -> dict[str, dict[str, list[int]]]:
    raw = meta.get(_WORKFLOW_MAP_KEY)
    out: dict[str, dict[str, list[int]]] = {}
    if not isinstance(raw, dict):
        return out
    for repo, wfs in raw.items():
        if not isinstance(wfs, dict):
            continue
        cleaned = {
            str(wf): [int(fid) for fid in ids if isinstance(fid, int)]
            for wf, ids in wfs.items()
            if isinstance(ids, list)
        }
        if cleaned:
            out[str(repo)] = cleaned
    return out


def _attach(
    findings: list[Finding],
    finding_workflows: dict[int, str],
    drop_workflows: list[tuple[str, str]],
    clear_untagged_repos: set[str] | None = None,
) -> str:
    """Replace this source's findings per ``(repo, workflow)`` on the newest finished repo-audit run.

    Workflow ownership is tracked under ``AuditRun.metadata_json["bombadil_workflows"]``
    (``repo -> workflow_filename -> [finding_id, ...]``) so sibling workflows in the same repo clear
    and replace independently while keeping ``FindingRecord.source == "bombadil"``. Legacy untagged
    Bombadil rows (not listed under any workflow) are dropped for a repo only once every discovered
    workflow in that repo was decided (green or failed with violations) in the same ingest.

    That is the run ``/ui/findings`` shows. With no such run, a ``bombadil`` run is recorded so the
    page still has them; later ingests with still no such run reuse the newest ``bombadil`` run.
    """
    from sqlalchemy import delete, select

    from auditor.db import AuditRun, FindingRecord, utcnow
    from auditor.run_views import SUCCESS_STATUSES
    # db_session is annotated as returning a Session. This wrapper is the context manager that type-checks.
    from auditor.ui import _db_session

    with _db_session() as session:
        row = session.execute(
            select(AuditRun).where(
                AuditRun.pipeline == "repo-audit",
                AuditRun.status.in_(SUCCESS_STATUSES),
            ).order_by(AuditRun.started_at.desc()).limit(1)
        ).scalar_one_or_none()
        now = utcnow()
        scanned = sorted({f.repo for f in findings} | {repo for repo, _ in drop_workflows})
        if row is None:
            # Reuse the fallback run an earlier ingest recorded, so its workflow map still replaces findings.
            row = session.execute(
                select(AuditRun).where(AuditRun.pipeline == "bombadil")
                .order_by(AuditRun.started_at.desc()).limit(1)
            ).scalar_one_or_none()
            if row is not None:
                prev = dict(row.metadata_json or {})
                prev["scanned_repos"] = sorted(set(prev.get("scanned_repos") or []) | set(scanned))
                row.metadata_json = prev
                row.finished_at = now
        if row is None:
            from auditor.runtime import RunMetadata

            meta_init = RunMetadata.start("bombadil")
            row = AuditRun(
                run_id=meta_init.run_id, pipeline="bombadil", status="success",
                started_at=now, finished_at=now,
                metadata_json={
                    "scanned_repos": scanned,
                    "findings": len(findings),
                },
            )
            session.add(row)
            session.flush()
        run_id = row.run_id
        meta = dict(row.metadata_json or {})
        wf_map = _workflow_map(meta)

        for repo, wf_name in sorted(set(drop_workflows)):
            repo_wfs = wf_map.get(repo)
            if not repo_wfs:
                continue
            old_ids = repo_wfs.pop(wf_name, [])
            if not repo_wfs:
                wf_map.pop(repo, None)
            if old_ids:
                session.execute(delete(FindingRecord).where(
                    FindingRecord.run_id == run_id,
                    FindingRecord.source == SOURCE,
                    FindingRecord.repo == repo,
                    FindingRecord.id.in_(old_ids),
                ))

        for repo in sorted(clear_untagged_repos or ()):
            tagged_ids = {fid for ids in wf_map.get(repo, {}).values() for fid in ids}
            stmt = delete(FindingRecord).where(
                FindingRecord.run_id == run_id,
                FindingRecord.source == SOURCE,
                FindingRecord.repo == repo,
            )
            if tagged_ids:
                stmt = stmt.where(FindingRecord.id.notin_(tagged_ids))
            session.execute(stmt)

        added: list[tuple[str, str, FindingRecord]] = []
        for f in findings:
            f.validate()
            rec = FindingRecord(
                run_id=run_id, repo=f.repo, file_path=f.file_path, line=f.line,
                finding_type=f.type, severity=f.severity, title=f.title,
                source=f.source, created_at=now,
            )
            session.add(rec)
            added.append((f.repo, finding_workflows.get(id(f), ""), rec))
        if added:
            session.flush()
            for repo, wf_name, rec in added:
                if wf_name:
                    wf_map.setdefault(repo, {}).setdefault(wf_name, []).append(rec.id)

        if wf_map:
            meta[_WORKFLOW_MAP_KEY] = wf_map
        else:
            meta.pop(_WORKFLOW_MAP_KEY, None)
        row.metadata_json = meta
        return run_id


def carry_forward(keep: Callable[[str, str], bool]) -> int:
    """Copy the previous repo-audit run's Bombadil findings onto the newest one, for each ``(repo, workflow)`` that
    *keep* accepts. Nothing when the newest run already has some. Returns how many were copied."""
    from sqlalchemy import select

    from auditor.db import AuditRun, FindingRecord
    from auditor.run_views import SUCCESS_STATUSES
    from auditor.ui import _db_session

    with _db_session() as session:
        runs = session.execute(
            select(AuditRun).where(AuditRun.pipeline == "repo-audit", AuditRun.status.in_(SUCCESS_STATUSES))
            .order_by(AuditRun.started_at.desc()).limit(2)
        ).scalars().all()
        if len(runs) < 2 or _workflow_map(runs[0].metadata_json or {}):
            return 0
        new, old = runs
        kept: dict[str, dict[str, list[int]]] = {}
        copied = 0
        for repo, workflows in _workflow_map(old.metadata_json or {}).items():
            for workflow, ids in workflows.items():
                if not keep(repo, workflow):
                    continue
                rows = session.execute(select(FindingRecord).where(
                    FindingRecord.run_id == old.run_id, FindingRecord.source == SOURCE, FindingRecord.repo == repo,
                    FindingRecord.id.in_(ids))).scalars().all()
                copies = [FindingRecord(run_id=new.run_id, repo=r.repo, file_path=r.file_path, line=r.line,
                                        finding_type=r.finding_type, severity=r.severity, title=r.title,
                                        source=r.source, created_at=r.created_at) for r in rows]
                session.add_all(copies)
                session.flush()
                if copies:
                    kept.setdefault(repo, {})[workflow] = [c.id for c in copies]
                    copied += len(copies)
        if kept:
            new.metadata_json = {**(new.metadata_json or {}), _WORKFLOW_MAP_KEY: kept}
        return copied


def _past_packs(output_dir: Path) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    """This source's packs in the index, by ``(repo, file, property)``."""
    from auditor.agent_pack import list_packs

    past: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for e in list_packs(output_dir, kind=KIND, limit=1_000_000):
        past[(str(e.get("repo") or ""), str(e.get("file_path") or ""), str(e.get("title") or ""))].append(e)
    return past


def _utc(raw: str) -> datetime | None:
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _held(past: list[dict[str, Any]], run_id: str, ran_at: str = "") -> str:
    """Why a property that failed gets no pack this time, or empty.

    The emit never merges two findings of one run, nor merges into a resolved pack. So without this a run read twice,
    or a property that goes on failing while its fix waits to be merged, would be a new pack (and a paid session)
    every night. *ran_at* is when the failing GitHub run was made (now, when unknown): a run older than the fix's merge
    must not read as the property coming back, however late it is ingested."""
    if any(e.get("run_id") == run_id for e in past):
        return "this run already has its pack"
    if any(e.get("status") in ("open", "claimed", "in_progress", "unverified") for e in past):
        return ""  # the emit reports it again on that pack
    resolved = [e for e in past if e.get("status") == "resolved"]
    since = min(_utc(ran_at) or datetime.now(UTC), datetime.now(UTC)) - timedelta(days=RESOLVED_HOLD_DAYS)
    for e in resolved:
        at = _utc(str(e.get("status_updated_at") or ""))
        if at is None:
            # No usable resolution time (an older or hand-edited entry): hold rather than read it as outside the
            # window, which would make a new pack, and a paid session, every night.
            return (f"its pack was resolved, but less than {RESOLVED_HOLD_DAYS} days before this run, or at an "
                    "unknown time: the run may not have had the fix")
        if at > since:
            return (f"its pack was resolved less than {RESOLVED_HOLD_DAYS} days before this run, or after it: the run "
                    "may not have had the fix")
    return ""


def _emit(findings: list[Finding], *, output_dir: Path, run_ids: dict[int, str],
          ran_at: dict[int, str], mirrors: dict[str, Path], public_base_url: str,
          errors: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
    """Packs for *findings*, and the findings held back (:func:`_held`). *run_ids* maps each finding (by id()) to its
    GitHub run, so nights stay distinct, and *ran_at* to when that run was made. A repo whose packs couldn't be
    written is added to *errors*."""
    from auditor.agent_pack import emit_packs_from_findings, pack_rag_ingest_enabled
    from auditor.finding_match import title_tokens

    past = _past_packs(output_dir)
    held: list[dict[str, str]] = []
    groups: dict[tuple[str, str], list[Finding]] = defaultdict(list)
    for f in findings:
        mine = past.get((f.repo, f.file_path, f.title), [])
        if why := _held(mine, f"bombadil-{f.repo}-{run_ids.get(id(f), 'local')}", ran_at.get(id(f), "")):
            held.append({"repo": f.repo, "title": f.title, "reason": why})
            continue
        if not title_tokens(f.title):
            # a name with no word to match by (`ok`, `without`): the emit would make a new pack every night
            f.id = next((str(e["id"]) for e in mine if e.get("status") != "resolved" and not e.get("duplicate_of")), "")
        groups[(f.repo, run_ids.get(id(f), "local"))].append(f)
    ids: list[str] = []
    for (repo, gh_run), group in groups.items():
        try:
            packs = emit_packs_from_findings(
                group, output_dir=output_dir, kind=KIND, run_id=f"bombadil-{repo}-{gh_run}",
                repo_path=mirrors.get(repo, ""), public_base_url=public_base_url,
                ingest_rag=pack_rag_ingest_enabled(),
            )
        except Exception as exc:
            logger.exception("bombadil: pack emit failed for %s", repo)
            errors.append({"repo": repo, "error": f"packs not written: {type(exc).__name__}"})
            continue
        ids.extend(p.work_item_id for p in packs)
    return ids, held


def ingest(
    mirrors: list[Mirror],
    *,
    output_dir: str | Path,
    github: GitHub | None = None,
    token: str | None = None,
    dry_run: bool = False,
    public_base_url: str | None = None,
) -> dict[str, Any]:
    """Fetch each mirror's latest nightly run and store findings and packs.

    Each workflow clears or replaces only its own stored findings: a green workflow drops its own,
    a failed workflow with violations replaces its own, and an errored or inconclusive workflow
    keeps whatever it already had. ``dry_run`` fetches and reports, and writes nothing.
    """
    gh = github or GitHub(token if token is not None else github_token())
    if public_base_url is None:
        from conductor.publish import public_base_url as base

        public_base_url = base()
    findings: list[Finding] = []
    run_ids: dict[int, str] = {}
    ran_at: dict[int, str] = {}
    finding_workflows: dict[int, str] = {}
    mirror_paths = {m.repo: m.path for m in mirrors}
    errors: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    cleared_wfs: list[tuple[str, str]] = []
    replace_wfs: list[tuple[str, str]] = []
    clear_untagged_repos: set[str] = set()
    for mirror in mirrors:
        if not mirror.path.is_dir():
            errors.append({"repo": mirror.repo, "error": f"mirror not found: {mirror.path}"})
            continue
        workflows = discover(mirror.path)
        if not workflows:
            skipped.append({"repo": mirror.repo, "reason": "no nightly Bombadil workflow"})
            continue
        all_decided = True
        for wf in workflows:
            try:
                outcome = fetch_outcome(gh, mirror.slug, wf)
            # A cut download (a read timeout, a reset, a truncated zip) is this workflow's error, not the run's.
            except (BombadilError, OSError, ValueError, zipfile.BadZipFile, http.client.HTTPException) as exc:
                errors.append({"repo": mirror.repo, "workflow": wf.filename, "error": f"{type(exc).__name__}: {exc}"})
                all_decided = False
                continue
            if outcome is None:
                skipped.append({"repo": mirror.repo, "workflow": wf.filename, "reason": f"no completed run of {wf.filename}"})
                all_decided = False
                continue
            if outcome.conclusion == "success":
                cleared_wfs.append((mirror.repo, wf.filename))
                continue
            if outcome.conclusion not in {"failure", "timed_out"}:
                skipped.append({"repo": mirror.repo, "workflow": wf.filename, "reason": f"{wf.filename} concluded {outcome.conclusion}"})
                all_decided = False
                continue
            found = findings_for(wf, outcome, repo=mirror.repo, mirror=mirror.path)
            if not found:
                # Failed for something the trace doesn't name (a build, a crash): that proves nothing gone.
                skipped.append({"repo": mirror.repo, "workflow": wf.filename, "reason": _nothing_found(wf, outcome)})
                all_decided = False
                continue
            for f in found:
                run_ids[id(f)] = str(outcome.run_id)
                ran_at[id(f)] = outcome.created_at
                finding_workflows[id(f)] = wf.filename
            findings.extend(found)
            replace_wfs.append((mirror.repo, wf.filename))
        if all_decided:
            clear_untagged_repos.add(mirror.repo)
    drop_wfs = sorted(set(cleared_wfs) | set(replace_wfs))
    cleared = sorted({repo for repo, _ in cleared_wfs})
    stored_run = ""
    pack_ids: list[str] = []
    held: list[dict[str, str]] = []
    if not dry_run and (findings or drop_wfs or clear_untagged_repos):
        stored_run = _attach(findings, finding_workflows, drop_wfs, clear_untagged_repos)
        if findings:
            pack_ids, held = _emit(
                findings, output_dir=Path(output_dir), run_ids=run_ids, ran_at=ran_at,
                mirrors=mirror_paths, public_base_url=public_base_url, errors=errors,
            )
    return {
        "run_id": stored_run,
        "dry_run": dry_run,
        "findings": [
            {"repo": f.repo, "workflow": finding_workflows.get(id(f), ""), "title": f.title,
             "severity": f.severity, "file": f.file_path, "line": f.line}
            for f in findings
        ],
        "packs": pack_ids,
        "held": held,
        "cleared": cleared,
        "cleared_workflows": [{"repo": repo, "workflow": wf} for repo, wf in sorted(set(cleared_wfs))],
        "skipped": skipped,
        "errors": errors,
    }
