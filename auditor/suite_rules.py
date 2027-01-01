"""Suite rules (#55): the argus-ci lint catalogue, run by the auditor the same way CI runs it.

The catalogue lives in argus-ci (``suite-rules/``): every rule names its finding class (#53) and
has a positive and a negative fixture. Repos opt in through argus-ci's ``suite-rules.yml``
workflow, with a baseline that only shrinks. Here the same ``check.py`` runs as a subprocess
from the argus-ci mirror, so a scan's findings and CI can't disagree:

* ``scan()``: findings for the nightly and diff audits (source ``suite``, id
  ``suite:<rule>:<path>:<line>``, so the class maps straight from the rule id). Convention rules
  (``kind = "convention"``) enforce a code shape, not a class, so they are not findings.
* ``fixtures()``: the ``rules.fixtures`` gate. Every rule must fire on its positive fixture and stay
  silent on its negative one.

The catalogue is ``suite-rules/`` from the argus-ci mirror's ``origin/dev`` (exported to a cache by
tree hash), or ``AI_AUDIT_SUITE_RULES_DIR``.
ruff and semgrep come from ``$RUFF`` / ``$SEMGREP``, else from this environment.
"""
from __future__ import annotations

import ast
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from argus_cortex import fs

from auditor import dropped_findings
from auditor.contracts import Finding
from auditor.repo_paths import mirror_paths
from auditor.safe_paths import extract_tar
from auditor.scan_failures import record_failure

logger = logging.getLogger(__name__)

TOOL = "suite rules"  # its name in scan_failures.recording_failures
FIXTURES_NAME = "rules_fixtures.json"
SECURITY_CLASSES = frozenset({"ssrf", "path_traversal", "secret_exposure", "injection", "info_leak", "fail_open"})
_SEVERITIES = {"CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"}
# An older catalogue is pruned only once nothing has used it for this long. Every use touches
# it, and one check.py run is capped at 900s, so a concurrent run's catalogue is never pulled
# out from under it.
PRUNE_GRACE_S = 3600


def catalogue_dir(mirrors_path: str | Path | None = None, *,
                  cache_root: str | Path | None = None) -> Path | None:
    """The catalogue as merged on argus-ci's ``dev``: exported from the mirror's ``origin/dev`` into
    ``<output_dir>/_suite_rules/<sha>/``, so whatever branch the mirror has checked out doesn't
    matter. ``AI_AUDIT_SUITE_RULES_DIR`` points at a directory instead. None in an audit profile: the catalogue is
    the suite's CI, and a profile's repos don't run it (``auditor/profile.py``)."""
    from auditor.profile import active

    if active() is not None:
        return None
    env = os.getenv("AI_AUDIT_SUITE_RULES_DIR")
    if env:
        d = Path(env)
        return d if (d / "check.py").is_file() and (d / "catalogue.toml").is_file() else None
    ci = mirror_paths(mirrors_path).get("argus-ci")
    if ci is None or not (ci / ".git").exists():
        return None
    return export_catalogue(ci, Path(cache_root or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports") / "_suite_rules")


def export_catalogue(mirror: Path, cache: Path) -> Path | None:
    """The mirror's catalogue in *cache*, or None. A git that hangs or can't be started is recorded as a failed
    export, never raised: some callers ask for the catalogue outside any try."""
    try:
        return _export_catalogue(mirror, cache)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("suite rules export from %s failed: %s", mirror, exc)
        record_failure(TOOL, "catalogue export failed", str(exc))
        return None


def _export_catalogue(mirror: Path, cache: Path) -> Path | None:
    def git(*args: str, **kw: Any) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=mirror, capture_output=True, timeout=60, check=False, **kw)

    for ref in ("origin/dev", "HEAD"):
        r = git("rev-parse", "--verify", "-q", f"{ref}:suite-rules", text=True)
        if r.returncode == 0:
            tree = r.stdout.strip()
            break
    else:
        return None
    dest = cache / tree[:16]
    if (dest / "suite-rules" / "check.py").is_file():
        _touch(dest)
        return dest / "suite-rules"
    # Archive the tree object itself, not the symbolic ref: a fetch moving origin/dev between
    # the two calls would otherwise cache tree Y's files under tree X's name.
    arch = git("archive", "--format=tar", "--prefix=suite-rules/", tree)
    if arch.returncode != 0:
        record_failure(TOOL, "catalogue export failed",
                       arch.stderr.decode("utf-8", "replace").strip()[-300:])
        return None
    import io
    import tarfile

    tmp = cache / f".tmp-{tree[:16]}-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        with tarfile.open(fileobj=io.BytesIO(arch.stdout)) as tf:
            extract_tar(tf, tmp)
    except (tarfile.TarError, OSError) as exc:
        # Pruning below skips .tmp-* and the next run has another pid: never leave it behind.
        shutil.rmtree(tmp, ignore_errors=True)
        logger.warning("suite rules export of %s failed: %s", tree[:16], exc)
        record_failure(TOOL, "catalogue export failed", str(exc))
        return None
    if dest.is_dir() and not (dest / "suite-rules" / "check.py").is_file():
        shutil.rmtree(dest, ignore_errors=True)  # a half-removed export: it would block the rename on every run
    try:
        tmp.rename(dest)
    except OSError:  # another process exported the same tree first
        shutil.rmtree(tmp, ignore_errors=True)
    _touch(dest)
    _prune(cache, keep=dest.name)
    d = dest / "suite-rules"
    return d if (d / "check.py").is_file() else None


def _touch(d: Path) -> None:
    """Mark *d* as in use now (its mtime is what pruning reads)."""
    try:
        os.utime(d)
    except OSError:
        pass


def _prune(cache: Path, *, keep: str) -> None:
    """Drop catalogues other than *keep* that nothing has used for ``PRUNE_GRACE_S``."""
    cutoff = time.time() - PRUNE_GRACE_S
    for old in cache.iterdir():
        if old.name == keep or old.name.startswith(".tmp-"):
            continue
        try:
            if old.stat().st_mtime > cutoff:
                continue  # possibly another run's catalogue, still in use
        except OSError:
            continue
        shutil.rmtree(old, ignore_errors=True)


def _env() -> dict[str, str]:
    env = dict(os.environ)
    here = Path(sys.executable).parent
    for var, tool in (("RUFF", "ruff"), ("SEMGREP", "semgrep")):
        if not env.get(var):
            local = here / tool
            env[var] = str(local) if local.exists() else (shutil.which(tool) or tool)
    return env


def _run(cdir: Path, args: list[str], *, timeout: int = 900) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(cdir / "check.py"), *args], capture_output=True, text=True,
                          timeout=timeout, env=_env(), check=False)


def _in_repo(root: Path, path: str) -> bool:
    """Whether a hit's *path* names a file under *root*, links followed (a hit is data, like a model's reply)."""
    try:
        fs.safe_join(root, path, allow_absolute=True, label="hit path")
    except fs.PathRefused:
        return False
    return True


def scan(repo_name: str, repo_root: str | Path, paths: list[str] | None = None, *,
         cdir: Path | None = None) -> list[Finding]:
    """Guard-rule hits in *repo_root* (optionally only *paths*) as findings. Never raises: a scan that
    failed returns none and is recorded (:func:`scan_or_none`)."""
    return scan_or_none(repo_name, repo_root, paths, cdir=cdir) or []


def raw_hits(repo_name: str, repo_root: str | Path, *, cdir: Path | None = None) -> list[dict[str, Any]] | None:
    """Every rule's hits in *repo_root*, convention rules included, as ``check.py scan --json`` gives them (dicts with
    a str ``rule`` and an in-repo ``path``); None when the scan couldn't run. For reports that count convention
    hits (``auditor.shared_helpers``); findings come from ``scan``."""
    cdir = cdir or catalogue_dir()
    if cdir is None:
        return None
    root = Path(repo_root)
    try:
        r = _run(cdir, ["scan", "--root", str(root), "--json"])
        data = json.loads(r.stdout or "{}") if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        logger.warning("suite rules scan of %s failed: %s", repo_name, exc)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
        logger.warning("suite rules scan of %s gave no hit list", repo_name)
        return None
    return [h for h in data["hits"] if isinstance(h, dict) and isinstance(h.get("rule"), str)
            and isinstance(h.get("path"), str) and _in_repo(root, h["path"])]


# Every way a line or file is waived: semgrep's word (short or long form) anywhere in a comment, ruff's and flake8's
# on a line or for the whole file, and ruff's own directives (disable, ignore, file-ignore).
_WAIVER = re.compile(r"(?<=#)[ \t]*ruff[ \t]*:|\bnosem(?:grep)?\b|\bnoqa\b", re.IGNORECASE)
SOURCE_TIMEOUT_S = 120
# semgrep's default --max-target-bytes: it skips a larger file without a word, so that file was never checked.
SOURCE_MAX_BYTES = 1_000_000


def source_hits(source: str, path: str, rules: list[str], *, cdir: Path | None = None) -> list[tuple[str, int]] | None:
    """``(rule id, line)`` for each hit of *rules* in *source*, read as the repo file *path*, waived lines included: a
    waived line is still the pattern. The code is scanned alone, so a rule that reads other files sees none.

    None when the scan couldn't run or didn't read all of *source*, *source* is Python that doesn't parse, or the
    catalogue lacks one of *rules*: that is never "no hits" (#771)."""
    found = sources_hits({path: source}, rules, cdir=cdir)
    return None if found is None else found[path]


def sources_hits(sources: dict[str, str], rules: list[str], *,
                 cdir: Path | None = None) -> dict[str, list[tuple[str, int]]] | None:
    """:func:`source_hits` for several files in one scan, by path: None when it can't answer for every one of them."""
    where = ", ".join(sorted(sources)[:3])
    texts = {path: source.removeprefix("\ufeff")  # ast.parse refuses a BOM in a str; a file may start with one
             for path, source in sources.items()}
    for path, source in texts.items():
        if len(source.encode("utf-8", "replace")) > SOURCE_MAX_BYTES:
            return None
        if path.endswith(".py"):
            try:
                ast.parse(source)
            except (SyntaxError, ValueError):
                return None  # the rules skip what they can't parse, so the file would read as clean
    placed: dict[str, str] = {}  # the path as the scan reports it -> the caller's
    try:
        cdir = cdir or catalogue_dir()
        if cdir is None:
            return None
        with tempfile.TemporaryDirectory(prefix="suite-source-") as tmp:
            root = Path(tmp).resolve()
            for path, source in texts.items():
                target = fs.safe_join(root, path, label="path")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(_WAIVER.sub("waived", source), encoding="utf-8")
                placed[target.relative_to(root).as_posix()] = path
            r = _run(cdir, ["scan", "--root", str(root), "--json"], timeout=SOURCE_TIMEOUT_S)
            data = json.loads(r.stdout or "null") if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        logger.warning("suite rules: could not scan %s: %s", where, exc)
        return None
    # check.py exits 0 when semgrep timed out on the file or read only part of it, and says so on stderr. A full
    # scan prints nothing there, so anything at all counts: argus-ci may reword the message.
    if r.stderr.strip():
        logger.warning("suite rules: %s was not fully checked: %s", where, r.stderr.strip()[-300:])
        return None
    known, hits = (data.get("rules"), data.get("hits")) if isinstance(data, dict) else (None, None)
    if not isinstance(known, dict) or not isinstance(hits, list) or not set(rules) <= set(known):
        logger.warning("suite rules: no usable answer for %s on %s", ", ".join(rules), where)
        return None
    out: dict[str, list[tuple[str, int]]] = {path: [] for path in sources}
    for h in hits:
        if not isinstance(h, dict) or not isinstance(h.get("line"), int) or h["line"] < 1:
            return None  # a hit that can't be placed may be one of ours
        if h.get("rule") in rules:
            if (at := placed.get(str(h.get("path")))) is None:
                return None
            out[at].append((h["rule"], h["line"]))
    return {path: sorted(found) for path, found in out.items()}


def scan_or_none(repo_name: str, repo_root: str | Path, paths: list[str] | None = None, *,
                 cdir: Path | None = None) -> list[Finding] | None:
    """Like ``scan``, but None when the scan couldn't run, so a caller can tell that from no hits. A run that failed is
    recorded as the other scanners' are (``scan_failures.recording_failures``); having no catalogue is no failure."""
    def failed(why: str, detail: str = "") -> None:
        logger.warning("suite rules scan of %s failed (%s): %s", repo_name, why, detail)
        record_failure(TOOL, why, detail)

    root = Path(repo_root)
    try:
        cdir = cdir or catalogue_dir()
        if cdir is None:
            return None
        # "--": a repo path starting with "-" is a path, never an option such as --root
        r = _run(cdir, ["scan", "--root", str(root), "--json", "--", *(paths or [])])
        if r.returncode != 0:
            failed(f"exit {r.returncode}", r.stderr.strip()[-300:])
            return None
        data = json.loads(r.stdout)
    except subprocess.TimeoutExpired as exc:
        failed(f"timed out after {exc.timeout:g}s")
        return None
    except (OSError, ValueError) as exc:
        failed("did not run or gave no JSON", str(exc))
        return None
    if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
        failed("gave no hit list")
        return None
    meta = data.get("rules") if isinstance(data.get("rules"), dict) else {}
    hits = data["hits"]
    out = []
    for h in hits:
        # Untrusted tool output: a list/dict rule is unhashable and an int path can't join a Path.
        if not isinstance(h, dict) or not isinstance(h.get("rule"), str) or not h["rule"] \
                or not isinstance(h.get("path"), str) or not _in_repo(root, h["path"]):
            dropped_findings.suite_drop(repo_name, "malformed_hit", h)
            continue
        m = meta.get(h.get("rule")) or {}
        if not isinstance(m, dict) or not m or m.get("kind", "guard") != "guard":
            dropped_findings.suite_drop(repo_name, "convention_rule" if isinstance(m, dict) and m else
                                        "unknown_rule", h)
            continue
        try:
            line = int(h.get("line") or 0)
        except (TypeError, ValueError, OverflowError):  # OverflowError: JSON's Infinity
            line = 0
        cls = str(m.get("class") or "")
        sev = str(m.get("severity") or "MEDIUM").upper()
        out.append(Finding(
            id=f"suite:{h['rule']}:{h['path']}:{line}",
            type="security" if cls in SECURITY_CLASSES else "bug",
            severity=sev if sev in _SEVERITIES else "MEDIUM",
            repo=repo_name,
            file_path=str(root / h["path"]),
            line=line,
            title=f"{h['rule']}: {str(m.get('message') or '').split('. ')[0].rstrip('.')}",
            description=str(m.get("message") or "") + (f" ({h['detail']})" if h.get("detail") else ""),
            evidence=str(h.get("text") or ""),
            recommendation=(f"{m.get('message', '')} Suite rule `{h['rule']}` (argus-ci suite-rules, class {cls}); "
                            f"a reasoned `# noqa` / `# nosemgrep: {h['rule']}` silences one line."),
            source="suite",
        ))
    dropped_findings.suite_hits(repo_name, len(hits), len(out))
    return out


def fixtures(output_dir: str | Path | None = None, *, cdir: Path | None = None) -> dict[str, Any] | None:
    """Run the catalogue's fixture proofs; writes ``rules_fixtures.json``. None without a catalogue."""
    cdir = cdir or catalogue_dir()
    if cdir is None:
        return None
    try:
        r = _run(cdir, ["fixtures", "--json"])
        rules = json.loads(r.stdout or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        rules = []
        note = f"fixtures did not run: {exc}"
    else:
        if not isinstance(rules, list):  # e.g. null or {"error": ...}: a degraded report, not a crash
            note = f"unexpected fixtures output: {type(rules).__name__}"
            rules = []
        else:
            rules = [x for x in rules if isinstance(x, dict)]
            note = "" if rules else f"fixtures produced no results: {r.stderr.strip()[-200:]}"
    rep = {"at": datetime.now(UTC).isoformat(), "catalogue": str(cdir), "n": len(rules),
           "ok": sum(1 for x in rules if x.get("ok")), "rules": rules, "note": note}
    rep["rate"] = round(rep["ok"] / rep["n"], 4) if rep["n"] else None
    if output_dir is not None:
        (Path(output_dir) / FIXTURES_NAME).write_text(json.dumps(rep, indent=1))
    return rep
