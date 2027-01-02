"""A patch's passing suite run, kept so the same caller resending the same patch on the same commit needn't rerun it.

Agents resend a patch they have already validated (to re-read the answer, to retry a pack, to add a pack id), and the
nightly revalidation sends each merged fix again every night on the commit it merged onto (``base_ref``,
:mod:`auditor.revalidate`). From 2026-12-10 to 12-17, 889 of 1,647 validate_patch runs had validated that exact patch
on that exact commit before: 19.6 of 61 validation hours (#545 task 3). 789 of them were the same caller resending a
patch that had passed; repeated failures were under an hour; and three resends went from failed to passed, so a resend
is also how a flaky failure is retried.

So only the **patched suite run** (:func:`validator.validate_patch_tree`) is kept, and only when it:

- **passed**, cleanly: tool exactly ``pytest`` (no npm, lint-only or skipped part), a complete count with at least one
  test passed, nothing skipped for want of isolation, and no test set aside as only *flaky* on the base tree
  (``base_failures[...]["flaky"]``; a failure confirmed on the base by its rerun alone, :mod:`validate_base_cache`,
  is the commit's own and is kept). A failure is never kept, so resending a failed patch always runs it again;
- ran in test envs that are each a venv with an identity (:func:`validate_base_cache.env_identity`), recorded as
  the run used them;
- and the whole request ended without the tripwire firing.

It is reused only when everything that can change that run's outcome is the same: the repo, the full base commit sha
and whether it was pinned, the repo's directory in its checkout, the patch's bytes, the test timeout, the repo's
config entry, the validator's own code and its network plan file, whether CI's interpreter is used, whether pinned
torch packages get their CPU builds, how many workers a listed repo's suite is split across
(:func:`split_workers`), the network and filesystem isolation modes, and **the caller**
(below); and when every recorded env is still there with the same identity (an env evicted or rebuilt with other
versions is a miss). A new ``dev`` commit is a new base sha, so reuse can never hide what a later commit broke: it
only repeats a run on the very tree it already ran on.

**The same caller only.** The key holds who asked: the per-agent token's agent and token hash, the host job, or
the shared token. One agent resending another agent's patch never gets that agent's run: its own request runs the
suite. Who may be credited for a patch is decided exactly as without reuse: the suite result is the only thing
reused, and the evidence bar (repro runs, structure scans, the semantic check), the pack status write, the merge-
trust record and the attempt on each pack all happen for this request, for this caller. The revalidation job is
one caller, so it reuses its own run of a merged fix on the commit it merged onto until the env or the validator
changes, which is when a re-check can say anything new (it asks for stronger evidence, which still runs fresh).

A reused run says so: the response's ``reused`` names when it first ran and its action-log request id, the
attempt recorded on each pack carries ``reused``, and the action-log line has ``suite_reused``. Its
``duration_ms`` is the original run's. Kept runs older than :data:`MAX_AGE_S` are removed. ``AI_AUDIT_VALIDATE_
REUSE_RESULTS=0`` turns reuse off.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, is_dataclass
from pathlib import Path
from typing import Any

from auditor.contracts import ValidationResult
from auditor.fsutil import atomic_write_text
from auditor.validate_base_cache import env_identity, prune

logger = logging.getLogger(__name__)

DIR_NAME = "_validate_results"
MAX_AGE_S = 7 * 86400
_SHA_LENGTHS = (40, 64)
# The code that runs and judges a patched suite run: any change to it starts afresh. Read, never imported.
_CODE = ("validator.py", "netns.py", "validate_node.py", "validate_base_cache.py", "contracts.py", "tripwire.py",
         "validate_result_cache.py", "validate_base.py", "validate_cache.py", "proc.py", "safe_paths.py",
         "merge_trust.py")  # merge_trust.apply_patch makes the tree the suite runs on

_envs: contextvars.ContextVar[list[Path] | None] = contextvars.ContextVar("validate_result_envs", default=None)
EPHEMERAL_SENTINEL = Path("<ephemeral-venv>")


def enabled() -> bool:
    """Whether validate_patch reuses a kept run. On unless ``AI_AUDIT_VALIDATE_REUSE_RESULTS=0``."""
    return os.getenv("AI_AUDIT_VALIDATE_REUSE_RESULTS", "1").strip().lower() not in ("0", "false", "no", "off")


def hash_validator_sources() -> str:
    """Hash the validator sources beside this file, as they are on disk now."""
    here = Path(__file__).parent  # read, not imported: validator imports this module
    h = hashlib.sha256()
    for name in _CODE:
        try:
            h.update(name.encode() + b"\0" + (here / name).read_bytes())
        except OSError:
            h.update(name.encode() + b"\0missing")
    return h.hexdigest()[:16]


# Hashed once, at import, so it describes the code this process loaded. Read on the first call instead, an edit or
# pull after start would label this process's runs with code that never ran them, and the label would stick.
_VALIDATOR_VERSION = hash_validator_sources()


def validator_version() -> str:
    """A hash of the code that runs and judges a patched suite run: any change to it starts afresh."""
    return _VALIDATOR_VERSION


def network_allowances() -> str:
    """The network allow list as :mod:`netns` reads it (``config_path``: a profile's own copy when it has one), read
    for each request rather than once per process: an allowance changed without a restart is another key."""
    from auditor.netns import CONFIG_FILE
    from auditor.profile import config_path

    try:
        return hashlib.sha256(config_path(CONFIG_FILE).read_bytes()).hexdigest()[:16]
    except OSError:
        return "none"


def note_env(python: Path) -> None:
    """Called by :func:`validator.ensure_test_venv` with each env it hands out: recorded when a run is recording."""
    got = _envs.get()
    if got is not None:
        got.append(Path(python))


def note_ephemeral_env() -> None:
    """Mark a recording run as having used an ephemeral venv so it is never kept, even alongside shared envs."""
    got = _envs.get()
    if got is not None:
        got.append(EPHEMERAL_SENTINEL)


@contextmanager
def recording() -> Iterator[list[Path]]:
    """Record the test envs handed out inside the block (this thread's context only: an env handed out
    elsewhere isn't seen, and a run whose envs aren't all seen is never kept)."""
    got: list[Path] = []
    token = _envs.set(got)
    try:
        yield got
    finally:
        _envs.reset(token)


def caller_identity(current: dict[str, Any] | None) -> str:
    """Who asked, as the action log knows it: an agent's or the host jobs' token, or the shared token. "" (nothing
    kept or reused) for anything else: no auth, an open API, or a person's auth code or JWT, which name no one."""
    cur = current or {}
    caller = str(cur.get("caller") or "")
    if not (caller == "token" or caller.startswith(("agent:", "job:"))):
        return ""
    return "|".join([caller, str(cur.get("agent") or ""), str(cur.get("token_sha") or "")])


def _digest(value: Any) -> str:
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    try:
        text = json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = repr(value)
    # repr() can leave a lone surrogate outside U+DC80..U+DCFF unescaped; surrogateescape then
    # raises UnicodeEncodeError and aborts the caller instead of producing a digest.
    return hashlib.sha256(text.encode("utf-8", "backslashreplace")).hexdigest()[:24]


def keepable(result: ValidationResult, envs: list[Path]) -> bool:
    """Whether *result*, a patched suite run that used *envs*, is clean enough to stand for the next resend."""
    if not result.passed or result.skipped_reason or result.tool != "pytest" or result.errors or result.timed_out:
        return False
    tests = result.tests or {}
    if not isinstance(tests.get("passed"), int) or tests["passed"] < 1 or tests.get("partial"):
        return False  # partial: a project's run had no pytest summary, so its count is unknown
    # The patched run's own counts still hold the failures its base rerun confirmed as the commit's own: those are
    # kept with the pass, any failure beyond them is not.
    confirmed = 0
    for lists in (result.base_failures or {}).values():
        if not isinstance(lists, dict) or lists.get("flaky"):
            return False
        confirmed += len(lists.get("failed") or []) + len(lists.get("errored") or [])
    if confirmed and (len(envs) > 1 or len(result.base_failures or {}) > 1):
        return False
    if int(tests.get("failed") or 0) + int(tests.get("errors") or 0) > confirmed:
        return False
    return bool(envs) and all(p != EPHEMERAL_SENTINEL and env_identity(p) for p in envs)


def snapshot(envs: list[Path]) -> dict[str, str]:
    """Each env's identity now: taken as the suite run ends, so an env rebuilt later in the request (while the
    evidence bar runs) isn't credited with this run."""
    return {str(p): ("" if p == EPHEMERAL_SENTINEL else env_identity(p)) for p in dict.fromkeys(envs)}


@dataclass
class KeptResults:
    """Kept passing runs for one validate_patch request. ``hit`` holds the run reused, if any."""
    directory: Path
    key: str
    hit: dict[str, Any] = field(default_factory=dict)

    def get(self) -> ValidationResult | None:
        """The kept run for this request, or None: a missing, unreadable or stale entry, or one whose envs are
        gone or changed, is a miss."""
        if not self.key:
            return None
        path = self.directory / f"{self.key}.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("key") != self.key:
            return None
        try:
            if time.time() - float(data.get("at") or 0) > MAX_AGE_S:
                return None
        except (TypeError, ValueError):
            return None
        envs = data.get("envs")
        if not isinstance(envs, list) or not envs:
            return None
        for e in envs:
            if not (isinstance(e, dict) and e.get("identity") and env_identity(Path(str(e.get("python")))) == e["identity"]):
                return None
        r = data.get("result")
        if not isinstance(r, dict):
            return None
        try:
            # an entry kept before a field here existed is a miss
            result = ValidationResult(**{k: r[k] for k in ("passed", "tool", "duration_ms", "errors", "raw_output",
                                                           "timed_out")},
                                      skipped_reason=str(r.get("skipped_reason") or ""), tests=dict(r.get("tests") or {}),
                                      base_failures=dict(r.get("base_failures") or {}))
        except (KeyError, TypeError, ValueError):
            return None
        if not keepable(result, [Path(str(e["python"])) for e in envs]):
            return None
        self.hit = {"at": str(data.get("ran_at") or ""), "request": str(data.get("request") or "")}
        return result

    def put(self, result: ValidationResult, envs: list[Path], *, request_id: str = "", ran_at: str = "",
            identities: dict[str, str] | None = None) -> bool:
        """Keep *result* if :func:`keepable`. *identities* is :func:`snapshot` of *envs* as the run ended: an env
        that has changed since is not kept. Never raises: a run that can't be kept just runs again next time."""
        if not self.key or not keepable(result, envs):
            return False
        now = snapshot(envs)
        if identities is not None and any(identities.get(p) != i for p, i in now.items()):
            return False
        line = {"key": self.key, "at": int(time.time()), "ran_at": ran_at, "request": request_id,
                "envs": [{"python": p, "identity": i} for p, i in now.items()], "result": asdict(result)}
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.directory / f"{self.key}.json", json.dumps(line, sort_keys=True))
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("could not keep a validate_patch run: %s", exc)
            return False
        prune(self.directory, max_age_s=MAX_AGE_S)
        return True


def ci_python_flag() -> bool:
    """``validate.use_ci_python`` in config/limits.yaml: it picks the interpreter a test env is built on."""
    from auditor import limits

    try:
        return bool(limits.flag("validate.use_ci_python"))
    except (OSError, ValueError, KeyError, TypeError):  # an unreadable limits file: off, as limits reads it
        return False


def torch_cpu_flag() -> bool:
    """``validate.torch_cpu`` in config/limits.yaml: it picks which env a project that pins torch is tested in
    (:func:`validator.torch_cpu_pins`). The env a kept run used stays in the cache when the setting changes."""
    from auditor import limits

    try:
        return bool(limits.flag("validate.torch_cpu"))
    except (OSError, ValueError, KeyError, TypeError):  # an unreadable limits file: off, as limits reads it
        return False


def split_workers(repo: str) -> int:
    """How many workers *repo*'s suite may be split across (``validate.test_workers``), 0 where it isn't split: it isn't
    named in ``validate.split_repos`` (config/limits.yaml), or the count is 1. Its CI and test env have a say too
    (:func:`validator.parallel_args`); those follow from the commit, the patch and the env."""
    from auditor import limits

    try:
        workers = limits.count("validate.test_workers")
        return workers if workers > 1 and repo in limits.words("validate.split_repos") else 0
    except (OSError, ValueError, KeyError, TypeError):  # an unreadable limits file: one process
        return 0


def for_request(output_dir: str | Path, *, repo: str, base: Any, pinned: bool, patch: str, timeout_s: int,
                repo_cfg: Any, caller: str, python: str = "") -> KeptResults:
    """The kept run for this request's key ("" when the request can't be keyed: no caller, no full base sha)."""
    directory = Path(output_dir) / DIR_NAME
    sha = str(getattr(base, "sha", "") or "").lower()
    if not (enabled() and caller and repo and len(sha) in _SHA_LENGTHS and all(c in "0123456789abcdef" for c in sha)):
        return KeptResults(directory, "")
    parts = {
        "repo": repo, "sha": sha, "pinned": bool(pinned), "prefix": str(getattr(base, "prefix", "") or ""),
        "patch": hashlib.sha256(patch.encode("utf-8", "surrogateescape")).hexdigest(),
        "timeout_s": int(timeout_s), "repo_cfg": _digest(repo_cfg), "validator": validator_version(),
        "network_allowances": network_allowances(), "ci_python": ci_python_flag(), "caller": caller,
        "torch_cpu": torch_cpu_flag(),
        # how the tests are isolated (netns): a run made with the network or the filesystem open isn't this one
        "isolation": [os.getenv("AI_AUDIT_VALIDATE_NETWORK", ""), os.getenv("AI_AUDIT_VALIDATE_FS", "")],
    }
    if python:  # a run on a Python the request chose (#1484) is never one on the default's; default keys unchanged
        parts["python"] = python
    if workers := split_workers(repo):  # a suite split across another number of workers, or not split, is another run
        parts["split_workers"] = workers
    return KeptResults(directory, hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest())
