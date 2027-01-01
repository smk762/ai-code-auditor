"""Audit profiles: a repo set audited apart from the default one (the suite in ``config/``).

A profile is a directory outside git, ``~/.config/ai-code-auditor/profiles/<name>/`` by default
(``AI_AUDIT_PROFILES_ROOT``), holding:

  profile.yaml            what the profile may spend and where it reports (required; ``PROFILE_KEYS``)
  ecosystem.yaml          its repo set, the schema of ``config/ecosystem.yaml`` (required)
  repo_mirrors.yaml       its mirror set, the schema of ``config/repo_mirrors.yaml`` (required)
  architecture_rules.yaml, autonomy.yaml, ecosystem.md
                          optional: absent means no rules, report-only (no PRs), no roles. Never the suite's
  limits.yaml             optional: laid over config/limits.yaml key by key, never the shared bill's keys
                          (auditor/limits.py)
  any other config/*.yaml optional override of a shared file (generator.yaml, guard_seeds.yaml, ...)

It is selected by ``AI_AUDIT_PROFILE_DIR`` or ``ai-audit --profile <name|dir>``, which sets that variable before
anything reads the environment. ``env_loader.load_env_file`` applies it in every process (CLI, timers, API,
scripts) before the DB engine binds: every state location's variable is overwritten so the run's reports,
packs, caches, decisions and findings DB live under the profile's state dir, and every outbound target
of the suite (status webhooks, the public API base, RAG) is blanked unless the profile names its own.
Without a profile nothing here changes anything: ``config_path`` returns ``config/<name>`` as before.

Public exports and suite-only steps call ``refuse`` (wiki, topology, demo tape, the ecosystem run, the
pack-awareness install, P0 labels); the suite-rules scanner finds no catalogue in a profile. Spend is tagged
with the profile in the shared ledger and capped by ``budget_usd`` (``auditor/spend_ledger.py``).
``validate_patch`` in a profile needs an audit API started in that profile (``api_base_url``): without one,
the nightly revalidation has no API to call and records an error instead.

This module must import nothing from ``auditor`` that loads the environment: ``env_loader`` calls it.
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from datetime import time as dtime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import yaml
from argus_cortex.fs import safe_join

from auditor.fsutil import host_path

PROFILE_ENV = "AI_AUDIT_PROFILE_DIR"
PROFILES_ROOT_ENV = "AI_AUDIT_PROFILES_ROOT"
REPO_ROOT = Path(__file__).resolve().parents[1]

# Files that describe a repo set. In a profile they come from the profile's directory only: a missing optional
# one means none, never the suite's (whose rules name suite repos, and whose autonomy lets PRs open).
REPO_SET_FILES = frozenset({"ecosystem.yaml", "repo_mirrors.yaml", "architecture_rules.yaml", "autonomy.yaml",
                            "ecosystem.md", "agents.yaml"})
REQUIRED_FILES = ("profile.yaml", "ecosystem.yaml", "repo_mirrors.yaml")
PROFILE_KEYS = frozenset({"budget_usd", "state_dir", "database_url_env", "api_base_url", "rag", "status_webhooks"})
SUITE_RAG_COLLECTIONS = frozenset({"audit_docs", "project_docs"})
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_REPO_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")

# Variables that name where the suite keeps state, and where a profile keeps it instead (under its state dir).
_STATE_FILES = {
    "AI_AUDIT_OUTPUT_DIR": "reports",
    "AI_AUDIT_EMBEDDING_INDEX_PATH": "index/code_embeddings.faiss",
    "AI_AUDIT_ARCH_MEMORY_PATH": "memory/architecture_memory.md",
    "AI_AUDIT_ARCH_RULES_PATH": "rules/architecture_rules.json",
    "AI_AUDIT_EXTRACTION_DECISIONS_PATH": "rules/extraction_decisions.json",
    "AI_AUDIT_STRUCTURE_DECISIONS_PATH": "rules/structure_decisions.json",
    "AI_AUDIT_STRUCTURE_PROPOSALS_PATH": "rules/structure_proposals.json",
    "AI_AUDIT_PRIVATE_IMPORT_DECISIONS_PATH": "rules/private_import_decisions.json",
    "AI_AUDIT_LLM_CACHE_PATH": "index/llm_review_cache.db",
    "AI_AUDIT_RAG_LEDGER": "reports/rag_ingested.json",
    "AI_AUDIT_EVAL_DIR": "eval",
    "AI_AUDIT_CONTEXT_NOTES_PATH": "memory/context_notes.md",
}
# Variables a profile run must not inherit from the suite's .env: they default to a path under the output dir
# (now the profile's), or name a suite run or checkout.
_CLEARED = ("AI_AUDIT_VALIDATE_GIT_DIR", "AI_AUDIT_VALIDATE_VENV_DIR", "AI_AUDIT_VALIDATE_NODE_DIR",
            "AI_AUDIT_MERGE_POLL_STATE", "AI_AUDIT_SUITE_RULES_DIR", "AI_AUDIT_RUN_ID", "AI_AUDIT_API_PID",
            "AI_AUDIT_RESUME_RUN_ID", "AI_AUDIT_DOCS_CHECKOUT", "RAG_CHAT_URL")


class ProfileError(ValueError):
    """A profile that can't be used. Never a fallback to the default profile."""


class ProfileRefused(RuntimeError):
    """A suite-only action (a public export, a suite target) asked for inside a profile."""


@dataclass(frozen=True)
class Profile:
    name: str
    dir: Path
    state_dir: Path
    budget_usd: float
    database_url: str
    api_base_url: str = ""
    rag_collection: str = ""
    rag_ingest_url_env: str = ""
    status_webhooks: str = ""  # JSON list, the AI_AUDIT_STATUS_WEBHOOKS format; "" = none
    repos: tuple[str, ...] = ()

    @property
    def rag_enabled(self) -> bool:
        return bool(self.rag_collection)

    def env(self) -> dict[str, str]:
        """Every variable activation sets, with its value."""
        env = {k: str(self.state_dir / rel) for k, rel in _STATE_FILES.items()}
        rag_url = os.getenv(self.rag_ingest_url_env, "").strip() if self.rag_ingest_url_env else ""
        env.update({
            "AI_AUDIT_AUTONOMY_CONFIG": str(self.dir / "autonomy.yaml"),
            "DATABASE_URL": self.database_url,
            "AI_AUDIT_PUBLIC_BASE_URL": self.api_base_url,
            "AI_AUDIT_MITHRANDIR_WEBHOOK_URL": "",
            "AI_AUDIT_STATUS_WEBHOOKS": self.status_webhooks,
            "AI_AUDIT_RAG_COLLECTION": self.rag_collection,
            "AI_AUDIT_RAG_INGEST_URL": rag_url,
            "RAG_INGEST_URL": rag_url,
            "AI_AUDIT_PACK_RAG_INGEST": "1" if self.rag_enabled and rag_url else "0",
            "AI_AUDIT_WIKI_RAG_INGEST": "0",
            "AI_AUDIT_LINCHPIN_LABELS": "0",
        })
        return env


# ── selection ────────────────────────────────────────────────────────────────

def profiles_root() -> Path:
    return Path(host_path(os.getenv(PROFILES_ROOT_ENV, "").strip() or "~/.config/ai-code-auditor/profiles"))


def resolve_dir(value: str) -> Path:
    """A profile's directory from a name (under ``profiles_root``) or a path."""
    v = str(value or "").strip()
    if not v:
        raise ProfileError("empty profile name")
    if "/" in v or v.startswith(("~", ".")):
        return Path(host_path(v)).resolve()
    if not _NAME.match(v) or v == "default":
        raise ProfileError(f"bad profile name {v!r}: lowercase letters, digits, '-' and '_' ('default' is the suite)")
    return (profiles_root() / v).resolve()


def select_from_argv(argv: list[str]) -> str:
    """Set ``AI_AUDIT_PROFILE_DIR`` from ``--profile`` given before the subcommand; returns the dir or "".

    ``cli.py`` calls this before it imports anything that binds the DB, so the flag and the variable act the same.
    It also installs the finite-USD type for the spend flags (auditor/cli_usd.py) before that parser is built:
    ``float`` would accept nan and inf, and a NaN cap never trips."""
    from auditor.cli_usd import install

    install()
    for i, tok in enumerate(argv):
        if not tok.startswith("-"):
            break  # the subcommand: a later --profile belongs to it, and argparse rejects it there
        value = None
        if tok == "--profile" and i + 1 < len(argv):
            value = argv[i + 1]
        elif tok.startswith("--profile="):
            value = tok.split("=", 1)[1]
        if value is not None:
            d = str(resolve_dir(value))
            os.environ[PROFILE_ENV] = d
            return d
    return ""


# ── loading and validation ───────────────────────────────────────────────────

def _yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ProfileError(f"{path}: {exc}") from exc


def _inside(path: Path, root: Path) -> bool:
    p, r = path.resolve(), root.resolve()
    return p == r or p.is_relative_to(r)


def suite_repo_names() -> set[str]:
    """Every repo the default profile knows (``config/ecosystem.yaml`` and ``config/repo_mirrors.yaml``)."""
    names: set[str] = set()
    for f, key in (("ecosystem.yaml", "repos"), ("repo_mirrors.yaml", "mirrors")):
        p = REPO_ROOT / "config" / f
        if p.exists():
            for item in (_yaml(p).get(key) or []):
                if isinstance(item, dict) and item.get("name"):
                    names.add(str(item["name"]))
    return names


def _norm_db(url: str) -> str:
    u = str(url or "").strip()
    return u.replace("postgresql://", "postgresql+psycopg://", 1) if u.startswith("postgresql://") else u


def _sqlite_path(url: str) -> Path | None:
    """Return the filesystem path from a sqlite URL, or None for non-file databases."""
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "sqlite" and not parsed.scheme.lower().startswith("sqlite+"):
        return None
    path = unquote(parsed.path)
    if path in ("", "/:memory:", ":memory:"):
        return None
    # SQLAlchemy treats sqlite:///relative.db as relative, while sqlite:////absolute.db is absolute.
    prefix = f"{parsed.scheme}:///"
    if url.lower().startswith(prefix.lower()) and not url.lower().startswith((prefix + "/").lower()):
        path = path.lstrip("/")
    return Path(path).resolve()


def load(directory: str | Path, *, suite_env: dict[str, str] | None = None) -> Profile:
    """Read and validate a profile. Raises ProfileError naming every problem; changes nothing.

    *suite_env* is the environment before activation (default: the current one), so the profile's DB and RAG
    collection can be checked against the suite's."""
    env = os.environ if suite_env is None else suite_env
    d = Path(directory)
    if not d.is_dir():
        raise ProfileError(f"profile directory {d} does not exist")
    d = d.resolve()
    errors: list[str] = []
    name = d.name
    if not _NAME.match(name) or name == "default":
        errors.append(f"directory name {name!r} is not a profile name (lowercase letters, digits, '-', '_')")
    if _inside(d, REPO_ROOT):
        errors.append(f"{d} is inside this repo: profiles live outside git ({profiles_root()})")
    missing = [f for f in REQUIRED_FILES if not (d / f).is_file()]
    if missing:
        raise ProfileError(f"profile {name!r}: missing {', '.join(missing)} in {d}")

    raw = _yaml(d / "profile.yaml")
    if not isinstance(raw, dict):
        raise ProfileError(f"{d / 'profile.yaml'}: expected a mapping")
    unknown = sorted(set(raw) - PROFILE_KEYS)
    if unknown:
        errors.append(f"profile.yaml: unknown keys {unknown} (known: {sorted(PROFILE_KEYS)})")
    budget = raw.get("budget_usd")
    # .nan and .inf are YAML floats: neither is < 0, and no spend ever reaches either, so the cap would be off
    if isinstance(budget, bool) or not isinstance(budget, (int, float)) or not math.isfinite(budget) or budget < 0:
        errors.append("profile.yaml: budget_usd (this profile's monthly spend cap, USD) is required, a number >= 0")
        budget = 0.0

    state = Path(host_path(str(raw.get("state_dir") or ""))) if raw.get("state_dir") else d / "state"
    if not state.is_absolute():
        errors.append(f"profile.yaml: state_dir {state} must be absolute (or start with ~)")
    elif _inside(state, REPO_ROOT):
        errors.append(f"profile.yaml: state_dir {state} is inside this repo; keep a profile's output outside git")

    db_env = str(raw.get("database_url_env") or "").strip()
    if db_env:
        db_url = str(env.get(db_env) or "").strip()
        if not db_url:
            errors.append(f"profile.yaml: database_url_env names {db_env}, which is unset")
    else:
        db_url = f"sqlite:///{state / 'audit.db'}"
    db_path = _sqlite_path(db_url)
    if db_path is not None and _inside(db_path, REPO_ROOT):
        errors.append(f"profile.yaml: database {db_path} is inside this repo; keep a profile's output outside git")
    suite_db = str(env.get("DATABASE_URL") or "sqlite:///./audit.db")
    if db_url and _norm_db(db_url) == _norm_db(suite_db):
        errors.append("the profile's database is the suite's DATABASE_URL: give it its own")

    rag = raw.get("rag")
    collection = ingest_env = ""
    if rag is not None:
        if not isinstance(rag, dict) or not rag.get("collection") or not rag.get("ingest_url_env"):
            errors.append("profile.yaml: rag needs collection and ingest_url_env (or leave rag out: no RAG sends)")
        else:
            collection, ingest_env = str(rag["collection"]).strip(), str(rag["ingest_url_env"]).strip()
            suite_coll = {*SUITE_RAG_COLLECTIONS, str(env.get("AI_AUDIT_RAG_COLLECTION") or "audit_docs")}
            if collection in suite_coll:
                errors.append(f"profile.yaml: rag.collection {collection!r} is the suite's: give the profile its own")

    hooks = raw.get("status_webhooks") or []
    if not isinstance(hooks, list) or not all(isinstance(h, dict) and h.get("name") and h.get("url") for h in hooks):
        errors.append("profile.yaml: status_webhooks must be a list of {name, url, token_env}")
        hooks = []

    repos = _check_repo_set(d, errors)
    if errors:
        raise ProfileError(f"profile {name!r} ({d}):\n  " + "\n  ".join(errors))
    return Profile(name=name, dir=d, state_dir=state, budget_usd=float(budget), database_url=db_url,
                   api_base_url=str(raw.get("api_base_url") or "").strip().rstrip("/"), rag_collection=collection,
                   rag_ingest_url_env=ingest_env, status_webhooks=json.dumps(hooks) if hooks else "",
                   repos=tuple(repos))


def _check_repo_set(d: Path, errors: list[str]) -> list[str]:
    """The profile's enabled repo names; problems go to *errors*. Each is scanned from its own mirror at
    ``~/mirrors/<name>`` (never a working checkout, as for the suite) and is no suite repo."""
    eco, mir = _yaml(d / "ecosystem.yaml"), _yaml(d / "repo_mirrors.yaml")
    repos = [r for r in (eco.get("repos") if isinstance(eco, dict) else None) or [] if isinstance(r, dict)]
    mirrors = {str(m.get("name")): m for m in (mir.get("mirrors") if isinstance(mir, dict) else None) or []
               if isinstance(m, dict) and m.get("name")}
    suite = suite_repo_names()
    names = []
    for r in repos:
        if str(r.get("enabled", True)).strip().lower() in {"false", "0", "no", "off"}:
            continue
        n = str(r.get("name") or "")
        if not _REPO_NAME.match(n):
            errors.append(f"ecosystem.yaml: bad repo name {n!r}")
            continue
        names.append(n)
        if n in suite:
            errors.append(f"ecosystem.yaml: {n} is a suite repo; the default profile audits it")
        want = host_path(f"~/mirrors/{n}")
        if host_path(str(r.get("path") or "")) != want:
            errors.append(f"ecosystem.yaml: {n} must be scanned from its mirror at ~/mirrors/{n}, never a working "
                          "checkout")
        m = mirrors.get(n)
        if m is None:
            errors.append(f"repo_mirrors.yaml: no mirror for {n}")
        elif host_path(str(m.get("path") or "")) != want:
            errors.append(f"repo_mirrors.yaml: {n}'s mirror must be at ~/mirrors/{n}")
    if not names:
        errors.append("ecosystem.yaml: no enabled repo")
    for n in sorted(set(mirrors) - set(names)):
        if n in suite:
            errors.append(f"repo_mirrors.yaml: {n} is a suite repo")
    return names


# ── activation ───────────────────────────────────────────────────────────────

_APPLIED: Profile | None = None


def apply_from_env() -> Profile | None:
    """Activate the profile ``AI_AUDIT_PROFILE_DIR`` names, once per directory: overwrite every state and
    outbound variable (``Profile.env``) and clear the ones a profile must not inherit. None without one."""
    global _APPLIED
    raw = os.environ.get(PROFILE_ENV, "").strip()
    if not raw:
        _APPLIED = None
        return None
    d = Path(host_path(raw)).resolve()
    if _APPLIED is not None and _APPLIED.dir == d:
        return _APPLIED
    p = load(d)
    for k in _CLEARED:
        os.environ.pop(k, None)
    os.environ.update(p.env())
    os.environ[PROFILE_ENV] = str(p.dir)
    for sub in ("reports", "index", "memory", "rules", "eval"):
        (p.state_dir / sub).mkdir(parents=True, exist_ok=True)
    _APPLIED = p
    return p


def active() -> Profile | None:
    """The active profile, applying it first if the variable was set since; None for the default profile."""
    if not os.environ.get(PROFILE_ENV, "").strip():
        return None
    return apply_from_env()


def name() -> str:
    """The active profile's name, or "" for the default profile (what the spend ledger and locks record)."""
    p = active()
    return p.name if p else ""


def config_path(filename: str, default: str | Path | None = None) -> Path:
    """Where to read ``config/<filename>``: the default's path (``config/<filename>``, or *default*) without a
    profile; in one, the profile's own copy. A repo-set file (``REPO_SET_FILES``) is only ever the profile's,
    even when it is missing; any other file falls back to the shared one."""
    shared = Path(default) if default is not None else Path("config") / filename
    p = active()
    if p is None:
        return shared
    own = safe_join(p.dir, filename, label="profile config")
    if filename in REPO_SET_FILES or own.exists():
        return own
    return shared


def ecosystem_doc() -> Path:
    """The roles table the scan prompt and world-model packs read: the suite's ``ecosystem/ecosystem.md``, or the
    profile's own ``ecosystem.md`` (often absent: no roles, and no suite overview)."""
    return config_path("ecosystem.md", REPO_ROOT / "ecosystem" / "ecosystem.md")


def refuse(what: str) -> None:
    """Raise ProfileRefused when a profile is active: *what* is suite-only (public, or aimed at suite targets)."""
    p = active()
    if p is not None:
        raise ProfileRefused(f"{what} is suite-only and refused in profile {p.name!r}: a profile publishes nothing "
                             "and reaches no suite target (auditor/profile.py)")


def check_db_bound(bound_url: str) -> None:
    """Raise ProfileError when the findings DB engine is bound (*bound_url*: ``auditor.db.normalized_database_url``)
    to another database than the active profile's: ``auditor.db`` binds at import, so a profile selected after
    that would write into the suite's DB."""
    p = active()
    if p is None:
        return
    if _norm_db(bound_url) != _norm_db(p.database_url):
        raise ProfileError(f"profile {p.name!r}: the DB engine was bound to another database before the profile "
                           "was selected; set AI_AUDIT_PROFILE_DIR (or --profile) before the process starts")


def describe(p: Profile) -> dict[str, Any]:
    """What ``ai-audit profile show`` prints."""
    return {"name": p.name, "dir": str(p.dir), "state_dir": str(p.state_dir), "repos": list(p.repos),
            "budget_usd": p.budget_usd, "database": "own sqlite" if p.database_url.startswith("sqlite") else "own",
            "api_base_url": p.api_base_url or None, "rag_collection": p.rag_collection or None,
            "status_webhooks": len(json.loads(p.status_webhooks)) if p.status_webhooks else 0,
            "autonomy": "profile autonomy.yaml" if (p.dir / "autonomy.yaml").exists() else "report (no PRs)"}


# ── timer schedule ───────────────────────────────────────────────────────────

PROFILE_RUN_MIN = 60  # how long a profile's nightly run is assumed to take: it must end before a busy window opens
TIMER_RUN_MIN = 60    # how long another overnight timer's run is assumed to hold the host after it starts
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass(frozen=True)
class Busy:
    name: str
    start: int  # minutes after midnight, local
    end: int    # may pass 1440 (a window over midnight)
    days: tuple[str, ...] = _DAYS


def _minutes(duration: Any) -> int:
    """A lease window's length in minutes: ``5h``, ``90m``, ``1h30m`` or ``1.5h``, as argus-iris writes them."""
    from decimal import ROUND_HALF_UP, Decimal

    m = re.fullmatch(r"\s*(?:(\d+(?:\.\d+)?)h)?\s*(?:(\d+)m)?\s*", str(duration))
    if not m or not (m.group(1) or m.group(2)):
        raise ProfileError(f"config/gpu_lease.yaml: duration {duration!r} is not like 5h, 90m or 1h30m")
    hours = Decimal(m.group(1) or 0) * 60
    return int(hours.quantize(Decimal("1"), rounding=ROUND_HALF_UP)) + int(m.group(2) or 0)


def _hhmm(s: str) -> int:
    t = dtime.fromisoformat(str(s).strip())
    return t.hour * 60 + t.minute


def busy_windows(root: Path = REPO_ROOT) -> list[Busy]:
    """When the host is already busy overnight: the rest windows (``config/rest_windows.yaml``), every other daily
    or weekly timer in ``contrib/systemd/user`` (its start plus ``TIMER_RUN_MIN``) and the GPU lease windows
    (``config/gpu_lease.yaml`` ``windows``, mirroring argus-iris's policy). Hourly timers are minutes long and left out."""
    out: list[Busy] = []
    rest = _yaml(root / "config" / "rest_windows.yaml") or {} if (root / "config" / "rest_windows.yaml").exists() else {}
    for w in rest.get("windows") or []:
        s, e = _hhmm(w["start"]), _hhmm(w["end"])
        out.append(Busy(f"rest window {w.get('name', '')}".strip(), s, e if e > s else e + 1440))
    gpu = _yaml(root / "config" / "gpu_lease.yaml") or {} if (root / "config" / "gpu_lease.yaml").exists() else {}
    for w in gpu.get("windows") or []:
        s = _hhmm(w["start"])
        out.append(Busy(f"GPU lease window {w.get('name', '')}".strip(), s, s + _minutes(w.get("duration", "1h")),
                        tuple(w.get("days") or _DAYS)))
    for timer in sorted((root / "contrib" / "systemd" / "user").glob("*.timer")):
        if timer.name.startswith("ai-audit-profile@"):
            continue
        for line in timer.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^OnCalendar=(?:(\w{3})\s+)?\*-\*-\*\s+(\d\d:\d\d)(?::\d\d)?\s*$", line.strip())
            if m:
                s = _hhmm(m.group(2))
                out.append(Busy(timer.stem, s, s + TIMER_RUN_MIN, (m.group(1),) if m.group(1) else _DAYS))
    return out


def schedule_conflicts(at: str, root: Path = REPO_ROOT) -> list[str]:
    """Why a daily profile run starting at *at* (``HH:MM``, the timer host's local time) would overlap a busy window,
    or [] when it doesn't. The run is assumed to take ``PROFILE_RUN_MIN``."""
    start = _hhmm(at)
    run = (start, start + PROFILE_RUN_MIN)
    why = []
    for b in busy_windows(root):
        for shift in (-1440, 0, 1440):  # either side of midnight
            if run[0] < b.end + shift and b.start + shift < run[1]:
                when = "" if b.days == _DAYS else f" on {', '.join(b.days)}"
                why.append(f"{b.name} {b.start // 60 % 24:02d}:{b.start % 60:02d}-{b.end // 60 % 24:02d}:{b.end % 60:02d}"
                           f"{when}")
                break
    return why
