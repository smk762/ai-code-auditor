"""The static scanners (bandit, semgrep, the suite rules, workaround comments, committed credentials) a scan runs
beside the model.

A scanner that fails (not installed, timed out, a bad exit, output that isn't JSON) returns no findings, like a
clean run, so every failure is also recorded where a caller can see it: wrap the call in
:func:`recording_failures` and the list it yields names each failed tool and why. The nightly scan stores them
per repo (``static_failures``) and a scan with any is incomplete, so its silence closes no pack.

A scanner that ran but couldn't analyse a file (bandit's per-file ``errors``, semgrep's level "warn" errors) is not
a failed run: one odd file would else leave every scan of its repo incomplete. Each such file is reported instead:
wrap the call in :func:`recording_warnings` and the list it yields holds ``{"tool", "file", "message"}`` per file,
which the nightly run (``static_warnings``) and the merge refresh carry into their records for a person to triage.

Semgrep runs its ruleset less the rules and paths ``config/semgrep_exclude.yaml`` lists, each with its reason
(:func:`semgrep_excludes`), and a rule that file scopes by path is not reported in the files its globs name
(:func:`semgrep_rule_paths`); bandit runs the curated :data:`DEFAULT_BANDIT_TESTS`, and :data:`BANDIT_LEFT_OUT` says why
each mapped test it leaves out isn't run. :func:`dropped_rules` is both lists, which pack GC and the pack loop's
pre-flight read.
"""
from __future__ import annotations

import json
import logging
import os
import posixpath
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from fnmatch import fnmatchcase
from pathlib import Path

from argus_cortex.fs import PathRefused, safe_name

from auditor import rule_fixes
from auditor.contracts import Finding
from auditor.scan_failures import record_failure
from auditor.scan_failures import recording_failures as recording_failures  # callers use it from here

logger = logging.getLogger(__name__)
# Upper bound per tool run, so a pathological file or huge repo can't stall the audit.
STATIC_TOOL_TIMEOUT_S = 900

_WARNINGS: ContextVar[list[dict[str, str]] | None] = ContextVar("static_tool_warnings", default=None)
# Files reported per tool run; the rest are counted in one entry, so a tree of unparseable files can't bloat
# the run record.
MAX_WARNINGS_PER_RUN = 50


@contextmanager
def recording_warnings() -> Iterator[list[dict[str, str]]]:
    """Collect ``{"tool", "file", "message"}`` for every file a scanner inside the block couldn't analyse."""
    sink: list[dict[str, str]] = []
    token = _WARNINGS.set(sink)
    try:
        yield sink
    finally:
        _WARNINGS.reset(token)


def _warn_files(tool: str, problems: list[tuple[str, str]]) -> None:
    """Report the files *tool* couldn't analyse (``(file, message)`` pairs) to :func:`recording_warnings`."""
    sink = _WARNINGS.get()
    if sink is None or not problems:
        return
    for file, message in problems[:MAX_WARNINGS_PER_RUN]:
        sink.append({"tool": tool, "file": str(file or "")[:300], "message": str(message or "")[:300]})
    if len(problems) > MAX_WARNINGS_PER_RUN:
        sink.append({"tool": tool, "file": "",
                     "message": f"{len(problems) - MAX_WARNINGS_PER_RUN} more file(s) not listed"})


def _failed(tool: str, repo_name: str, why: str, detail: str = "") -> list[Finding]:
    """Log and record a failed scanner run. Returns the empty findings list its caller returns."""
    logger.warning("%s failed (%s) for %s; its findings are missing from this scan: %s", tool, why, repo_name,
                   detail)
    record_failure(tool, why, detail)
    return []


def _line(value: object) -> int:
    """A tool's reported line as an int: 0 when it is missing, null or not a number, so one odd result
    can't throw away the rest of the run's findings."""
    try:
        return int(value or 0)  # type: ignore[call-overload]
    except (TypeError, ValueError, OverflowError):  # Infinity, which json.loads accepts
        return 0


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _run_tool(cmd: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=STATIC_TOOL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        logger.warning("%s timed out after %ss; skipping its findings", cmd[0], STATIC_TOOL_TIMEOUT_S)
        return None
    except OSError as exc:  # gone or not runnable since tool_path found it: a failed run, as a shell reports one
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


def _report(tool: str, repo_name: str, result: subprocess.CompletedProcess[str]) -> dict | None:
    """The JSON report *tool* printed, or None with the failure recorded. Both scanners print one however little they
    find, so no output is a failed run, never a clean one: a Python tool that crashes exits 1, their code for "found
    something"."""
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        why = "output is not JSON" if result.stdout.strip() else f"no output (exit {result.returncode})"
        _failed(tool, repo_name, why, (result.stderr or "").strip()[-400:] or str(exc))
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        _failed(tool, repo_name, "output is not a report", str(payload)[:400])
        return None
    return payload


def tool_path(name: str) -> str | None:
    """The scanner's executable: on PATH, else beside this interpreter (the venv's bin). systemd user units get a
    PATH without the venv, so the nightly ``repo-run --batch`` found no semgrep and returned no semgrep findings
    without a word until the watchdog's canary (#364) said so."""
    try:
        name = safe_name(name, label="tool name")
    except PathRefused:
        return None
    found = shutil.which(name)
    if found:
        return found
    beside = Path(sys.executable).with_name(name)
    return str(beside) if beside.is_file() and os.access(beside, os.X_OK) else None


def run_static_checks(repo_name: str, repo_path: str) -> list[Finding]:
    from auditor import suite_rules, workaround

    findings: list[Finding] = []
    findings.extend(_run_bandit(repo_name, ["-r", repo_path], root=repo_path))
    findings.extend(_run_semgrep(repo_name, [repo_path], root=repo_path))
    findings.extend(suite_rules.scan(repo_name, repo_path))  # the argus-ci catalogue, as CI runs it (#55)
    findings.extend(workaround.scan(repo_name, repo_path))  # comments admitting a workaround (#60)
    findings.extend(_run_secrets(repo_name, repo_path))  # committed credentials (#759)
    return drop_vendored(findings, repo_path)


def _run_secrets(repo_name: str, root: str, rel: list[str] | None = None) -> list[Finding]:
    """``secret_screen.scan``: a detector that can't load is a failed run, so a silent scan closes no pack."""
    from auditor import secret_screen

    try:
        return secret_screen.scan(repo_name, root, rel)
    except secret_screen.ScreenUnavailable as exc:
        return _failed(secret_screen.SOURCE, repo_name, "detector unavailable", str(exc))


def drop_vendored(findings: list[Finding], root: str) -> list[Finding]:
    """*findings* less those on a vendored copy in the checkout at *root* (``auditor/vendored.py``): the scanners run
    over the whole tree, and a pack on an unedited copy is one pack GC closes and the next scan reopens (#647). One
    filter for every tool; paths are matched whether a tool reports them absolute or root-relative."""
    if not findings:
        return findings
    from auditor import vendored
    from auditor.repo_scanner import IGNORE_DIRS

    base = os.path.abspath(root)
    vend, read = vendored.for_checkout(Path(base), IGNORE_DIRS), vendored.disk_reader(Path(base))

    def rel(path: str) -> str:
        return os.path.relpath(path, base) if os.path.isabs(path) else path

    return [f for f in findings if not vend.why(rel(str(f.file_path or "")), read)]


def drop_excluded(findings: list[Finding], root: str, exclude: tuple[str, ...]) -> list[Finding]:
    """*findings* less those on a file *exclude* names (globs relative to the repo root *root*). Tools report
    absolute paths (semgrep, bandit) or root-relative ones (the suite rules), so both are matched."""
    if not exclude:
        return findings
    from auditor.repo_paths import excluded

    base = os.path.abspath(root)

    def rel(path: str) -> str:
        return os.path.relpath(path, base) if os.path.isabs(path) else path

    return [f for f in findings if not excluded(rel(str(f.file_path or "")), exclude)]


def _semgrep_named(path: str, file_paths: list[str], root: str | None) -> bool:
    """Whether a semgrep *path* is a file this named scan was asked to read.

    Absolute and root-relative spellings of one file match. A blank path is kept. With no *root*, a path
    that cannot be placed against a target of the other kind — a relative path against absolute targets, or
    an absolute path against relative targets — is kept: more findings, never fewer."""
    if not path:
        return True
    wanted = {os.path.normpath(p) for p in file_paths}
    norm = os.path.normpath(path)
    if norm in wanted:
        return True
    if not root:
        # Same-kind spellings were compared above. Different kinds cannot be joined without a root.
        path_abs = os.path.isabs(path)
        return any(os.path.isabs(p) != path_abs for p in file_paths)
    base = os.path.abspath(root)

    def placed(p: str) -> str:
        p = os.path.normpath(p)
        return p if os.path.isabs(p) else os.path.normpath(os.path.join(base, p))

    return placed(path) in {placed(p) for p in file_paths}


def run_static_checks_on_files(repo_name: str, file_paths: list[str], *, root: str | None = None,
                               exclude: tuple[str, ...] = ()) -> list[Finding]:
    """Run static analysis on specific files (for diff-targeted auditing). With *root*, the suite
    rules run too (they key hits by path relative to the repo root), and files the repo's *exclude*
    globs name are not scanned. A semgrep hit on a file that was not requested is not a finding of
    this scan."""
    if root and exclude:
        from auditor.repo_paths import excluded

        file_paths = [p for p in file_paths if not excluded(os.path.relpath(p, root), exclude)]
    if not file_paths:
        return []
    findings: list[Finding] = []
    findings.extend(_run_bandit(repo_name, list(file_paths), root=root))
    findings.extend(_run_semgrep(repo_name, list(file_paths), root=root))
    if root:
        from auditor import suite_rules

        from auditor import workaround

        rel = [os.path.relpath(p, root) for p in file_paths]
        findings.extend(suite_rules.scan(repo_name, root, rel))
        findings.extend(workaround.scan(repo_name, root, rel))
        findings.extend(_run_secrets(repo_name, root, rel))
    return [f for f in findings if f.source != "semgrep" or _semgrep_named(str(f.file_path or ""), file_paths, root)]


# The bandit rules the finding classes map (config/finding_classes.yaml), less those :data:`BANDIT_LEFT_OUT` lists.
# Measured on the 33 mirrors (tests excluded): about 130 findings, against about 6,400 in ai-code-auditor alone with
# bandit's defaults.
DEFAULT_BANDIT_TESTS = "B106,B108,B113,B602,B614"
# Each mapped bandit test the scans leave out, with why: bandit's counterpart of config/semgrep_exclude.yaml. Pack GC
# closes open packs from a test listed here that isn't run (``rule_excluded``), and the pack loop skips them, so a test
# goes in here only with its packs' record, never to quieten a scan. Changing it is a guard change: record it with
# `ai-audit harness-change add`. AI_AUDIT_BANDIT_TESTS turning a test back on brings its packs back on the next report.
BANDIT_LEFT_OUT: dict[str, str] = {
    "B603": "subprocess without a shell: low severity and about half of every hit across the suite",
    "B110": "ruff's S110 in the suite rules already reports it, so its packs would be twins",
    "B112": "ruff's S112 in the suite rules already reports it, so its packs would be twins",
    "B608": ("0 of 88 packs was a real injection path (64 wontfix, 2 hardening-only fixes, 22 open; 2026-12-08): it "
             "flags any SQL-looking f-string, HTML included; semgrep's formatted-sql-query still flags formatted SQL"),
    "B107": ("0 of 15 packs was real (13 wontfix, 2 open, 0 resolved; 2026-12-16, #653): every hit is an empty "
             "`token: str = \"\"` default meaning no token; B106 still flags a hard-coded password argument"),
    "B105": ("0 of 44 packs was a hard-coded password (21 wontfix, 19 open, 1 waiver, 3 obsolete; 2026-12-22, #653): "
             "the hits are env var, header and file names, messages and regexes; B106 still flags a hard-coded "
             "password argument and the committed-credential scan flags real keys"),
}
_BANDIT_SKIP_DIRS = "*/node_modules/*,*/.venv/*,*/venv/*,*/.git/*"


def bandit_tests() -> str:
    """The bandit rule ids to run (``AI_AUDIT_BANDIT_TESTS``, comma-separated), default :data:`DEFAULT_BANDIT_TESTS`."""
    return os.getenv("AI_AUDIT_BANDIT_TESTS", "").replace(" ", "").strip(",") or DEFAULT_BANDIT_TESTS


def bandit_left_out() -> dict[str, str]:
    """Each test :data:`BANDIT_LEFT_OUT` lists that :func:`bandit_tests` doesn't run, with its reason."""
    running = set(bandit_tests().split(","))
    return {t: why for t, why in BANDIT_LEFT_OUT.items() if t not in running}


def _is_test_path(path: str, root: str | None = None) -> bool:
    """A test file: hard-coded passwords and SQL strings in fixtures are the test's data, not a finding.

    Only the path inside the repo counts: with *root*, an absolute *path* is read relative to it, so a checkout
    that sits under a ``tests`` directory doesn't make every file in it a test."""
    if root and os.path.isabs(path):
        path = os.path.relpath(path, os.path.abspath(root))
    parts = Path(path).parts
    name = parts[-1] if parts else ""
    return (any(p in ("tests", "test") for p in parts[:-1]) or name.startswith("test_")
            or name.endswith("_test.py") or name == "conftest.py")


def _run_bandit(repo_name: str, target_args: list[str], *, root: str | None = None) -> list[Finding]:
    exe = tool_path("bandit")
    if exe is None:
        return _failed("bandit", repo_name, "not installed")
    cmd = [exe, *target_args, "-t", bandit_tests(), "-x", _BANDIT_SKIP_DIRS, "-f", "json", "-q"]
    result = _run_tool(cmd)
    if result is None:
        return _failed("bandit", repo_name, f"timed out after {STATIC_TOOL_TIMEOUT_S}s")
    if result.returncode not in (0, 1):
        return _failed("bandit", repo_name, f"exit {result.returncode}", (result.stderr or "").strip()[-400:])
    if (payload := _report("bandit", repo_name, result)) is None:
        return []
    errors = payload.get("errors") or []
    if errors:
        # Files bandit couldn't parse (a syntax or decode error) went unscanned; the rest did not. Reported as
        # warnings, not as a failed run: one unparseable file would otherwise leave every scan of the repo
        # incomplete, and an incomplete scan closes no pack anywhere in it (as semgrep's per-file warnings).
        first = _dict(errors[0])
        logger.warning("bandit could not analyse %d file(s) in %s, so their findings are missing; first: %s %s",
                       len(errors), repo_name, str(first.get("filename") or "")[:200],
                       str(first.get("reason") or errors[0])[:200])
        _warn_files("bandit", [(str(_dict(e).get("filename") or ""), str(_dict(e).get("reason") or e))
                               for e in errors])
    return _unique_ids([
        Finding(
            id=f"bandit:{issue.get('test_id') or 'unknown'}:{issue.get('filename')}:{issue.get('line_number')}",
            type="security",
            severity=_bandit_to_severity(issue.get("issue_severity", "LOW")),
            repo=repo_name,
            file_path=issue.get("filename", ""),
            line=_line(issue.get("line_number")),
            title=issue.get("test_name", "Bandit issue"),
            description=issue.get("issue_text", ""),
            evidence=issue.get("code", ""),
            recommendation=rule_fixes.GENERIC,  # the brief shows the rule's own fix
            source="bandit",
        )
        for issue in payload["results"]
        if not _is_test_path(str(issue.get("filename", "")), root)
    ])


def _semgrep_problem(error: object) -> tuple[str, str]:
    """``(file, message)`` for one of semgrep's per-file errors: the file is its ``path``, else its first span's."""
    e = _dict(error)
    if not e:
        return "", str(error)
    spans = e.get("spans") if isinstance(e.get("spans"), list) else []
    file = e.get("path") or (_dict(spans[0]).get("file") if spans else "") or ""
    kind = e.get("type")
    kind = kind[0] if isinstance(kind, list) and kind else kind
    message = str(e.get("message") or "").strip()
    return str(file), f"{kind}: {message}" if kind and message else str(message or kind or e)


SEMGREP_EXCLUDE_FILE = Path(__file__).resolve().parent.parent / "config" / "semgrep_exclude.yaml"


def _exclude_entry_name(entry: object, key: str, *, warn: bool = True) -> str:
    """The name *entry* of ``config/semgrep_exclude.yaml`` gives for *key*: a mapping carries it under *key*
    (``{"id": ..., "reason": ...}``), a plain string is the name itself. An entry that names neither is dropped,
    with a warning: dropping it in silence would leave the rule or path it meant to exclude in the scan, so the
    config mistake would go unseen (more findings, but undetected)."""
    value = entry.get(key) if isinstance(entry, dict) else entry
    name = value.strip() if isinstance(value, str) else ""
    if not name and warn:
        logger.warning("config/semgrep_exclude.yaml: ignoring an entry that names no %s: %r", key, entry)
    return name


def semgrep_excludes(path: Path | None = None) -> tuple[list[str], list[str]]:
    """The semgrep rule ids and path globs the scans leave out: ``(rules, paths)`` from
    ``config/semgrep_exclude.yaml``, where each entry carries the reason it was cut (an entry may also be the bare
    id or glob). ``AI_AUDIT_SEMGREP_EXCLUDE_RULES`` (comma-separated ids, or ``none`` to run every rule) replaces
    the file's rules, as ``AI_AUDIT_BANDIT_TESTS`` replaces bandit's. A missing or unreadable file excludes
    nothing: more findings, never fewer."""
    import yaml

    source = path or SEMGREP_EXCLUDE_FILE
    try:
        data = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        logger.warning("can't read %s, so semgrep runs every rule of its config: %s", source, exc)
        data = {}
    data = _dict(data)
    rules = [_exclude_entry_name(r, "id") for r in data.get("rules") or []]
    paths = [_exclude_entry_name(p, "glob") for p in data.get("paths") or []]
    override = os.getenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", "").replace(" ", "").strip(",")
    if override:
        rules = [] if override.lower() == "none" else override.split(",")
    return [r for r in rules if r], [p for p in paths if p]


def semgrep_rule_paths(path: Path | None = None) -> dict[str, tuple[str, ...]]:
    """Each path-scoped semgrep rule id with the globs it is not reported in: ``rule_paths`` in
    ``config/semgrep_exclude.yaml``, each entry with its reason. Semgrep has no per-rule path exclude, so the rule
    still runs and :func:`_run_semgrep` drops its findings there. A glob is matched against the repo-relative posix
    path and ``*`` crosses ``/`` (``*.test.*``, ``tests/*``). ``AI_AUDIT_SEMGREP_EXCLUDE_RULES=none`` (run every
    rule) lifts the scopes too. A missing or unreadable file scopes nothing: more findings, never fewer."""
    import yaml

    if os.getenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", "").replace(" ", "").strip(",").lower() == "none":
        return {}
    try:
        data = _dict(yaml.safe_load((path or SEMGREP_EXCLUDE_FILE).read_text(encoding="utf-8")) or {})
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}  # semgrep_excludes logs the unreadable file
    scopes: dict[str, tuple[str, ...]] = {}
    for entry in data.get("rule_paths") or []:
        rule, globs = _exclude_entry_name(entry, "id", warn=False), _dict(entry).get("globs")
        kept = tuple(g.strip() for g in globs if isinstance(g, str) and g.strip()) if isinstance(globs, list) else ()
        if rule and kept:
            # one entry per reason, so a rule may have several
            scopes[rule] = tuple(dict.fromkeys((*scopes.get(rule, ()), *kept)))
    return scopes


def _path_scoped(rule: str, path: str, root: str | None, scopes: dict[str, tuple[str, ...]]) -> bool:
    """Whether *rule* is scoped out of *path* (:func:`semgrep_rule_paths`). Only the path inside the repo counts:
    with *root*, an absolute *path* is read relative to it. A path that can't be placed inside the repo (absolute
    with no root, or above it) is never scoped out."""
    globs = scopes.get(rule)
    if not globs or not path:
        return False
    if os.path.isabs(path):
        if not root:
            return False
        path = os.path.relpath(path, os.path.abspath(root))
    rel = posixpath.normpath(path.replace("\\", "/"))
    if rel.startswith(("../", "/")) or rel in ("..", "."):
        return False
    return any(fnmatchcase(rel, g) for g in globs)


def semgrep_exclude_reasons(path: Path | None = None) -> dict[str, str]:
    """Each excluded semgrep rule id (:func:`semgrep_excludes`) with the one-line reason its entry in
    ``config/semgrep_exclude.yaml`` gives, or a note that the env override excluded it."""
    import yaml

    rules, _ = semgrep_excludes(path)
    override = os.getenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", "").replace(" ", "").strip(",")
    override_rules = set() if not override or override.lower() == "none" else set(override.split(","))
    config_error = False
    try:
        data = _dict(yaml.safe_load((path or SEMGREP_EXCLUDE_FILE).read_text(encoding="utf-8")) or {})
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        data = {}
        config_error = True
    why = {_exclude_entry_name(r, "id", warn=False): str(_dict(r).get("reason") or "").strip()
           for r in data.get("rules") or []}
    def reason(rule: str) -> str:
        if rule in override_rules:
            return "excluded by AI_AUDIT_SEMGREP_EXCLUDE_RULES"
        if why.get(rule):
            return why[rule]
        if config_error:
            return "excluded by semgrep exclude config (config unreadable)"
        return "excluded by semgrep exclude config (no reason given)"  # a listed rule with a blank reason
    return {r: reason(r) for r in rules}


def dropped_rules(path: Path | None = None) -> dict[str, str]:
    """Every scanner rule the scans no longer run, with its reason: the semgrep rules
    ``config/semgrep_exclude.yaml`` excludes (:func:`semgrep_exclude_reasons`) and the bandit tests
    :data:`BANDIT_LEFT_OUT` lists that aren't run (:func:`bandit_left_out`). Keyed by rule id as
    :func:`recorded_rule` reads it; the two id spaces don't meet (bandit's are ``B`` and three digits)."""
    return {**semgrep_exclude_reasons(path), **bandit_left_out()}


# Where each scanner's dropped rules are listed, for a note that says why a pack's rule no longer runs.
DROPPED_WHERE = {"semgrep": ("semgrep rule", "is in config/semgrep_exclude.yaml"),
                 "bandit": ("bandit test", "is left out of the bandit tests the scans run (static_tools.BANDIT_LEFT_OUT)")}


def dropped_note(source: str, rule: str) -> str:
    """``"<scanner> rule <id> <where it is dropped>"``, e.g. ``semgrep rule x is in config/semgrep_exclude.yaml``."""
    noun, where = DROPPED_WHERE.get(source, (f"{source} rule", "is no longer run"))
    return f"{noun} {rule} {where}"


def recorded_rule(source: str, finding_id: str, title: str) -> str:
    """The scanner rule id a pack's finding came from, from what the pack records. For ``provenance.source``
    ``semgrep``, the id in its ``finding_id`` (``semgrep:<rule id>:<path>:<line>``, as :func:`_run_semgrep` builds
    it), else its title (a semgrep finding's title is its rule id). For ``bandit``, the test id in its
    ``finding_id`` (``bandit:<test>:<path>:<line>``, :func:`_run_bandit`); a bandit title is the test's name, not
    its id, so without one it gives "". Never a rule id quoted in prose: any other source gives ""."""
    if source not in ("semgrep", "bandit"):
        return ""
    if finding_id.startswith(f"{source}:"):
        if finding_id.count(":") >= 2:
            return finding_id.split(":", 2)[1]
    return title.strip() if source == "semgrep" else ""


# Semgrep's own default takes nearly every core, and the extra jobs mostly wait on each other: argus-assay took 56 CPU
# seconds that way against 17 on 4 jobs on a busy 24-thread host, with the same findings, errors and files scanned.
SEMGREP_JOBS = 4


def semgrep_command(exe: str, target_args: list[str]) -> list[str]:
    """The semgrep command line: the ruleset, less :func:`semgrep_excludes`, on *target_args*, in at most
    :data:`SEMGREP_JOBS` jobs."""
    rules, paths = semgrep_excludes()
    jobs = min(SEMGREP_JOBS, os.cpu_count() or 1)
    return [exe, f"--config={semgrep_config()}", "--json", f"--jobs={jobs}",
            *(f"--exclude-rule={r}" for r in rules), *(f"--exclude={p}" for p in paths), *target_args]


def semgrep_config() -> str:
    """The semgrep ruleset (``AI_AUDIT_SEMGREP_CONFIG``, default ``p/default``). Never ``auto``: auto
    picks rules by sending project metrics, and the image's semgrep runs with metrics off
    (docker/semgrep.sh), so ``--config=auto`` exits with an error on every scan."""
    config = os.getenv("AI_AUDIT_SEMGREP_CONFIG", "").strip() or "p/default"
    if config == "auto":
        logger.warning("AI_AUDIT_SEMGREP_CONFIG=auto can't run with semgrep metrics off; using p/default")
        return "p/default"
    return config


def _run_semgrep(repo_name: str, target_args: list[str], *, root: str | None = None) -> list[Finding]:
    exe = tool_path("semgrep")
    if exe is None:
        return _failed("semgrep", repo_name, "not installed")
    cmd = semgrep_command(exe, target_args)
    result = _run_tool(cmd)
    if result is None:
        return _failed("semgrep", repo_name, f"timed out after {STATIC_TOOL_TIMEOUT_S}s")
    # 0 clean, 1 findings; anything else (registry unreachable, rate-limited, a config or parse
    # error) is a failed run, not a clean one: recorded (recording_failures), never passed off as "nothing".
    if result.returncode not in (0, 1):
        return _failed("semgrep", repo_name, f"exit {result.returncode}", (result.stderr or "").strip()[-400:])
    if (payload := _report("semgrep", repo_name, result)) is None:
        return []
    errors = payload.get("errors") or []
    if errors:
        first = errors[0] if isinstance(errors[0], dict) else {"message": str(errors[0])}
        logger.warning("semgrep reported %d error(s) for %s, so its findings may be incomplete; first: %s",
                       len(errors), repo_name, str(first.get("message") or first.get("type") or first)[:300])
        # Level "error" is a rule or config error, which stops rules running on every file: the run is recorded
        # as incomplete. A per-file parse or timeout problem is level "warn" and reported as a warning, not a
        # failure (one odd file would else leave every scan of the repo incomplete). The findings that came back
        # are kept either way.
        fatal = [e for e in errors if isinstance(e, dict) and str(e.get("level") or "").lower() == "error"]
        if fatal:
            record_failure("semgrep", f"{len(fatal)} error(s), findings incomplete",
                           str(fatal[0].get("message") or fatal[0].get("type") or "")[:300])
        _warn_files("semgrep", [_semgrep_problem(e) for e in errors
                                if not (isinstance(e, dict) and str(e.get("level") or "").lower() == "error")])
    scopes = semgrep_rule_paths()
    return _unique_ids([
        Finding(
            id=f"semgrep:{issue.get('check_id') or 'unknown'}:{issue.get('path')}:{_dict(issue.get('start')).get('line')}",
            type="code_quality",
            severity=_semgrep_to_severity(_dict(issue.get("extra")).get("severity") or "WARNING"),
            repo=repo_name,
            file_path=issue.get("path") or "",
            line=_line(_dict(issue.get("start")).get("line")),
            title=issue.get("check_id") or "Semgrep finding",
            description=_dict(issue.get("extra")).get("message") or "",
            evidence=_dict(issue.get("extra")).get("lines") or "",
            recommendation="Apply the Semgrep recommendation and re-run checks.",
            source="semgrep",
        )
        for issue in payload["results"]
        if isinstance(issue, dict)
        and not _path_scoped(str(issue.get("check_id") or ""), str(issue.get("path") or ""), root, scopes)
    ])


def _unique_ids(findings: list[Finding]) -> list[Finding]:
    """Ids are ``<tool>:<rule>:<path>:<line>`` (the rule where ``finding_class.static_rule_id``
    reads it), so two rules on one line stay two findings. A repeat of the same rule on the same
    line keeps the first id, and later ones get ``:2``, ``:3``, skipping a suffix already used.
    Findings and packs match on repo, file, type and title, never on this id, so the scheme can't
    reopen or duplicate packs."""
    # Every assigned id is recorded, including a ``:n`` rename. A later finding may already be
    # named that (a path or rule containing ``:2``), and a later duplicate must not be renamed
    # onto an id already handed out.
    seen: set[str] = set()
    for f in findings:
        base = f.id
        candidate = base
        n = 1
        while candidate in seen:
            n += 1
            candidate = f"{base}:{n}"
        f.id = candidate
        seen.add(candidate)
    return findings


def _bandit_to_severity(value: str) -> str:
    mapping = {"HIGH": "HIGH", "MEDIUM": "MEDIUM", "LOW": "LOW"}
    return mapping.get(value.upper(), "LOW")


def _semgrep_to_severity(value: str) -> str:
    # legacy levels plus the newer CRITICAL/HIGH/MEDIUM/LOW; an unknown level is not minimised
    mapping = {"ERROR": "HIGH", "WARNING": "MEDIUM", "INFO": "LOW",
               "CRITICAL": "CRITICAL", "HIGH": "HIGH", "MEDIUM": "MEDIUM", "LOW": "LOW"}
    level = str(value or "").upper()
    if level not in mapping:
        logger.warning("unknown semgrep severity %r; recording it as MEDIUM", value)
    return mapping.get(level, "MEDIUM")
