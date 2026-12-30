"""Two-tier pre-escalation gate before ``needs-human``:

* **Option A (Tier-Up Abandon & Re-Queue):** When a lower-tier hosted agent (``claude-code:*`` or ``fix-loop:*``,
  not a frontier ``HIGH``-tier model) exhausts fix attempts or fails validation on a non-sensitive PR whose pack(s)
  have not yet been escalated, post an explanation, close the PR without ``needs-human``, record each pack in
  ``<output_dir>/pack_escalations.json`` with ``min_severity: "HIGH"``, and reset the pack(s) to ``open`` so the
  next routing pass assigns a frontier model. Sunk ``spend_ledger`` rows remain intact on the closed PR.
* **Option B (Read-Only Senior Diagnosis + 1 Final In-Family Retry):** When a frontier PR, an already-escalated
  pack, or a sensitive/held PR exhausts retries (and has not yet been consulted), ask the pinned senior model
  (``config/routing.yaml`` ``pinned.chancellor``, default ``claude-opus-5-6``) for a read-only JSON diagnosis.
  On ``verdict == "retry_in_family"`` (for in-family retryable states), post a senior counsel comment, withhold
  ``needs-human``, and grant exactly 1 final in-family retry. On ``verdict == "escalate_human"`` (or if the bonus
  retry also fails, or the senior LLM is unavailable), proceed to ``needs-human`` with the diagnosis attached.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal

import yaml
from argus_cortex.fs import safe_join
from argus_cortex.timestamps import utc_now_iso

from auditor import pr_labels, pr_lease, secret_screen, untrusted, yamlio
from auditor.fsutil import atomic_write_text, set_aside
from auditor.profile import config_path as profile_config_path
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

ESCALATION_FILE = "pack_escalations.json"
SENIOR_COUNSEL_MARKER = "<!-- senior-consult -->"
DEFAULT_SENIOR_MODEL = "claude-opus-5-6"
DEFAULT_SENIOR_EFFORT = "high"
DEFAULT_FRONTIER_PREFIXES: tuple[str, ...] = ("claude-opus-5", "gemini-4-carbon", "gemini-4-neon")
HOSTED_AGENT_PREFIXES: tuple[str, ...] = ("claude-code:", "fix-loop:")
TIER_UP_STATES: frozenset[str] = frozenset({"red", "conflict", "test_missing", "review", "failed", "no_patch"})
IN_FAMILY_RETRYABLE_STATES: frozenset[str] = frozenset({"red", "conflict", "test_missing", "failed"})

STATE_READS = 3  # of a PR just closed, until GitHub says it is
STATE_WAIT_S = 2.0

MAX_DIFF_CHARS = 8_000
MAX_DETAIL_CHARS = 4_000
SENIOR_MAX_TOKENS = 1536
SENIOR_SPEND_LANE = "pr_scanner"

ROUTING_CONFIG_ENV = "AI_AUDIT_ROUTING_CONFIG"
DEFAULT_ROUTING_CONFIG_PATH = "config/routing.yaml"
PRS_FILE = "prs.json"

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)
_FENCE_RE = re.compile(r"```[A-Za-z0-9_-]*[ \t]*\n(.*?)```", re.DOTALL)
_PROVIDER_PREFIX_RE = re.compile(
    r"^(?:claude-code:|fix-loop:|cursor:|antigravity:|anthropic/|gemini/|xai/|openrouter/[^/]+/|openrouter/)"
)

SeniorVerdict = Literal["retry_in_family", "escalate_human"]
PreEscalationAction = Literal["tier_up", "retry_in_family", "escalate_human", "none"]
SeniorLlmFn = Callable[[str, str], str | tuple[str, float] | Mapping[str, Any] | None]


@dataclass(frozen=True)
class PackEscalation:
    """Persisted Option A tier-up record for one pack."""

    pack_id: str
    escalated_from_agent: str
    escalated_from_model: str
    closed_pr_url: str
    reason: str
    min_severity: str = "HIGH"
    escalated_at: str = ""


@dataclass(frozen=True)
class SeniorConsult:
    """Persisted Option B read-only senior counsel record for one PR URL."""

    pr_url: str
    head: str
    verdict: SeniorVerdict
    diagnosis: str
    fix_hint: str = ""
    model: str = ""
    cost_usd: float = 0.0
    at: str = ""


@dataclass(frozen=True)
class PreEscalationDecision:
    """Outcome of running the combined Option A / Option B pre-escalation gate."""

    action: PreEscalationAction
    reason: str = ""
    comment: str = ""
    diagnosis: str = ""
    fix_hint: str = ""
    consult: SeniorConsult | None = None
    escalations: tuple[PackEscalation, ...] = ()
    not_requeued: tuple[str, ...] = ()  # packs of a tier-up that are still not ``open``


# ── Frontier vs lower-tier classification ────────────────────────────────────

def normalize_model_token(agent_or_model: str) -> str:
    """Canonical comparable token for an agent id or model name (strips harness/provider prefixes, ``.`` -> ``-``)."""
    raw = str(agent_or_model or "").strip().lower()
    if not raw:
        return ""
    stripped = _PROVIDER_PREFIX_RE.sub("", raw)
    # Handle nested provider prefixes like "fix-loop:openrouter/openai/gpt-5.6-luna"
    stripped = _PROVIDER_PREFIX_RE.sub("", stripped)
    return stripped.replace(".", "-")


def same_agent_or_model(candidate: str, excluded: str) -> bool:
    """Whether *candidate* and *excluded* refer to the same underlying model or agent."""
    if not candidate or not excluded:
        return False
    c_raw, e_raw = str(candidate).strip().lower(), str(excluded).strip().lower()
    if c_raw == e_raw:
        return True
    c_norm, e_norm = normalize_model_token(c_raw), normalize_model_token(e_raw)
    return bool(c_norm and e_norm and c_norm == e_norm)


def _default_routing_config_path() -> Path:
    override = os.getenv(ROUTING_CONFIG_ENV, "").strip()
    return Path(override) if override else Path(profile_config_path("routing.yaml", DEFAULT_ROUTING_CONFIG_PATH))


def _read_raw_routing_mapping(routing_cfg: Any = None) -> Mapping[str, Any] | None:
    """Read raw routing mapping from a Mapping, path, or ``config/routing.yaml`` without importing ``task_routing``."""
    if isinstance(routing_cfg, Mapping):
        return routing_cfg
    if routing_cfg is not None and not isinstance(routing_cfg, (str, Path)):
        return None
    path = _default_routing_config_path() if routing_cfg is None else Path(routing_cfg)
    try:
        loaded = yamlio.safe_load(read_text_lenient(path))
    except (OSError, yaml.YAMLError) as exc:
        logger.debug("pre-escalation: could not read routing config %s: %s", path, exc)
        return None
    return loaded if isinstance(loaded, Mapping) else None


def _field(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, Mapping) else getattr(obj, key, None)


def _pool_shares(tasks: Mapping[str, Any], tiers: tuple[str, ...], pools: tuple[str, ...]) -> dict[str, float]:
    """Each model token in *pools* of *tiers*, with the largest regular share it holds there (0 for a standby arm)."""
    shares: dict[str, float] = {}
    for by_tier in tasks.values():
        for tier in tiers if isinstance(by_tier, Mapping) else ():
            for pool in pools:
                arms = _field(by_tier.get(tier), pool)
                for arm in arms if isinstance(arms, (list, tuple)) else ():
                    raw = _field(arm, "share_pct") if pool == "regular_share" else 0
                    share = float(raw) if isinstance(raw, (int, float)) else 0.0
                    for key in ("model", "agent"):
                        if token := normalize_model_token(str(_field(arm, key) or "")):
                            shares[token] = max(share, shares.get(token, 0.0))
    return shares


def frontier_models(routing_cfg: Any = None) -> frozenset[str]:
    """Normalized frontier model tokens: the models of the ``HIGH`` cells (``regular_share`` + ``standby``).

    A model that holds as much of ``LOW`` or ``MEDIUM`` as of ``HIGH`` is on trial there, not frontier: a pack it
    fails still goes one tier up, to the others."""
    tasks = _field(routing_cfg, "tasks") if routing_cfg is not None and not isinstance(routing_cfg, (str, Path)) else None
    if not isinstance(tasks, Mapping):
        raw = _read_raw_routing_mapping(routing_cfg)
        tasks = raw.get("tasks") if isinstance(raw, Mapping) else None
    if not isinstance(tasks, Mapping):
        return frozenset()
    high = _pool_shares(tasks, ("HIGH",), ("regular_share", "standby"))
    lower = _pool_shares(tasks, ("LOW", "MEDIUM"), ("regular_share",))
    return frozenset(t for t, share in high.items() if t not in lower or share > lower[t])


def is_frontier_agent(agent_or_model: str, routing_cfg: Any = None) -> bool:
    """Whether *agent_or_model* belongs to the ``HIGH`` frontier pool (falling back to static prefixes if config unreadable)."""
    token = normalize_model_token(agent_or_model)
    if not token:
        return False
    derived = frontier_models(routing_cfg)
    if derived:
        return token in derived
    return any(token.startswith(prefix) for prefix in DEFAULT_FRONTIER_PREFIXES)


def is_hosted_agent(author: str) -> bool:
    """Whether *author* is a hosted autonomous agent (``claude-code:*`` or ``fix-loop:*``), not a human/IDE PR."""
    norm = str(author or "").strip().lower()
    return any(norm.startswith(prefix) for prefix in HOSTED_AGENT_PREFIXES)


# ── Escalation state store (<output_dir>/pack_escalations.json) ──────────────

def _store_path(output_dir: str | Path) -> Path:
    return Path(output_dir) / ESCALATION_FILE


@contextlib.contextmanager
def _store_locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = safe_join(path.parent, path.name + ".lock", label="pack escalations lock")
    with open(lock, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _read_store_strict(path: Path) -> dict[str, dict[str, Any]]:
    """The store, empty when there is none yet. OSError when it can't be read, ValueError when it isn't the JSON
    this module writes: what it held is then unknown, which is not "nothing"."""
    try:
        raw = read_text_lenient(path)
    except FileNotFoundError:
        return {"packs": {}, "consults": {}}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    packs, consults = data.get("packs", {}), data.get("consults", {})
    if not isinstance(packs, dict) or not isinstance(consults, dict):
        raise ValueError("its packs or consults are not a JSON object")
    return {"packs": packs, "consults": consults}


def _read_store_for_update(path: Path) -> dict[str, dict[str, Any]]:
    """The store a writer adds to. A damaged one is kept under another name, never written over; one that can't be read
    raises, so its records aren't replaced by the new one alone."""
    try:
        return _read_store_strict(path)
    except ValueError as exc:
        kept = set_aside(path)
        logger.error("pre-escalation: %s is damaged (%s), kept as %s: which packs were raised and which PRs had a "
                     "consult starts over", path, exc, kept.name)
        return {"packs": {}, "consults": {}}


def _write_store_unlocked(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def load_store(output_dir: str | Path) -> dict[str, dict[str, Any]]:
    """Read ``<output_dir>/pack_escalations.json`` (empty dicts when absent, damaged or unreadable)."""
    path = _store_path(output_dir)
    try:
        return _read_store_strict(path)
    except (OSError, ValueError) as exc:
        logger.warning("pre-escalation: could not read %s: %s", path, exc)
        return {"packs": {}, "consults": {}}


def get_pack_escalation(output_dir: str | Path | None, pack_id: str) -> PackEscalation | None:
    """Return the persisted :class:`PackEscalation` for *pack_id*, or ``None``."""
    if output_dir is None or not pack_id:
        return None
    entry = load_store(output_dir)["packs"].get(pack_id)
    if not isinstance(entry, Mapping):
        return None
    return PackEscalation(
        pack_id=pack_id,
        escalated_from_agent=str(entry.get("escalated_from_agent") or ""),
        escalated_from_model=str(entry.get("escalated_from_model") or ""),
        closed_pr_url=str(entry.get("closed_pr_url") or ""),
        reason=str(entry.get("reason") or ""),
        min_severity=str(entry.get("min_severity") or "HIGH").upper(),
        escalated_at=str(entry.get("escalated_at") or ""),
    )


def is_pack_escalated(output_dir: str | Path | None, pack_id: str) -> bool:
    """Whether *pack_id* has already received its 1 Option A tier-up escalation."""
    return get_pack_escalation(output_dir, pack_id) is not None


def record_pack_escalation(output_dir: str | Path, escalation: PackEscalation) -> PackEscalation:
    """Atomically persist *escalation* in ``<output_dir>/pack_escalations.json``."""
    path = _store_path(output_dir)
    stamped = PackEscalation(
        pack_id=escalation.pack_id,
        escalated_from_agent=escalation.escalated_from_agent,
        escalated_from_model=escalation.escalated_from_model,
        closed_pr_url=escalation.closed_pr_url,
        reason=escalation.reason,
        min_severity=(escalation.min_severity or "HIGH").upper(),
        escalated_at=escalation.escalated_at or utc_now_iso(),
    )
    with _store_locked(path):
        store = _read_store_for_update(path)
        payload = asdict(stamped)
        payload.pop("pack_id", None)
        store["packs"][stamped.pack_id] = payload
        _write_store_unlocked(path, store)
    return stamped


def get_consult(output_dir: str | Path | None, pr_url: str) -> SeniorConsult | None:
    """Return the persisted :class:`SeniorConsult` for *pr_url*, or ``None``."""
    if output_dir is None or not pr_url:
        return None
    entry = load_store(output_dir)["consults"].get(pr_url)
    if not isinstance(entry, Mapping) or entry.get("status") == "pending":
        return None
    raw_verdict = str(entry.get("verdict") or "escalate_human")
    verdict: SeniorVerdict = "retry_in_family" if raw_verdict == "retry_in_family" else "escalate_human"
    return SeniorConsult(
        pr_url=pr_url,
        head=str(entry.get("head") or ""),
        verdict=verdict,
        diagnosis=str(entry.get("diagnosis") or ""),
        fix_hint=str(entry.get("fix_hint") or ""),
        model=str(entry.get("model") or ""),
        cost_usd=float(entry.get("cost_usd") or 0.0),
        at=str(entry.get("at") or ""),
    )


def _claim_consult(output_dir: str | Path, pr_url: str) -> bool:
    """Atomically claim *pr_url* before calling the senior LLM; return ``False`` if already claimed or recorded, or
    when the store can't be read (a consult is paid for, and this PR may have had its one)."""
    path = _store_path(output_dir)
    with _store_locked(path):
        try:
            store = _read_store_for_update(path)
        except OSError as exc:
            logger.warning("pre-escalation: no consult on %s, could not read %s: %s", pr_url, path, exc)
            return False
        if pr_url in store["consults"]:
            return False
        store["consults"][pr_url] = {"status": "pending", "at": utc_now_iso()}
        _write_store_unlocked(path, store)
    return True


def _release_consult_claim(output_dir: str | Path, pr_url: str) -> None:
    """Release an in-flight pending claim for *pr_url* after a failed or empty consult. A failure is logged: the claim
    then stays, and the PR goes to a person without a consult."""
    path = _store_path(output_dir)
    try:
        with _store_locked(path):
            store = _read_store_for_update(path)
            entry = store["consults"].get(pr_url)
            if isinstance(entry, Mapping) and entry.get("status") == "pending":
                store["consults"].pop(pr_url, None)
                _write_store_unlocked(path, store)
    except OSError as exc:
        logger.warning("pre-escalation: could not release the consult claim on %s in %s: %s", pr_url, path, exc)


def record_consult(output_dir: str | Path, consult: SeniorConsult) -> SeniorConsult:
    """Atomically persist *consult* in ``<output_dir>/pack_escalations.json`` with redacted diagnosis/hint.

    One that can't be saved is logged and returned as ``escalate_human``: it is paid for, so its diagnosis is kept, but
    a retry nobody recorded could be granted again."""
    path = _store_path(output_dir)
    safe_diagnosis = secret_screen.redact(consult.diagnosis, where=f"senior diagnosis {consult.pr_url}")
    safe_hint = secret_screen.redact(consult.fix_hint, where=f"senior fix_hint {consult.pr_url}") if consult.fix_hint else ""
    stamped = SeniorConsult(
        pr_url=consult.pr_url,
        head=consult.head,
        verdict=consult.verdict,
        diagnosis=safe_diagnosis,
        fix_hint=safe_hint,
        model=consult.model,
        cost_usd=round(float(consult.cost_usd), 6),
        at=consult.at or utc_now_iso(),
    )
    try:
        with _store_locked(path):
            store = _read_store_for_update(path)
            payload = asdict(stamped)
            payload.pop("pr_url", None)
            store["consults"][stamped.pr_url] = payload
            _write_store_unlocked(path, store)
    except OSError as exc:
        logger.error("pre-escalation: could not save the consult on %s in %s: %s", stamped.pr_url, path, exc)
        return replace(stamped, verdict="escalate_human")
    return stamped


def read_tracked_pr(output_dir: str | Path | None, pr_url: str) -> dict[str, Any] | None:
    """Read one PR's entry from ``<output_dir>/pack_loop/prs.json`` without importing ``pack_loop``."""
    if output_dir is None or not pr_url:
        return None
    prs_path = Path(output_dir) / pr_lease.REPORT_DIR / PRS_FILE
    if not prs_path.exists():
        return None
    try:
        loaded = json.loads(read_text_lenient(prs_path))
    except (OSError, ValueError) as exc:
        logger.debug("pre-escalation: could not read %s: %s", prs_path, exc)
        return None
    if not isinstance(loaded, Mapping):
        return None
    entry = loaded.get(pr_url)
    return dict(entry) if isinstance(entry, Mapping) else None


def mark_pr_closed_in_store(output_dir: str | Path, pr_url: str) -> bool:
    """Mark *pr_url* ``state = "closed"`` in ``<output_dir>/pack_loop/prs.json`` under lock if tracked."""
    if not pr_url:
        return False
    prs_path = Path(output_dir) / pr_lease.REPORT_DIR / PRS_FILE
    if not prs_path.exists():
        return False
    try:
        with pr_lease.locked(prs_path):
            loaded = json.loads(read_text_lenient(prs_path))
            if not isinstance(loaded, dict):
                return False
            entry = loaded.get(pr_url)
            if not isinstance(entry, dict):
                return False
            entry["state"] = "closed"
            atomic_write_text(prs_path, json.dumps(loaded, indent=1, sort_keys=True))
            return True
    except (OSError, ValueError) as exc:
        logger.warning("pre-escalation: could not mark %s closed in %s: %s", pr_url, prs_path, exc)
        return False


def has_retry_grant(output_dir: str | Path | None, pr_url: str) -> bool:
    """Whether *pr_url* was granted 1 final in-family bonus retry by Option B senior counsel."""
    consult = get_consult(output_dir, pr_url)
    return consult is not None and consult.verdict == "retry_in_family"


# ── Option A: Abandon & Re-Queue One Tier Up ─────────────────────────────────

def _opened_outside_the_loop(output_dir: str | Path, pr_url: str) -> bool:
    """Whether an interactive agent opened *pr_url*: the scanner adopted it (``source: registered``), or it is
    registered (``prs_opened.jsonl``) and the loop has no record of its own. The loop's PRs may be registered too."""
    if tracked := read_tracked_pr(output_dir, pr_url):
        return tracked.get("source") == "registered"
    from auditor import merge_poll, opened_pr_log

    m = re.fullmatch(r"https://github\.com/([^/]+/([^/]+))/pull/(\d+)", pr_url)
    if not m:  # nobody can say whose it is, so it isn't closed
        return True
    try:
        repos = {m[2], *(name for name, slug in merge_poll.list_poll_targets() if slug == m[1])}
    except (OSError, ValueError, yaml.YAMLError) as exc:  # nobody can say whose it is, so it isn't closed
        logger.warning("pre-escalation: the mirrors config can't be read, so %s is not closed: %s", pr_url, exc)
        return True
    return any(r["pr"] == int(m[3]) and r["repo"] in repos for r in opened_pr_log.records(output_dir))


def can_tier_up(
    output_dir: str | Path,
    *,
    pr_url: str,
    author: str,
    model: str,
    pack_ids: Sequence[str],
    labels: Iterable[str] = (),
    held: Mapping[str, str] | None = None,
    relands: bool = False,
    routing_cfg: Any = None,
) -> tuple[bool, str]:
    """Whether this PR is eligible for Option A (close PR + re-queue pack(s) at ``HIGH`` tier)."""
    from auditor import agent_pack

    cleaned_packs = [str(pid).strip() for pid in pack_ids if str(pid).strip()]
    if not cleaned_packs:
        return False, "PR names no packs to re-queue"
    if not is_hosted_agent(author):
        return False, f"author {author or 'unknown'!r} is not a hosted agent"
    if _opened_outside_the_loop(output_dir, pr_url):
        return False, "an interactive agent opened the PR, so it is not the loop's to close"
    if missing := [pid for pid in cleaned_packs if agent_pack.load_pack(output_dir, pid) is None]:
        return False, f"no such pack(s) to re-queue: {', '.join(missing)}"
    if is_frontier_agent(author, routing_cfg) or is_frontier_agent(model, routing_cfg):
        return False, f"{author or model} is already a frontier model"
    if relands:
        return False, "PR re-lands reverted work"
    if held:
        return False, f"PR has sensitive hold(s): {', '.join(sorted(held))}"
    have = {str(lb).strip().lower() for lb in labels if str(lb).strip()}
    if blocking := sorted(have & (pr_labels.TOUCHES | {pr_labels.HUMAN_ONLY})):
        return False, f"PR carries sensitive/human label(s): {', '.join(blocking)}"
    try:  # before the PR is closed: a pack goes one tier up once, and only the store says whether it has
        _read_store_strict(_store_path(output_dir))
    except (OSError, ValueError) as exc:
        return False, f"the escalation record can't be read, so the pack(s) may have been escalated already: {exc}"
    already = [pid for pid in cleaned_packs if is_pack_escalated(output_dir, pid)]
    if already:
        return False, f"pack(s) already escalated once: {', '.join(already)}"
    return True, ""


def tier_up_comment(
    *,
    author: str,
    model: str,
    pack_ids: Sequence[str],
    reason: str,
    pr_url: str,
) -> str:
    """Build a secret-screened explanation comment posted when Option A closes a lower-tier PR."""
    packs_md = ", ".join(f"`{pid}`" for pid in pack_ids)
    who = author or model or "lower-tier agent"
    body = (
        f"**Pre-escalation tier-up** (closing PR without `needs-human`): `{who}` exhausted retries "
        f"({reason}).\n\n"
        f"Once it is closed, the loop sets {packs_md} back to `open` with minimum routing tier `HIGH`, so a frontier "
        "model starts fresh on a later pass. Sunk spend on this closed PR remains attributed to the original agent."
    )
    return secret_screen.redact(body, where=f"pre-escalation tier-up comment {pr_url}")


def _reset_pack_open(output_dir: str | Path, pack_id: str, note: str) -> None:
    """Reset *pack_id* back to ``open`` locally. A failure is logged; the caller checks the status (``not_requeued``)."""
    from auditor import agent_pack

    try:
        agent_pack.update_pack_status(
            output_dir,
            pack_id,
            "open",
            note=note,
            repair_updates={"draft_pr_url": ""},
        )
    except (OSError, ValueError, agent_pack.PackStatusConflict) as exc:
        logger.warning("pre-escalation: could not reset local pack %s to open: %s", pack_id, exc)


def execute_tier_up(
    output_dir: str | Path,
    *,
    pr_url: str,
    author: str,
    model: str,
    pack_ids: Sequence[str],
    reason: str,
    close_pr_fn: Callable[[str], bool],
) -> list[PackEscalation] | None:
    """Close the PR via *close_pr_fn*, then record ``HIGH`` tier escalations and reset local packs to ``open``.

    Returns ``None`` (without mutating state) if *close_pr_fn* fails to close the PR on GitHub. A pack whose escalation
    can't be saved is set back to ``open`` all the same, since its PR is gone, and is left out of the list.
    """
    cleaned_packs = [str(pid).strip() for pid in pack_ids if str(pid).strip()]
    if not cleaned_packs:
        return None
    body = tier_up_comment(author=author, model=model, pack_ids=cleaned_packs, reason=reason, pr_url=pr_url)
    if not close_pr_fn(body):
        logger.warning("pre-escalation: Option A could not close %s; falling back", pr_url)
        return None
    mark_pr_closed_in_store(output_dir, pr_url)
    escalated_at = utc_now_iso()
    note = f"Escalated to HIGH tier after {author or model} exhausted retries on {pr_url}"
    recorded: list[PackEscalation] = []
    for pid in cleaned_packs:
        try:
            recorded.append(record_pack_escalation(
                output_dir,
                PackEscalation(
                    pack_id=pid,
                    escalated_from_agent=author,
                    escalated_from_model=model,
                    closed_pr_url=pr_url,
                    reason=reason[:300],
                    min_severity="HIGH",
                    escalated_at=escalated_at,
                ),
            ))
        except OSError as exc:
            logger.error("pre-escalation: %s goes back to open without its HIGH tier, which could not be saved: %s",
                         pid, exc)
        _reset_pack_open(output_dir, pid, note)
    return recorded


# ── Option B: Read-Only Senior Diagnosis + 1 Final In-Family Retry ───────────

def pinned_senior_model(routing_cfg: Any = None) -> tuple[str, str]:
    """Resolve ``(model, effort)`` from ``config/routing.yaml`` ``pinned.chancellor`` (default Opus 5.6)."""
    cfg_pinned = getattr(routing_cfg, "pinned", None) if routing_cfg is not None and not isinstance(routing_cfg, Mapping) else None
    if isinstance(cfg_pinned, Mapping):
        pin = cfg_pinned.get("chancellor")
        if model := str(_field(pin, "model") or "").strip():
            return model, str(_field(pin, "effort") or DEFAULT_SENIOR_EFFORT).strip()
        return DEFAULT_SENIOR_MODEL, DEFAULT_SENIOR_EFFORT
    raw = _read_raw_routing_mapping(routing_cfg)
    if isinstance(raw, Mapping) and isinstance(raw.get("pinned"), Mapping):
        pin_raw = raw["pinned"].get("chancellor")
        if isinstance(pin_raw, Mapping) and str(pin_raw.get("model") or "").strip():
            return (
                str(pin_raw["model"]).strip(),
                str(pin_raw.get("effort") or DEFAULT_SENIOR_EFFORT).strip(),
            )
    return DEFAULT_SENIOR_MODEL, DEFAULT_SENIOR_EFFORT


def build_senior_prompt(
    *,
    pr_url: str,
    state: str,
    reason: str,
    pack_ids: Sequence[str],
    diff_excerpt: str = "",
    failure_detail: str = "",
) -> str:
    """Build a strict read-only diagnostic prompt with fenced untrusted PR diff and failure excerpts."""
    packs_str = ", ".join(pack_ids) if pack_ids else "(none)"
    untrusted_sections: list[str] = []
    if diff_excerpt.strip():
        untrusted_sections.append("=== PR DIFF EXCERPT ===\n" + diff_excerpt[:MAX_DIFF_CHARS])
    if failure_detail.strip():
        untrusted_sections.append("=== FAILURE DETAILS ===\n" + failure_detail[:MAX_DETAIL_CHARS])
    fenced = untrusted.block("\n\n".join(untrusted_sections) or "(no diff or failure details available)")
    return (
        "You are performing a strict READ-ONLY senior engineering diagnosis on an automated pull request "
        "that has exhausted its normal fix retries and is about to be escalated to `needs-human`.\n\n"
        f"- PR: {pr_url}\n"
        f"- Blocked state: {state}\n"
        f"- Escalation trigger: {reason}\n"
        f"- Pack ID(s): {packs_str}\n\n"
        "Decide whether ONE final in-family retry by the PR's author agent is very likely to succeed with a "
        "concrete technical hint (`retry_in_family`), OR whether the issue requires human judgment/access "
        "(`escalate_human`, e.g., missing secrets/credentials, external infra outage, ambiguous product decision, "
        "harness/policy change, or fundamental architectural mismatch).\n\n"
        "Output format contract:\n"
        "- Respond with ONLY a single ```json fenced code block containing one JSON object, with NO extra prose "
        "before or after it.\n"
        "- Required keys: `verdict`, `diagnosis`, `fix_hint`.\n"
        '- `verdict` MUST be exactly `"retry_in_family"` or `"escalate_human"`.\n'
        "- `diagnosis` MUST be a concise non-empty string (1-3 sentences describing the root cause).\n"
        '- `fix_hint` MUST be concrete in-family fix steps when `verdict` is `"retry_in_family"`, '
        'or `""` when `"escalate_human"`.\n\n'
        "```json\n"
        "{\n"
        '  "verdict": "retry_in_family",\n'
        '  "diagnosis": "<concise root cause in 1-3 sentences>",\n'
        '  "fix_hint": "<concrete in-family fix steps, or empty string>"\n'
        "}\n"
        "```\n\n"
        f"{untrusted.NOTE}\n\n"
        f"{fenced}\n"
    )


def _extract_json_mapping(text: str) -> Mapping[str, Any] | None:
    """Extract a JSON object from bare JSON, fenced blocks, or surrounding prose via ``raw_decode``.

    Prefers an object containing the ``"verdict"`` key when multiple JSON objects appear.
    """
    cleaned = _THINK_RE.sub("", text).strip()
    if not cleaned:
        return None

    # 1. Pure JSON object.
    try:
        direct = json.loads(cleaned)
    except ValueError:
        direct = None
    if isinstance(direct, Mapping):
        return direct

    # 2. Markdown fenced code blocks (prefer a block whose JSON object contains "verdict").
    fallback_mapping: Mapping[str, Any] | None = None
    for match in _FENCE_RE.finditer(cleaned):
        candidate = match.group(1).strip()
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, Mapping):
            if "verdict" in parsed:
                return parsed
            if fallback_mapping is None:
                fallback_mapping = parsed

    # 3. Balanced JSON object embedded inside surrounding prose via JSONDecoder.raw_decode.
    decoder = json.JSONDecoder()
    pos = 0
    while (idx := cleaned.find("{", pos)) != -1:
        try:
            parsed, _end = decoder.raw_decode(cleaned, idx)
        except ValueError:
            pos = idx + 1
            continue
        if isinstance(parsed, Mapping):
            if "verdict" in parsed:
                return parsed
            if fallback_mapping is None:
                fallback_mapping = parsed
        pos = idx + 1

    return fallback_mapping


def _normalize_fix_hint(raw_hint: Any) -> str:
    """Normalize ``fix_hint`` from string, null, list, or scalar into a bounded string."""
    if raw_hint is None:
        return ""
    if isinstance(raw_hint, str):
        return raw_hint.strip()[:1500]
    if isinstance(raw_hint, Sequence) and not isinstance(raw_hint, (bytes, bytearray)):
        parts = [str(item).strip() for item in raw_hint if item is not None and str(item).strip()]
        return "\n".join(parts)[:1500]
    return str(raw_hint).strip()[:1500]


def _parse_failure_reason(raw: Any) -> str:
    """Describe why *raw* failed :func:`parse_senior_response` without leaking response text."""
    if raw is None:
        return "empty (None)"
    if isinstance(raw, Mapping):
        obj: Mapping[str, Any] | None = raw
        meta = f"mapping keys={sorted(str(k) for k in raw)[:8]}"
    elif isinstance(raw, str):
        meta = f"str len={len(raw)}"
        if not raw.strip():
            return f"empty string ({meta})"
        obj = _extract_json_mapping(raw)
        if obj is None:
            return f"no balanced JSON object found ({meta})"
    else:
        return f"unsupported type {type(raw).__name__}"
    if obj is None:
        return f"no balanced JSON object found ({meta})"
    raw_verdict = obj.get("verdict")
    verdict_str = raw_verdict.strip().lower() if isinstance(raw_verdict, str) else ""
    if verdict_str not in ("retry_in_family", "escalate_human"):
        return f"missing or invalid verdict ({meta})"
    raw_diag = obj.get("diagnosis")
    if not isinstance(raw_diag, str) or not raw_diag.strip():
        return f"missing or non-string diagnosis ({meta})"
    return f"malformed response ({meta})"


def parse_senior_response(raw: Any) -> tuple[SeniorVerdict, str, str] | None:
    """Parse ``(verdict, diagnosis, fix_hint)`` from a dict or JSON string; ``None`` when malformed."""
    obj: Mapping[str, Any] | None = None
    if isinstance(raw, Mapping):
        obj = raw
    elif isinstance(raw, str):
        obj = _extract_json_mapping(raw)
    if not isinstance(obj, Mapping):
        return None
    raw_verdict = obj.get("verdict")
    if not isinstance(raw_verdict, str):
        return None
    verdict_norm = raw_verdict.strip().lower()
    if verdict_norm not in ("retry_in_family", "escalate_human"):
        return None
    verdict: SeniorVerdict = "retry_in_family" if verdict_norm == "retry_in_family" else "escalate_human"
    raw_diag = obj.get("diagnosis")
    if not isinstance(raw_diag, str):
        return None
    diagnosis = raw_diag.strip()[:1000]
    if not diagnosis:
        return None
    fix_hint = _normalize_fix_hint(obj.get("fix_hint")) if verdict == "retry_in_family" else ""
    return verdict, diagnosis, fix_hint


def _call_live_senior_llm(
    model: str,
    prompt: str,
    *,
    effort: str = "",
    pr_url: str = "",
    pack_id: str = "",
) -> tuple[str, float] | None:
    """Call pinned Anthropic senior model via :func:`auditor.llm_client.anthropic_create`, degrading cleanly to None."""
    if os.getenv("PYTEST_CURRENT_TEST") and not os.getenv("AI_AUDIT_ALLOW_LIVE_SENIOR_LLM"):
        return None
    if not os.getenv("ANTHROPIC_API_KEY", "").strip():
        return None
    try:
        from auditor.llm_client import anthropic_create

        note_target = pack_id or pr_url
        note = f"senior-consult:{note_target} ({pr_url})" if pr_url and pack_id else f"senior-consult:{note_target}"
        params: dict[str, Any] = {
            "max_tokens": SENIOR_MAX_TOKENS,
            "messages": [{"role": "user", "content": prompt}],
        }
        if effort:
            params["output_config"] = {"effort": effort}
        msg, usd = anthropic_create(SENIOR_SPEND_LANE, model, note=note, **params)
        text = "".join(
            getattr(block, "text", "")
            for block in (getattr(msg, "content", None) or ())
            if getattr(block, "type", None) == "text"
        )
        return text, float(usd)
    except Exception as exc:
        logger.warning("pre-escalation: senior LLM consult failed for %s: %s", pr_url, exc, exc_info=True)
        return None


def format_senior_counsel_comment(consult: SeniorConsult) -> str:
    """Render a secret-screened PR comment with the senior diagnosis and optional in-family fix hint."""
    lines = [
        SENIOR_COUNSEL_MARKER,
        f"**Senior pre-escalation diagnosis** (`{consult.model or DEFAULT_SENIOR_MODEL}`, verdict: `{consult.verdict}`):",
        "",
        f"**Root cause:** {consult.diagnosis}",
    ]
    if consult.verdict == "retry_in_family" and consult.fix_hint:
        lines.extend([
            "",
            f"**In-family retry guidance (1 final attempt granted):** {consult.fix_hint}",
        ])
    return secret_screen.redact("\n".join(lines), where=f"senior counsel comment {consult.pr_url}")


def consult_senior(
    output_dir: str | Path,
    *,
    pr_url: str,
    head: str,
    state: str,
    reason: str,
    pack_ids: Sequence[str],
    diff_excerpt: str = "",
    failure_detail: str = "",
    routing_cfg: Any = None,
    senior_llm_fn: SeniorLlmFn | None = None,
) -> SeniorConsult | None:
    """Run at most 1 read-only senior counsel call for *pr_url* and persist the result."""
    if not _claim_consult(output_dir, pr_url):
        return None
    recorded = False
    try:
        model, effort = pinned_senior_model(routing_cfg)
        prompt = build_senior_prompt(
            pr_url=pr_url,
            state=state,
            reason=reason,
            pack_ids=pack_ids,
            diff_excerpt=diff_excerpt,
            failure_detail=failure_detail,
        )
        cost_usd = 0.0
        raw_reply: Any = None
        if senior_llm_fn is not None:
            try:
                got = senior_llm_fn(model, prompt)
            except Exception as exc:
                logger.warning("pre-escalation: injected senior_llm_fn failed for %s: %s", pr_url, exc, exc_info=True)
                return None
            if isinstance(got, tuple) and len(got) == 2:
                raw_reply, cost_usd = got[0], float(got[1] or 0.0)
            else:
                raw_reply = got
        else:
            live = _call_live_senior_llm(
                model, prompt, effort=effort, pr_url=pr_url, pack_id=pack_ids[0] if pack_ids else ""
            )
            if live is None:
                return None
            raw_reply, cost_usd = live

        parsed = parse_senior_response(raw_reply)
        if parsed is None:
            logger.warning(
                "pre-escalation: senior response for %s could not be parsed: %s",
                pr_url,
                _parse_failure_reason(raw_reply),
            )
            return None
        verdict, diagnosis, fix_hint = parsed
        if state not in IN_FAMILY_RETRYABLE_STATES:
            verdict = "escalate_human"
            fix_hint = ""
        result = record_consult(
            output_dir,
            SeniorConsult(
                pr_url=pr_url,
                head=head,
                verdict=verdict,
                diagnosis=diagnosis,
                fix_hint=fix_hint,
                model=model,
                cost_usd=cost_usd,
                at=utc_now_iso(),
            ),
        )
        recorded = True
        return result
    finally:
        if not recorded:
            _release_consult_claim(output_dir, pr_url)


# ── Unified Option A + Option B gate ─────────────────────────────────────────

def _read_state(pr_state_fn: Callable[[], str]) -> str:
    """``open``, ``merged`` or ``closed`` as the forge says now; "" when it can't be read."""
    try:
        state = str(pr_state_fn() or "").lower()
    except Exception as exc:
        logger.warning("pre-escalation: could not read the PR's state: %s", exc, exc_info=True)
        return ""
    return state if state in ("open", "merged", "closed") else ""


def evaluate_pre_escalation(
    output_dir: str | Path,
    *,
    pr_url: str,
    head: str,
    state: str,
    reason: str,
    author: str,
    model: str,
    pack_ids: Sequence[str],
    labels: Iterable[str] = (),
    held: Mapping[str, str] | None = None,
    relands: bool = False,
    diff_excerpt: str = "",
    failure_detail: str = "",
    close_pr_fn: Callable[[str], bool] | None = None,
    pr_state_fn: Callable[[], str] | None = None,
    routing_cfg: Any = None,
    senior_llm_fn: SeniorLlmFn | None = None,
) -> PreEscalationDecision:
    """Evaluate Option A (tier-up) then Option B (senior counsel) before stamping ``needs-human``.

    Option A needs *pr_state_fn*, the PR's state on the forge: it acts only on a PR that is open just before, and
    touches no pack unless it is closed, not merged, just after. Closing a merged PR is no error on GitHub. A PR no
    longer open, or whose state can't be read, gets ``none``: the caller does nothing to it."""
    # Option A: Abandon & re-queue one tier up for eligible non-frontier hosted PRs.
    if state in TIER_UP_STATES and close_pr_fn is not None and pr_state_fn is not None:
        eligible, _why = can_tier_up(
            output_dir,
            pr_url=pr_url,
            author=author,
            model=model,
            pack_ids=pack_ids,
            labels=labels,
            held=held,
            relands=relands,
            routing_cfg=routing_cfg,
        )
        if eligible:
            after = before = _read_state(pr_state_fn)
            if before != "open":
                return PreEscalationDecision(
                    action="none", reason=f"no tier-up: the PR is {before or 'in a state GitHub did not tell'}")

            def close_and_check(body: str) -> bool:
                nonlocal after
                try:
                    said = close_pr_fn(body)
                except Exception as exc:
                    logger.warning("pre-escalation: closing %s raised: %s", pr_url, exc, exc_info=True)
                    said = False
                for n in range(STATE_READS):
                    if n:
                        time.sleep(STATE_WAIT_S)
                    after = _read_state(pr_state_fn)
                    if after in ("closed", "merged") or (after == "open" and not said):
                        break
                else:
                    after = ""  # the close went through and GitHub doesn't show it: nobody knows
                return after == "closed"

            escalations = execute_tier_up(
                output_dir,
                pr_url=pr_url,
                author=author,
                model=model,
                pack_ids=pack_ids,
                reason=reason,
                close_pr_fn=close_and_check,
            )
            if escalations is None and after != "open":
                return PreEscalationDecision(
                    action="none", reason=f"no tier-up: after the close the PR is {after or 'in a state GitHub did not tell'}")
            # None means the PR was not closed (close failed, or nothing to re-queue).
            # A list — even an empty one — means close_pr_fn already abandoned the PR.
            # Do not fall through to Option B: a retry comment would target that closed PR.
            if escalations is not None:
                recorded = tuple(escalations)
                detail = (
                    f"closed PR and escalated {len(recorded)} pack(s) to HIGH tier"
                    if recorded
                    else "closed PR for tier-up; no escalation records were written"
                )
                from auditor import agent_pack

                stuck = tuple(pid for pid in (str(p).strip() for p in pack_ids)
                              if pid and (agent_pack.load_pack(output_dir, pid) or {}).get("status") != "open")
                if stuck:
                    detail += f"; NOT set back to open: {', '.join(stuck)}"
                return PreEscalationDecision(
                    action="tier_up",
                    reason=detail,
                    escalations=recorded,
                    not_requeued=stuck,
                )

    # Option B cap: at most 1 senior consult per pr_url.
    existing = get_consult(output_dir, pr_url)
    if existing is not None:
        return PreEscalationDecision(
            action="escalate_human",
            reason="senior counsel already used for this PR",
            diagnosis=existing.diagnosis,
            fix_hint=existing.fix_hint,
            consult=existing,
        )

    # Option B: Read-only senior diagnosis (+1 final in-family retry if retry_in_family).
    consult = consult_senior(
        output_dir,
        pr_url=pr_url,
        head=head,
        state=state,
        reason=reason,
        pack_ids=pack_ids,
        diff_excerpt=diff_excerpt,
        failure_detail=failure_detail,
        routing_cfg=routing_cfg,
        senior_llm_fn=senior_llm_fn,
    )
    if consult is None:
        return PreEscalationDecision(action="escalate_human", reason="senior counsel unavailable")
    if consult.verdict == "retry_in_family" and state in IN_FAMILY_RETRYABLE_STATES:
        return PreEscalationDecision(
            action="retry_in_family",
            reason="senior counsel granted 1 final in-family retry",
            comment=format_senior_counsel_comment(consult),
            diagnosis=consult.diagnosis,
            fix_hint=consult.fix_hint,
            consult=consult,
        )
    return PreEscalationDecision(
        action="escalate_human",
        reason="senior counsel recommended human escalation",
        diagnosis=consult.diagnosis,
        fix_hint=consult.fix_hint,
        consult=consult,
    )
