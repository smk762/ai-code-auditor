"""Pack GC: close finding packs whose issue the scanners no longer report, as ``obsolete`` (#67).

Nothing else closes a finding pack except an agent or a person, so packs for issues fixed outside
the pack loop (a batch PR, a refactor, a deleted file) stay open forever and add noise to bundles,
the board and every trust metric. ``obsolete`` means "no longer reported". It is not a fix
(``resolved``) and not a decision (``wontfix``). A pack closed this way reopens when the issue is
found again (``agent_pack._carry_over_lifecycle``), and the trust metrics count those reopenings
as the GC's false-close rate.

Only ``open`` packs are considered by those rules. Claimed, in-progress and unverified packs have
someone on them or a fix in hand, so they are never touched.

``wontfix`` packs are a decision, and the decision is what keeps a re-reported false positive from
reopening, so they are kept unless the decision has nothing left to apply to. Those are closed as
``obsolete`` too, so a later report reopens them for a fresh look instead of staying suppressed:

==========================  ==================================================================
Rule                        Closes a wontfix pack when
==========================  ==================================================================
``keeper_closed``           It is a duplicate, and the pack it duplicates is resolved or obsolete.
``wontfix_file_gone``       (Not a duplicate.) As ``file_gone``.
``wontfix_code_changed``    (Not a duplicate, not ``ask``.) As ``code_changed``: the cited lines
                            are gone, and a scanned file has had a silent nightly scan since.
``wontfix_reason_changed``  (Not a duplicate, not ``ask``, not from a dropped scanner rule, not on an
                            excluded path.) **Reopens** the
                            pack as ``open``
                            instead: since the decision (first-parent: when it landed), and the note
                            isn't "duplicate of …", the code the reason rests on changed: lines the
                            note cites in another non-test file (``src/x.py:12-14``, ±2), or a code
                            name it mentions there (``check_value()``, ``Store.put``) on a changed
                            line or in a changed body. A change elsewhere in a cited file doesn't
                            count (#642), so a file cited with no lines or names ("controls.py
                            builds it") never reopens alone, and neither does a change to the
                            pack's own code (the scanner's job). The note keeps the old reason.
==========================  ==================================================================

A wontfix pack is never closed for not being rescanned or for age: with its code unchanged, the
detector may report it again, and the decision should still hold. A reason is rechecked when what
it rests on changes, not on a calendar.

======================  ======================================================================
Rule                    Closes an open finding pack when
======================  ======================================================================
``file_gone``           Its file is absent from the mirror's ``origin/dev`` (else ``HEAD``).
``not_rescanned``       (Nightly packs.) The last ``misses`` consecutive nightly scans of its repo
                        since it was last seen (``detected_at`` refreshes on every re-emit) don't
                        report it, and its cited lines (``cited_core``) are gone from the ref. While
                        they are still there, changed file or not, the silence is the model's
                        (#656): it needs ``unchanged_misses`` silent scans in a row. A pack whose
                        lines can't be checked (no snippet, unreadable file) closes at ``misses``
                        when its file changed, else at ``unchanged_misses``.
``vendored``            Its file is a vendored copy (#303, ``auditor/vendored.py``): pinned by a manifest
                        and unedited, or under ``vendor/`` or ``third_party/``. The scanner no longer
                        reads it; the finding belongs to the source repo. Wontfix packs stay.
``path_excluded``       Its file matches one of its repo's ``exclude`` globs (``config/ecosystem.yaml``,
                        :func:`repo_paths.excluded`; #655): test samples and guard or checker fixtures
                        that no scan, static pass or diff audit reads, so the pack could only wait for
                        ``not_rescanned`` or ``expired``. The reason names the glob. Wontfix packs stay.
``code_changed``        (Scan kinds.) The cited lines (the pack's line ±2, from its snippet) no longer
                        appear anywhere in the file at ``origin/dev``, so a move isn't a change. And,
                        for a file the nightly scanner covers, no nightly scan since the pack was last
                        seen reports it. For files it doesn't cover (docs, config), the change is
                        enough.
``expired``             (``TTL_KINDS``: diff_audit and invariants packs.) Open for more than
                        ``ttl_days`` since last seen. These are one-off reviews no scan re-detects (#657). Invariants
                        packs carry no file: TTL is the only rule that closes them, and only from ``open``.
                        The days a pack is blocked on something elsewhere, or waits for a person's
                        decision, don't count, and it gets the whole time again after (``blocked_packs.expiry_from``).
                        One only a person may work (``person_packs.person_only``) never expires.
                        Nor does the time a dead claim held it (:func:`release_clock`).
``rule_excluded``       (semgrep and bandit packs.) The scanner rule the pack records (``provenance``:
                        :func:`static_tools.recorded_rule`, never a rule id quoted in prose) is dropped
                        (:func:`static_tools.dropped_rules`): a semgrep rule in
                        ``config/semgrep_exclude.yaml``, or a bandit test in
                        ``static_tools.BANDIT_LEFT_OUT`` that the scans don't run. Cut as noise, it is
                        never run again, so the pack can only wait for ``not_rescanned`` or
                        ``expired``. The reason names the rule and why it was dropped.
======================  ======================================================================

A wontfix pack from a dropped rule is never reopened by ``wontfix_reason_changed``: its decision
stands, and the rule that produced it no longer runs. If a rule is run again, the next scan
that reports one of its findings re-emits the same pack, and ``agent_pack._carry_over_lifecycle``
reopens an ``obsolete`` pack on a re-report (noting ``gc (rule_excluded)``, which ``gc.reopen_rate``
counts as this rule's false closes).

A wontfix pack on an excluded path is never reopened by ``wontfix_reason_changed`` either: no scan reads the file,
so nothing would ever re-check it. A pack ``path_excluded`` closed comes back only if the glob is dropped and a scan
reports it again.

Packs filed by a person (``ask``) are only closed by ``file_gone``. A nightly scan not reporting
a diff_audit finding is never enough on its own, because it is a different detector that may
never have reported it.

Two safety holds apply. A repo whose latest scan reports nothing although the scan before it
didn't is skipped (likely a broken scan). A plan that would close more than half of a repo's open
packs, or of its wontfix packs, and more than ``HOLD_MIN``, is held unless ``force``.

A pack a person reopened (``person_close.reopened_at``) closes only on what came after that, until it is reported again:
scans are counted, and a TTL runs, from the reopening, and a file, its cited lines or a rule gone before it close nothing.

A wontfix pack a person closed (``governance.closed_by_person``) is never closed or reopened here: only a person ends it.
When ``wontfix_reason_changed`` would have reopened it, the change is kept on their close as evidence and they are asked
(:mod:`auditor.reconsider`); the report lists those under ``reconsider``.
"""
from __future__ import annotations

import ast
import builtins
import difflib
import json
import logging
import os
import re
import subprocess
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from argus_cortex.fs import safe_join
from argus_cortex.hashing import sha256_hex

from auditor import person_close, vendored
from auditor.finding_match import CORE_RADIUS, cited_core, squeeze
from auditor.fsutil import atomic_write_text
from auditor.repo_paths import excluded as path_matches
from auditor.repo_paths import mirror_paths, rel_path
from auditor.trust_metrics import (
    PackView,
    Scan,
    _parse_ts,
    _same_issue,
    load_packs,
    load_scans,
)

logger = logging.getLogger(__name__)

REPORT_NAME = "pack_gc.json"
MERGE_REPORT_NAME = "pack_gc_merge.json"  # the last one-repo pass after a merge audit (merge_hook.gc_after_merge)
HOLD_MIN = 10
HOLD_SHARE = 0.5
SCAN_KINDS = frozenset({"nightly"})          # re-detected by the nightly scan itself
# One-off reviews, never re-detected by a nightly scan: a diff's review; an invariants pack, whose producer was retired
# (#416) so nothing re-reports it (#657). A conductor security pack (a CVE) is left out on purpose: it never expires.
TTL_KINDS = frozenset({"diff_audit", "invariants"})
HUMAN_KINDS = frozenset({"ask"})             # filed by a person from chat: never expire
# Nightly scans in a row that must miss a pack whose file is unchanged (#656). Of 339 runs of misses that ended with
# the same finding reported again (2026-11-13..12-12), 58% were 3 or longer and 94% were 10 or shorter.
UNCHANGED_MISSES = 10


def enabled() -> bool:
    return os.getenv("AI_AUDIT_PACK_GC", "1").strip().lower() not in {"0", "false", "no", "off"}


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


@dataclass
class Closure:
    pack_id: str
    repo: str
    path: str
    title: str
    kind: str
    rule: str
    reason: str
    from_status: str = "open"
    to_status: str = "obsolete"  # "open" for a wontfix whose reason is to be rechecked


# ── mirror facts ─────────────────────────────────────────────────────────────

class Mirror:
    """Read-only facts about a repo's ``origin/dev`` (else ``HEAD``) in its local mirror.

    With *git_dir* and *ref*, the facts are read from that repository at that commit instead: the merge hook's
    pass reads the merge it just fetched into the validate cache, which the read-only mirror only gets at the
    nightly sync (#285)."""

    _files_failed = False  # ls-tree failed: the listing is unknown
    git_dir: Path | None = None  # set on an instance only to read another repository than the mirror's own

    def __init__(self, path: Path | None, *, git_dir: Path | None = None, ref: str = ""):
        self.path = path if path and (path / ".git").exists() else None
        self.git_dir = git_dir if self.path else None
        self.ref = ""
        self._files: set[str] | None = None
        self._text: dict[str, list[str] | None] = {}
        if self.path:
            for r in ((ref,) if ref else ("origin/dev", "HEAD")):
                if self._git("rev-parse", "--verify", "-q", f"{r}^{{commit}}").returncode == 0:
                    self.ref = r
                    break

    def _cmd(self, *args: str) -> list[str]:
        return ["git", *(["--git-dir", str(Path(self.git_dir).absolute())] if self.git_dir else []), *args]

    def _git(self, *args: str) -> subprocess.CompletedProcess[str]:
        # Decode leniently: a Latin-1 or binary blob must not raise out of ``lines()``.
        # A stalled mirror (timeout) or no git binary reads as a failed command, so every caller
        # takes its "can't read" branch instead of the GC run crashing.
        try:
            return subprocess.run(self._cmd(*args), cwd=self.path, capture_output=True, encoding="utf-8",
                                  errors="replace", timeout=60, check=False)
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("pack gc: git %s failed in %s: %s", args[0] if args else "", self.path, exc)
            return subprocess.CompletedProcess(["git", *args], 1, "", str(exc))

    @property
    def ok(self) -> bool:
        return bool(self.path and self.ref)

    def files(self) -> set[str] | None:
        """The paths on the ref; None when listing them failed (unknown, never "every file gone")."""
        if not self.ok:  # never run git in the process CWD or against the index
            return None  # unknown, not the empty listing of a repo with no files
        if self._files is None and not self._files_failed:
            # -z: without it, paths with non-ASCII bytes, quotes or newlines come back C-quoted
            r = self._git("ls-tree", "-r", "-z", "--name-only", self.ref)
            if r.returncode == 0:
                self._files = set(filter(None, r.stdout.split("\0")))
            else:
                self._files_failed = True
        return self._files

    def lines(self, path: str) -> list[str] | None:
        """The file's lines at the ref, or None when it can't be read."""
        if not self.ok:
            return None
        if path not in self._text:
            r = self._git("show", f"{self.ref}:{path}")
            self._text[path] = r.stdout.splitlines() if r.returncode == 0 else None
        return self._text[path]

    def blob(self, path: str) -> bytes | None:
        """The file's bytes at the ref, or None when it can't be read."""
        if not self.ok:
            return None
        try:
            r = subprocess.run(self._cmd("cat-file", "blob", f"{self.ref}:{path}"), cwd=self.path,
                               capture_output=True, timeout=60, check=False)
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("pack gc: git cat-file failed in %s: %s", self.path, exc)
            return None
        return r.stdout if r.returncode == 0 else None

    def vendored_why(self, path: str) -> str:
        """Why *path* is a vendored copy on the ref (#303), or "" when it is the repo's own code or the
        listing failed (unknown is never vendored)."""
        if not self.ok:
            return ""
        if not hasattr(self, "_vendoring"):
            files = self.files()
            self._vendoring = None if files is None else vendored.load(vendored.manifests_in(files), self.blob)
        return self._vendoring.why(path, self.blob) if self._vendoring is not None else ""

    def last_landed(self, path: str) -> datetime | None:
        """When *path* last changed on the ref's first-parent line: for a merged PR, the merge, not the
        commit's own (possibly older) date. None when unknown."""
        if not self.ok:
            return None
        r = self._git("--literal-pathspecs", "log", "-1", "--first-parent", "--format=%cI", self.ref, "--", path)
        try:
            return datetime.fromisoformat(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None
        except ValueError:
            return None

    def _commit_at(self, when: datetime) -> str:
        """The commit the ref's first-parent line was at, at *when*; "" when unknown."""
        if not self.ok:
            return ""
        cache: dict[datetime, str] = self.__dict__.setdefault("_rev_at", {})
        if when not in cache:
            r = self._git("rev-list", "-1", "--first-parent", f"--before={when.isoformat()}", self.ref)
            cache[when] = r.stdout.strip() if r.returncode == 0 else ""
        return cache[when]

    def files_at(self, when: datetime) -> set[str] | None:
        """The paths the ref's first-parent line had at *when*, or None when unknown."""
        if not (rev := self._commit_at(when)):
            return None
        cache: dict[str, set[str] | None] = self.__dict__.setdefault("_files_at", {})
        if rev not in cache:
            r = self._git("ls-tree", "-r", "-z", "--name-only", rev)
            cache[rev] = set(filter(None, r.stdout.split("\0"))) if r.returncode == 0 else None
        return cache[rev]

    def lines_at(self, path: str, when: datetime) -> list[str] | None:
        """The file's lines as the ref's first-parent line had them at *when* (what dev held then), or None when
        unknown: no commit that old, the file absent then, or git failing."""
        if not (rev := self._commit_at(when)):
            return None
        r = self._git("show", f"{rev}:{path}")
        return r.stdout.splitlines() if r.returncode == 0 else None

    def last_change(self, path: str) -> datetime | None:
        if not self.ok:
            return None
        # literal: a path holding ``*``, ``?``, ``[`` or a leading ``:`` is a file, not a glob or magic
        r = self._git("--literal-pathspecs", "log", "-1", "--format=%cI", self.ref, "--", path)
        try:
            return datetime.fromisoformat(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None
        except ValueError:
            return None


# ── planning ─────────────────────────────────────────────────────────────────

def code_still_there(core: list[str], current: list[str]) -> bool:
    """Whether *core* occurs as a contiguous run of non-blank lines anywhere in *current*."""
    cur = [t for t in (squeeze(x) for x in current) if t]
    n = len(core)
    return any(cur[i:i + n] == core for i in range(len(cur) - n + 1))


def nightly_covers(path: str, repo_root: str | Path | None = None, *, repo: str = "") -> bool:
    """Whether the nightly scanner reads this file at all (its silence about others means nothing).

    Pass *repo_root* (or *repo*) when *path* may be absolute so directories above the repo root
    (e.g. ``/srv/build/<repo>/...``) are not matched against ``IGNORE_DIRS``. A path outside
    *repo_root* with no *repo* name is not covered: those ancestors are not matched either.
    """
    from auditor.repo_scanner import IGNORE_DIRS, SOURCE_EXTENSIONS

    p = Path(path)
    if p.suffix not in SOURCE_EXTENSIONS:
        return False
    if repo_root:
        try:
            parts = p.relative_to(repo_root).parts
        except ValueError:
            # Outside the root. Without a repo name, absolute parts would match an ancestor
            # (``build``, ``venv``) against IGNORE_DIRS. Not covered, and not matched.
            if not repo:
                return False
            parts = Path(rel_path(repo, path)).parts
    elif repo:
        parts = Path(rel_path(repo, path)).parts
    else:
        parts = p.parts
    return not any(part in IGNORE_DIRS for part in parts)


def _reported(p: PackView, scan: Scan) -> bool:
    return any(f["path"] == p.path and _same_issue(p.title, p.line, f["title"], f["line"]) for f in scan.findings)


def _broken_latest_scan(seq: list[Scan]) -> bool:
    return len(seq) >= 2 and not seq[-1].findings and bool(seq[-2].findings)


def plan(packs: list[PackView], scans: list[Scan], mirrors: dict[str, Mirror], *, now: datetime,
         misses: int = 3, unchanged_misses: int = UNCHANGED_MISSES, ttl_days: int = 30, force: bool = False,
         repo: str = "", excluded: dict[str, str] | None = None,
         path_excludes: dict[str, tuple[str, ...]] | None = None,
         expiry_from: dict[str, datetime] | None = None) -> dict[str, Any]:
    """Which open finding packs to close and why, plus what was held back. Changes nothing. *excluded* maps each
    dropped scanner rule id to its reason (:func:`static_tools.dropped_rules`); None drops none. *path_excludes*
    maps a repo to its ``exclude`` globs (:func:`path_excludes`); None excludes no path. *expiry_from* maps a pack to the
    earliest its ``expired`` clock may start (``blocked_packs.expiry_from``): it only ever keeps a pack open longer."""
    excluded = excluded or {}
    path_excludes = path_excludes or {}
    scans_by_repo: dict[str, list[Scan]] = defaultdict(list)
    for s in scans:
        scans_by_repo[s.repo].append(s)
    status_of = {p.id: p.status for p in packs}
    considered: dict[tuple[str, str], int] = defaultdict(int)  # (repo, status) -> packs looked at
    closures: list[Closure] = []
    reconsider: list[Closure] = []  # closed by a person, and the code their reason cites has changed: they are asked
    skipped: dict[str, str] = {}
    for p in packs:
        if repo and p.repo != repo:
            continue
        if not (p.is_finding and (p.path or p.duplicate_of)) and not (p.kind in TTL_KINDS and p.status == "open"):
            continue  # a non-finding or pathless pack is considered only as an open TTL pack (invariants, #657), or
            # as a duplicate: that one closes with its keeper, whatever file it names
        if not (p.status == "open" and not p.duplicate_of) and p.status != "wontfix":
            continue
        considered[(p.repo, p.status)] += 1
        seq = scans_by_repo.get(p.repo, [])
        if _broken_latest_scan(seq):
            skipped[p.repo] = f"latest scan {seq[-1].run_id} reports nothing; the one before it didn't"
        m = mirrors.get(p.repo)
        seq = seq if p.repo not in skipped else []
        if p.status == "wontfix" and p.closed_by_person:
            considered[(p.repo, p.status)] -= 1  # a person's close is only theirs to end: no rule here applies to it
            if not p.duplicate_of and (why := _reason_changed(p, m)):
                reconsider.append(Closure(p.id, p.repo, p.path, p.title, p.kind, "wontfix_reason_changed", why, "wontfix",
                                          "wontfix"))
            continue
        if p.status == "wontfix":
            c = _judge_wontfix(p, seq, m, keeper_status=status_of.get(p.duplicate_of, ""), excluded=excluded,
                               globs=path_excludes.get(p.repo, ()))
        else:
            c = _judge(p, seq, m, now=now, misses=misses, unchanged_misses=unchanged_misses, ttl_days=ttl_days,
                       excluded=excluded, globs=path_excludes.get(p.repo, ()),
                       expiry_from=(expiry_from or {}).get(p.id))
        if c:
            closures.append(c)
    held: dict[str, str] = {}
    if not force:
        per_repo: dict[tuple[str, str], int] = defaultdict(int)
        for c in closures:
            per_repo[(c.repo, c.from_status)] += 1
        tripped = {(r, st) for (r, st), n in per_repo.items()
                   if n > HOLD_MIN and n > HOLD_SHARE * considered[(r, st)]}
        # Each status is held on its own count, and every tripped reason is reported.
        for r, st in sorted(tripped):
            msg = f"would close {per_repo[(r, st)]} of {considered[(r, st)]} {st} packs (> {HOLD_SHARE:.0%})"
            held[r] = f"{held[r]}; {msg}" if r in held else msg
        held = {r: f"{msg}; rerun with force" for r, msg in held.items()}
        closures = [c for c in closures if (c.repo, c.from_status) not in tripped]
    return {"closures": closures, "reconsider": reconsider, "held": held, "skipped": skipped,
            "open_considered": sum(n for (_, st), n in considered.items() if st == "open"),
            "wontfix_considered": sum(n for (_, st), n in considered.items() if st == "wontfix")}


EXPIRES_FROM = "expires_from"  # on a status entry; only the nightly release of dead claims writes it (release_stuck)


def release_clock(history: list[dict[str, Any]], seen: datetime | None) -> datetime | None:
    """When the ``expired`` clock of a pack freed from a dead claim started, or None. A release carries the start of the
    one before it, so releasing a pack again buys no time. One from before the finding was last seen has no say."""
    at = next((t for h in reversed(history) if (t := _parse_ts(h.get(EXPIRES_FROM)))), None)
    return at if at and seen and at > seen else None


def ttl_days() -> int:
    """The days an open pack of :data:`TTL_KINDS` has before it expires."""
    return _int_env("AI_AUDIT_PACK_GC_DIFF_TTL_DAYS", 30)


def expires_at(p: PackView, *, ttl_days: int, expiry_from: datetime | None = None) -> datetime | None:
    """When the ``expired`` rule may close *p*, or None for a pack age never closes. The one clock pack GC closes by and
    the triage list shows. *expiry_from* is the pack's entry in ``blocked_packs.expiry_from``."""
    seen = p.detected_at
    if p.kind not in TTL_KINDS or not seen or p.status != "open" or p.duplicate_of:  # plan() expires no other
        return None
    clocks = (seen, person_close.reopened_at(p.history), expiry_from, release_clock(p.history, seen))
    return max(t for t in clocks if t) + timedelta(days=ttl_days)


def _file_gone(p: PackView, files: set[str] | None) -> bool:
    """The pack's file is not on the ref. When its path can't be anchored to the repo root, a file on
    the ref that the path ends with may be the one it means, so the pack is kept (#171). A listing
    that failed (None) proves nothing."""
    if files is None or p.path in files:
        return False
    if p.path_anchored:
        return True
    parts = p.path.split("/")
    return not any("/".join(parts[i:]) in files for i in range(1, len(parts)))


def _code_changed(p: PackView, seq: list[Scan], m: Mirror | None, reopened: datetime | None = None) -> str:
    """Why the pack's cited lines count as changed away, or "" when they don't. Once a person *reopened* the pack only what
    came after that counts: a change to the file, or a scan of it."""
    seen = p.detected_at
    if not (m is not None and m.ok and seen and (core := cited_core(p.snippet, p.line))):
        return ""
    current = m.lines(p.path)
    if current is None or code_still_there(core, current):
        return ""
    if not nightly_covers(p.path, repo_root=m.path, repo=p.repo):
        if reopened and not ((changed := m.last_change(p.path)) and changed > reopened):
            return ""
        return f"the cited lines around L{p.line} are gone from {m.ref} (a file the nightly scan doesn't read)"
    later = [s for s in seq if s.at > max(seen, reopened or seen) and s.covers(p.path)]
    if later and not any(_reported(p, s) for s in later):
        return (f"the cited lines around L{p.line} are gone from {m.ref}, and "
                f"{len(later)} nightly scan(s) since {seen:%Y-%m-%d} don't report it")
    return ""


_FILE_TOKEN = r"((?:[\w.-]+/)*[\w-][\w.-]*\.(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|go|rs|sh|sql|toml|ya?ml|json))"
_CITED_FILE_RE = re.compile(r"(?<![\w/.:-])" + _FILE_TOKEN + r"\b(?!/)")
# A file with lines: ``x.py:12``, ``x.py:12-14``, ``x.py#L12-L14``, ``x.py ~L12``, ``x.py line 12``, ``x.py (lines 3-4)``.
_CITED_LINES_RE = re.compile(r"(?<![\w/.:-])" + _FILE_TOKEN
                             + r"(?::L?|#L|\s*\(?~?(?:L|lines?\s+))(\d+)(?:\s*[-\u2013]\s*L?(\d+))?\b")


_DUPLICATE_NOTE_RE = re.compile(r"\s*(?:re-found\s+)?duplicate\b", re.IGNORECASE)


_TEST_FILE_RE = re.compile(r"(?:^|/)(?:tests?|__tests__)/|(?:^|/)test_[^/]*$|[._](?:test|spec)\.\w+$")


def _resolve(tok: str, files: set[str]) -> str:
    """*tok* as a file on the ref: an exact path, or a bare or partial path exactly one file ends with; else ""."""
    if tok in files:
        return tok
    ends = [f for f in files if f.endswith("/" + tok)]
    return ends[0] if len(ends) == 1 else ""  # absent, or ambiguous: claim nothing


def cited_files(note: str, files: set[str], own: str) -> list[str]:
    """The repo files a decision's note names, resolved on the ref: an exact path, or a bare or partial path
    that exactly one file ends with. The pack's own file is left out (its own code is the scanner's to judge), and so
    are tests: they churn far more often than a reason resting on them breaks."""
    out: list[str] = []
    for tok in dict.fromkeys(_CITED_FILE_RE.findall(note or "")):
        hit = _resolve(tok, files)
        if hit and hit != own and hit not in out and not _TEST_FILE_RE.search(hit):
            out.append(hit)
    return out


def cited_lines(note: str, files: set[str]) -> dict[str, list[tuple[int, int]]]:
    """The line ranges a note cites, per resolved file (``controls.py:330-331`` -> ``{"app/controls.py": [(330,
    331)]}``)."""
    out: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for tok, lo, hi in _CITED_LINES_RE.findall(note or ""):
        if hit := _resolve(tok, files):
            a, b = int(lo), int(hi or lo)
            out[hit].append((min(a, b), max(a, b)))
    return dict(out)


_CODE_NAME_RE = re.compile(r"`([^`\n]+)`|([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)(\s*\()?")
_NOT_NAMES = frozenset(dir(builtins)) | {"self", "this"}
_NOT_CODE_SUFFIXES = frozenset({"md", "txt", "rst", "html", "dev", "com", "org", "io", "net"})  # docs and hosts


def note_names(note: str) -> set[str]:
    """The code names a note mentions: anything in backticks, dotted names (``Provenance._frame_and_art``), calls
    (``stream_folder(``), and snake_case, camelCase or CamelCase words, minus builtins (``ValueError``) and file
    names. Plain words never count: "the value is trusted" names nothing."""
    text = _CITED_FILE_RE.sub(" ", note or "")
    out: set[str] = set()
    for m in _CODE_NAME_RE.finditer(text):
        tick, word, call = m.groups()
        if tick is not None:
            # One dotted file name or host, backticked or not (`notes.txt`, `example.com`): a docs or host suffix
            # names no code. Only a tick with no space in it, since the filter below needs "_" or camelCase
            # otherwise, which no such suffix has.
            dotted = tick.strip().split(".")
            if " " not in tick.strip() and len(dotted) > 1 and dotted[-1].lower() in _NOT_CODE_SUFFIXES:
                continue
            out.update(t for t in re.findall(r"[A-Za-z_]\w*", tick) if len(t) >= 3 and (" " not in tick.strip()
                       or re.search(r"_|[a-z][A-Z]", t)))
            continue
        parts = word.split(".")
        if len(parts) > 1 and parts[-1].lower() in _NOT_CODE_SUFFIXES:
            continue
        for t in parts:
            if len(t) >= 3 and (len(parts) > 1 or call or "_" in t.strip("_") or t.startswith("_")
                                or re.search(r"[a-z][A-Z]", t)):
                out.add(t)
    return {t for t in out if t not in _NOT_NAMES and not t.isdigit()}


_DEF_RE = re.compile(r"^(\s*)(?:export\s+)?(?:default\s+)?(?:pub(?:\(\w+\))?\s+)?(?:async\s+)?"
                     r"(?:def|class|function|fn|func|interface|type|struct|enum|const|let|var|impl)\s+(\w+)")


def _python_ends(lines: list[str]) -> dict[int, int]:
    """The last line of each ``def`` and ``class`` in *lines* by its first (1-based), or {} when they aren't Python."""
    try:
        tree = ast.parse("\n".join(lines))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return {}
    return {n.lineno: n.end_lineno or n.lineno for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)}


def _name_spans(lines: list[str], names: set[str]) -> list[tuple[int, int, str]]:
    """Where each name is in *lines* (1-based, inclusive): every line it is on, and the whole body of a ``def`` /
    ``class`` / ``function`` … it defines (to the next line indented no deeper that isn't a closing bracket, or
    further where Python's parser says so: a string in the body can hold lines at the margin)."""
    spans: list[tuple[int, int, str]] = []
    ends: dict[int, int] | None = None  # parsed only once a definition is found
    for i, ln in enumerate(lines):
        for name in names & set(re.findall(r"\w+", ln)):
            spans.append((i + 1, i + 1, name))
            if (d := _DEF_RE.match(ln)) and d.group(2) == name:
                indent, j = len(d.group(1)), i + 1
                while j < len(lines):
                    t = lines[j]
                    if t.strip() and len(t) - len(t.lstrip()) <= indent and t.lstrip()[0] not in ")]}":
                        break
                    j += 1
                ends = _python_ends(lines) if ends is None else ends
                spans.append((i + 1, max(j, ends.get(i + 1, 0)), name))
    return spans


def changed_spans(old: list[str], new: list[str]) -> list[tuple[int, int]]:
    """The lines of *old* (1-based, inclusive) that *new* replaced or deleted; an insertion counts as touching the
    lines on either side of it."""
    out = []
    for tag, i1, i2, _j1, _j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag in ("replace", "delete"):
            out.append((i1 + 1, i2))
        elif tag == "insert":
            out.append((i1, i1 + 1))
    return out


def _touches(changed: list[tuple[int, int]], lo: int, hi: int) -> bool:
    return any(a <= hi and b >= lo for a, b in changed)


def _decision(p: PackView) -> tuple[str, datetime | None]:
    """The note and time of the latest move to wontfix, or the later time a person said to keep it closed."""
    for h in reversed(p.history):
        if h.get("status") == "wontfix":
            at = _parse_ts(h.get("at"))
            return str(h.get("note") or ""), max(at, p.kept_at) if at and p.kept_at else at
    return "", None


def _reason_changed(p: PackView, m: Mirror | None) -> str:
    """Why the decision's reason should be looked at again, or "" when nothing it rests on has changed (#642).

    It rests on the code the note cites in other files. Only a change there counts, never one elsewhere in a file:
    a change to a line range it cites (``x.py:12-14``, ±CORE_RADIUS) or to a line naming, or the body defining, a
    code name the note mentions (:func:`note_names`). A file cited without lines or names counts for nothing, so
    "controls.py builds it" alone never reopens, and a note that cites no other file never does. The pack's own
    code is the scanner's to judge: a re-detection merges into the pack. When a cited file's text, at the
    decision or now, can't be read, any change to it counts where the note cites lines or names a code name the file
    has (had, when it is gone). A cited file deleted since is one: it is resolved on the files at the decision."""
    note, at = _decision(p)
    if not (m is not None and m.ok and note and at) or _DUPLICATE_NOTE_RE.match(note):
        return ""  # "duplicate of <pack>" rests on that pack, not on the files it mentions
    files = m.files()
    if not files:
        return ""

    def landed(f: str) -> bool:
        return (t := m.last_landed(f)) is not None and t > at

    cited, lines, names, why = cited_files(note, files, p.path), cited_lines(note, files), note_names(note), []
    # A file deleted since the decision resolves only on the files the ref had then.
    if _CITED_FILE_RE.search(note) and (gone := (then := m.files_at(at) or set()) - files):
        cited += [f for f in cited_files(note, then, p.path) if f in gone]
        lines |= {f: spans for f, spans in cited_lines(note, then).items() if f in gone}
    for f in (f for f in cited if landed(f)):
        old, new = m.lines_at(f, at), m.lines(f)
        if old is None or new is None:
            # any change counts only where the note cites lines or names a code name the file has: a bare file
            # citation ("controls.py builds it") counts for nothing, readable or not
            if lines.get(f) or _name_spans(old if old is not None else new or [], names):
                what = ("deleted" if f not in files else
                        "its text at the decision is unreadable" if old is None else "its text now is unreadable")
                why.append(f"{f} ({what})")
            continue
        changed = changed_spans(old, new)
        hit = [f"{f}:{lo}" + (f"-{hi}" if hi != lo else "") for lo, hi in lines.get(f, [])
               if _touches(changed, lo - CORE_RADIUS, hi + CORE_RADIUS)]
        hit += sorted({f"{f} ({name})" for lo, hi, name in _name_spans(old, names) if _touches(changed, lo, hi)})
        why += hit[:3]
    if not why:
        return ""
    return (f"{', '.join(why[:5])} changed on {m.ref} since the wontfix of {at:%Y-%m-%d}; recheck the reason: "
            f"{note[:600]}")


def excluded_rule(p: PackView, excluded: dict[str, str]) -> str:
    """The dropped scanner rule *p*'s finding came from, as the pack records it, or ""."""
    from auditor.static_tools import recorded_rule

    rule = recorded_rule(p.source, p.finding_id, p.title)
    return rule if rule in excluded else ""


def excluded_glob(p: PackView, globs: tuple[str, ...]) -> str:
    """The repo ``exclude`` glob *p*'s file matches (#655), or "". A path that can't be anchored to the repo root
    matches nothing: it may still start with part of the checkout."""
    if not (globs and p.path and p.path_anchored):
        return ""
    return next((g for g in globs if path_matches(p.path, (g,))), "")


def path_excludes(path: str | Path | None = None) -> dict[str, tuple[str, ...]]:
    """Each enabled repo's ``exclude`` globs from the ecosystem config; {} when it can't be read (no path excluded,
    so nothing closes on a guess)."""
    from auditor.config import CONFIG_ERRORS, load_ecosystem_config

    try:
        cfg = load_ecosystem_config(path)
    except CONFIG_ERRORS as exc:  # an unreadable config excludes no path: GC closes nothing on it
        logger.warning("pack gc: no repo exclude globs (%s)", exc)
        return {}
    return {r.name: tuple(r.exclude) for r in cfg.repos if r.enabled and r.exclude}


def _judge_wontfix(p: PackView, seq: list[Scan], m: Mirror | None, *, keeper_status: str,
                   excluded: dict[str, str] | None = None, globs: tuple[str, ...] = ()) -> Closure | None:
    def close(rule: str, reason: str) -> Closure:
        return Closure(p.id, p.repo, p.path, p.title, p.kind, rule, reason, from_status="wontfix")

    if p.duplicate_of:
        if keeper_status in {"resolved", "obsolete"}:
            return close("keeper_closed", f"duplicate of {p.duplicate_of}, which is {keeper_status}")
        return None
    if m is not None and m.ok and _file_gone(p, m.files()):
        return close("wontfix_file_gone", f"{p.path} is not on {m.ref}")
    if p.kind in HUMAN_KINDS:
        return None
    if why := _code_changed(p, seq, m):
        return close("wontfix_code_changed", why)
    if excluded_rule(p, excluded or {}):
        return None  # the decision stands: the rule that produced the finding no longer runs
    if excluded_glob(p, globs):
        return None  # the decision stands: no scan reads the file (#655)
    if why := _reason_changed(p, m):
        c = close("wontfix_reason_changed", why)
        c.to_status = "open"
        return c
    return None


def _judge(p: PackView, seq: list[Scan], m: Mirror | None, *, now: datetime, misses: int,
           ttl_days: int, unchanged_misses: int = UNCHANGED_MISSES,
           excluded: dict[str, str] | None = None, globs: tuple[str, ...] = (),
           expiry_from: datetime | None = None) -> Closure | None:
    def close(rule: str, reason: str) -> Closure:
        return Closure(p.id, p.repo, p.path, p.title, p.kind, rule, reason)

    def expired() -> Closure | None:
        at = expires_at(p, ttl_days=ttl_days, expiry_from=expiry_from)
        if seen and at and now > at:
            return close("expired", f"open {(now - seen).days} days since last seen (TTL {ttl_days})")
        return None

    def newer(what: datetime | None) -> bool:
        """Whether *what* came after a person reopened the pack: what was so before, they knew."""
        return not (by_person and reopened) or (what is not None and what > reopened)

    seen, reopened = p.detected_at, person_close.reopened_at(p.history)
    by_person = bool(reopened and (seen is None or reopened > seen))  # and not reported since
    since_at = reopened if by_person else seen  # what may close it is counted from here
    if not p.path:  # no file to check (an invariants pack): only its TTL closes it
        return expired()
    if m is not None and m.ok and _file_gone(p, m.files()) and (not by_person or newer(m.last_change(p.path))):
        return close("file_gone", f"{p.path} is not on {m.ref}")
    if p.kind in HUMAN_KINDS:
        return None
    if by_person and (excluded_rule(p, excluded or {}) or excluded_glob(p, globs)
                      or (m is not None and p.path_anchored and m.vendored_why(p.path))):
        return expired()  # no scan looks for it, which they knew: the scans' silence is no news either
    if rule := excluded_rule(p, excluded or {}):
        from auditor.static_tools import dropped_note

        return close("rule_excluded", f"{dropped_note(p.source, rule)}, so no scan runs it again "
                     f"(its reason: {(excluded or {})[rule]})")
    # The scanner no longer reads a vendored copy (#303): its finding belongs to the source repo.
    if m is not None and p.path_anchored and (why := m.vendored_why(p.path)):
        return close("vendored", f"{p.path} is {why}")
    # The repo's exclude globs name files no scan reads (test samples, guard and checker fixtures; #655).
    if glob := excluded_glob(p, globs):
        return close("path_excluded", f"{p.path} matches {p.repo}'s exclude glob {glob!r} (config/ecosystem.yaml), "
                     "so no scan reads it again")
    # A scan that couldn't review the pack's file says nothing about it (#blind-scans).
    seq = [s for s in seq if s.covers(p.path)]
    later = [s for s in seq if since_at and s.at > since_at]
    if p.kind in SCAN_KINDS:
        def silent(n: int) -> bool:
            # n < 1 would make zero scans "enough"; seen None leaves nothing to count from.
            recent = later[-n:] if n >= 1 else []
            return bool(since_at) and n >= 1 and len(recent) >= n and not any(_reported(p, s) for s in recent)

        if since_at is None or not silent(misses):
            return None
        changed = m.last_change(p.path) if m is not None and m.ok else None
        file_changed = changed is not None and changed > since_at
        since = f"since {since_at:%Y-%m-%d}"
        # The silence is the model's, not the code's, while the cited lines are still there (#656), whatever else
        # changed in the file: close at once only when they are gone, else after unchanged_misses scans in a row.
        current = m.lines(p.path) if m is not None and m.ok else None
        core = cited_core(p.snippet, p.line)
        how = ("the file changed elsewhere" if file_changed else
               "file history unavailable" if changed is None else "the file is unchanged (detector drift)")
        if core and current is not None and m is not None:
            if not code_still_there(core, current):
                return close("not_rescanned", f"not reported by the last {misses} nightly scans {since}, and the "
                             f"cited lines around L{p.line} are gone from {m.ref}")
            how = f"the cited lines are still there; {how}"
        elif file_changed:  # nothing to check the lines by: the change is the best evidence there is
            return close("not_rescanned", f"not reported by the last {misses} nightly scans {since}; "
                         "the file changed since")
        n = max(misses, unchanged_misses)
        if silent(n):
            return close("not_rescanned", f"not reported by the last {n} nightly scans {since}; {how}")
        return None
    if why := _code_changed(p, seq, m, reopened if by_person else None):
        return close("code_changed", why)
    return expired()


# ── applying ─────────────────────────────────────────────────────────────────

def _landed_on_disk(output_dir: str | Path, pack_id: str, to_status: str) -> bool:
    """True when the pack's file already holds *to_status*: a ``write_pack`` that raised after replacing the
    YAML closed the pack anyway, so its index entry has to follow it."""
    from auditor.agent_pack import load_pack

    return str((load_pack(output_dir, pack_id) or {}).get("status") or "") == to_status


def apply(output_dir: str | Path, closures: list[Closure], *, public_base_url: str = "") -> int:
    """Set each pack to its closure's ``to_status`` (``obsolete``, or ``open`` to recheck a wontfix) with the
    reason in its history and ``governance.gc``. A pack whose status moved off the one it was planned from is
    left alone."""
    from auditor.agent_pack import (
        AgentCodingPack,
        load_pack,
        pack_lock,
        refresh_pack_rag,
        upsert_index_entries,
        write_pack,
    )

    now = datetime.now(UTC).isoformat()
    closed: list[AgentCodingPack] = []
    # Check and write under the pack lock: an agent's claim landing between "it is open" and the
    # write would otherwise be overwritten with obsolete (CLAUDE.md: GC never closes a claimed pack).
    try:
        with pack_lock(output_dir):
            try:
                for c in closures:
                    data = load_pack(output_dir, c.pack_id)
                    if data is None:
                        continue
                    pack = AgentCodingPack.from_dict(data, fallback_id=c.pack_id)
                    if pack.status != c.from_status or pack.person_closed():  # changed since planning
                        continue
                    pack.apply_status(c.to_status, f"gc ({c.rule}): {c.reason}"[:2000])
                    pack.governance["gc"] = {"rule": c.rule, "reason": c.reason, "at": now, "from": c.from_status,
                                             "to": c.to_status}
                    try:
                        write_pack(pack, output_dir, preserve_status=False)
                    except Exception:
                        if _landed_on_disk(output_dir, c.pack_id, c.to_status):
                            closed.append(pack)
                        raise
                    closed.append(pack)
            finally:
                # Packs already written closed reach the index even when a later write raises: the
                # next run skips them (they aren't open), so nothing else would ever repair it.
                upsert_index_entries(output_dir, closed, public_base_url=public_base_url)
    finally:
        # The packs already closed leave the RAG collection even when a later write raises, for the same reason as
        # the index. Network calls, outside the lock; refresh_pack_rag never raises, so it hides no error.
        for pack in closed:
            refresh_pack_rag(output_dir, pack.to_dict())
    return len(closed)


def _load_repo_packs(output_dir: Path, repo: str) -> list[PackView]:
    """The packs :func:`plan` reads for one repo's pass: its open and wontfix packs and the packs they duplicate, in
    file-name order as :func:`load_packs` gives them. INDEX.json only picks the files; status, repo and duplicate_of
    come from the parsed pack. Every pack is loaded instead when the index is missing or unreadable, or lists a
    different number of packs than there are files. That count doesn't catch an entry with a stale status: one that
    hides an open or wontfix pack delays its closure to the nightly pass, which reads every file, and one that names
    a pack since closed only costs a parse."""
    from auditor.agent_pack import index_path, packs_dir

    def load(entry: dict[str, Any]) -> tuple[Path, list[PackView]]:
        path = safe_join(output_dir, entry["path"], label="INDEX.json path")
        return path, load_packs(output_dir, [path])

    def own(entry: dict[str, Any]) -> bool:
        return entry["repo"] == repo and entry["status"] in {"open", "wontfix"}

    try:
        entries = json.loads(index_path(output_dir).read_text(encoding="utf-8"))["packs"]
        files = sum(1 for _ in packs_dir(output_dir).glob("*.yaml"))
        if len(entries) != files:
            raise ValueError(f"it lists {len(entries)} packs and there are {files} files")
        views = dict(load(e) for e in entries if own(e))
        keepers = {p.duplicate_of for found in views.values() for p in found if p.duplicate_of}
        views |= dict(load(e) for e in entries if e["id"] in keepers and not own(e))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("pack gc: loading every pack for %s, INDEX.json can't pick them (%s: %s)",
                       repo, type(exc).__name__, exc)
        return load_packs(output_dir)
    return [p for path in sorted(views) for p in views[path]]


def run(output_dir: str | Path | None = None, *, dry_run: bool = False, force: bool = False, repo: str = "",
        session=None, mirrors_path: str | Path | None = None, now: datetime | None = None,
        public_base_url: str = "", report_name: str = REPORT_NAME,
        mirror_overrides: dict[str, Mirror] | None = None) -> dict[str, Any]:
    """Plan (and unless *dry_run*, apply) a GC pass; writes *report_name* (``pack_gc.json``, the nightly pass's).
    *mirror_overrides* replaces a repo's mirror (the merge hook's fetched merge). With *repo*, only the packs that
    repo's plan reads are loaded (:func:`_load_repo_packs`)."""
    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    now = now or datetime.now(UTC)
    packs = _load_repo_packs(out, repo) if repo else load_packs(out)
    if session is None:
        from auditor import ui

        with ui._db_session() as s:
            scans = load_scans(s)
    else:
        scans = load_scans(session)
    mirrors = {name: Mirror(path) for name, path in mirror_paths(mirrors_path).items()} | (mirror_overrides or {})
    misses = _int_env("AI_AUDIT_PACK_GC_MISSES", 3)
    unchanged_misses = _int_env("AI_AUDIT_PACK_GC_UNCHANGED_MISSES", UNCHANGED_MISSES)
    ttl = ttl_days()
    from auditor import agent_pack, blocked_packs, reconsider
    from auditor.static_tools import dropped_rules

    for v in packs:
        if v.closed_by_person:
            v.kept_at = reconsider.kept_at(out, v.id)
    p = plan(packs, scans, mirrors, now=now, misses=misses, unchanged_misses=unchanged_misses, ttl_days=ttl,
             force=force, repo=repo,
             excluded=dropped_rules(), path_excludes=path_excludes(),
             expiry_from=blocked_packs.expiry_from(out, now=now))
    closed = 0 if dry_run else apply(out, p["closures"], public_base_url=public_base_url)
    kept = {v.id: v.kept_at for v in packs}
    for c in [] if dry_run else p["reconsider"]:
        why = c.reason.split("; recheck the reason")[0]
        # what changed, and since which answer: another change to the same lines after a "keep it closed" is new
        key = sha256_hex(f"{why.split(' changed on ')[0]} {kept.get(c.pack_id) or ''}".encode())[:12]
        agent_pack.note_evidence(out, c.pack_id, "recheck", key, why, public_base_url=public_base_url)
    by_rule: dict[str, int] = defaultdict(int)
    by_repo: dict[str, int] = defaultdict(int)
    for c in p["closures"]:
        by_rule[c.rule] += 1
        by_repo[c.repo] += 1
    report = {
        "at": now.isoformat(), "dry_run": dry_run, "force": force, "misses": misses,
        "unchanged_misses": unchanged_misses, "ttl_days": ttl,
        "open_considered": p["open_considered"], "wontfix_considered": p["wontfix_considered"],
        "planned": len(p["closures"]), "closed": closed,
        "reopen_planned": sum(c.to_status == "open" for c in p["closures"]),
        "reconsider": [asdict(c) for c in p["reconsider"]],
        "by_rule": dict(by_rule), "by_repo": dict(sorted(by_repo.items())),
        "held": p["held"], "skipped": p["skipped"],
        "closures": [asdict(c) for c in p["closures"]],
    }
    if not dry_run:
        # report_name is a caller argument: refuse a name that leaves the output dir
        atomic_write_text(safe_join(out, report_name, label="report name"), json.dumps(report, indent=1))
    return report


def after_merge(output_dir: str | Path, repo: str, *, mirror: Path, git_dir: Path | None, sha: str) -> dict[str, Any]:
    """GC for *repo* once its merge is audited (``merge_hook.run_merge_refresh``'s ``after_audit``): a pack the merge
    fixed by the way (its cited lines or file gone from dev) closes now, not at the next nightly GC. It reads the
    merged commit *sha* in *git_dir* (the validate cache the merge was fetched into; the read-only mirror only gets
    it at the nightly sync, #285). The nightly pass's rules and holds; its report in ``pack_gc_merge.json``; never
    raises, and ``AI_AUDIT_PACK_GC=0`` turns both off."""
    if git_dir is None or not sha:  # nothing fetched to read: the nightly pass sees it after the sync
        return {"skipped": "no fetched merge to read"}
    return run_quietly(output_dir, repo=repo, report_name=MERGE_REPORT_NAME,
                       mirror_overrides={repo: Mirror(mirror, git_dir=git_dir, ref=sha)})


def run_quietly(output_dir: str | Path | None = None, **kw: Any) -> dict[str, Any]:
    """Pipeline tail: never fail the caller over housekeeping."""
    if not enabled():
        return {"skipped": "AI_AUDIT_PACK_GC=0"}
    try:
        from conductor.publish import public_base_url

        r = run(output_dir, public_base_url=public_base_url(), **kw)
        return {k: r[k] for k in ("planned", "closed", "by_rule", "held", "skipped")}
    except Exception as exc:  # pipeline tail: never fail the caller over housekeeping
        logger.warning("pack gc failed: %s", exc, exc_info=True)
        return {"error": str(exc)[:300]}


# ── architecture packs ───────────────────────────────────────────────────────

ARCH_REPORT_NAME = "pack_gc_architecture.json"


def plan_architecture(entries: list[dict[str, Any]], reported: list[Any], scanned_repos: set[str], *,
                      unread_repos: set[str], force: bool = False) -> dict[str, Any]:
    """Which open architecture packs an ecosystem run no longer reports. Changes nothing.

    ``reported`` holds the run's architecture findings (``agent_pack.architecture_findings``),
    whose ids are the stable pack ids. An open pack outside them, in a repo the run scanned, is
    either a pack from before stable ids that repeats a reported issue (closed as its duplicate,
    ``wontfix`` with ``duplicate_of``, the same as finding-pack dedupe), or no longer reported
    (``obsolete``; a later report reopens it). Only ``open`` packs that aren't duplicates are
    considered. Closing more than half of them, and more than ``HOLD_MIN``, as obsolete is held
    unless ``force``: an empty or partial run looks the same as a fixed codebase. In *unread_repos*
    (``ecosystem.unread``) silence proves nothing, so nothing is closed as no longer reported, even with ``force``.
    """
    from auditor.agent_pack import _LINE_SUFFIX

    reported_ids = {f.id for f in reported}
    by_title = {(f.repo, _LINE_SUFFIX.sub("", f.title)): f.id for f in reported}
    candidates = [e for e in entries if e.get("kind") == "architecture"
                  and (e.get("status") or "open") == "open" and not e.get("duplicate_of")
                  and str(e.get("repo") or "") in scanned_repos]
    closures: list[Closure] = []
    unknown: list[str] = []
    for e in candidates:
        if e["id"] in reported_ids:
            continue
        repo, title = str(e.get("repo") or ""), str(e.get("title") or "")
        keeper = by_title.get((repo, _LINE_SUFFIX.sub("", title)))
        if keeper:
            closures.append(Closure(e["id"], repo, str(e.get("file_path") or ""), title, "architecture",
                                    "duplicate", keeper))
        elif repo in unread_repos:
            unknown.append(e["id"])
        else:
            closures.append(Closure(e["id"], repo, str(e.get("file_path") or ""), title, "architecture",
                                    "not_reported", "the latest ecosystem run no longer reports this violation"))
    held = ""
    gone = [c for c in closures if c.rule == "not_reported"]
    # The share is of the packs that could close as no longer reported: ones in unread repos and
    # duplicates can't, and counting them would let a partial run in a read repo slip under the hold.
    eligible = len(candidates) - len(unknown) - sum(c.rule == "duplicate" for c in closures)
    if not force and len(gone) > HOLD_MIN and len(gone) > HOLD_SHARE * eligible:
        held = (f"would close {len(gone)} of {eligible} open architecture packs as no longer "
                f"reported (> {HOLD_SHARE:.0%}); rerun with force")
        closures = [c for c in closures if c.rule != "not_reported"]
    return {"closures": closures, "held": held, "open_considered": len(candidates), "unknown": unknown}


def close_unreported_architecture(output_dir: str | Path, reported: list[Any], scanned_repos: set[str], *,
                                  unread: dict[str, list[str]], force: bool = False, dry_run: bool = False,
                                  public_base_url: str = "") -> dict[str, Any]:
    """Plan and (unless *dry_run*) apply ``plan_architecture``; writes ``pack_gc_architecture.json``.
    Each pack is re-checked under the pack lock, so one claimed since planning is left alone."""
    from auditor.agent_pack import (
        AgentCodingPack,
        _index_entries,
        load_pack,
        pack_lock,
        refresh_pack_rag,
        upsert_index_entries,
        write_pack,
    )

    out = Path(output_dir)
    p = plan_architecture(_index_entries(out), reported, scanned_repos, unread_repos=set(unread), force=force)
    closed: list[AgentCodingPack] = []
    if not dry_run and p["closures"]:
        now = datetime.now(UTC).isoformat()
        with pack_lock(out):
            try:
                for c in p["closures"]:
                    data = load_pack(out, c.pack_id)
                    if data is None:
                        continue
                    pack = AgentCodingPack.from_dict(data, fallback_id=c.pack_id)
                    if (pack.status or "open") != "open" or pack.governance.get("duplicate_of"):
                        continue  # changed since planning
                    if c.rule == "duplicate" and person_close.reopened_at(pack.status_history):
                        continue  # a person reopened it: they want it worked, whatever it repeats
                    if c.rule == "duplicate":
                        pack.apply_status("wontfix", f"duplicate of {c.reason}")
                        pack.governance["duplicate_of"] = c.reason
                    else:
                        pack.apply_status("obsolete", f"gc ({c.rule}): {c.reason}")
                        pack.governance["gc"] = {"rule": c.rule, "reason": c.reason, "at": now, "from": "open"}
                    landed = "wontfix" if c.rule == "duplicate" else "obsolete"
                    try:
                        write_pack(pack, out, preserve_status=False)
                    except Exception:
                        if _landed_on_disk(out, c.pack_id, landed):
                            closed.append(pack)
                        raise
                    closed.append(pack)
            finally:
                # as in apply(): the packs already written closed reach the index even when a later write raises
                upsert_index_entries(out, closed, public_base_url=public_base_url)
        for pack in closed:  # network calls, outside the lock
            refresh_pack_rag(out, pack.to_dict())
    by_rule: dict[str, int] = defaultdict(int)
    for c in p["closures"]:
        by_rule[c.rule] += 1
    report = {"at": datetime.now(UTC).isoformat(), "dry_run": dry_run, "force": force,
              "reported": len(reported), "open_considered": p["open_considered"],
              "planned": len(p["closures"]), "closed": len(closed), "by_rule": dict(by_rule),
              "held": p["held"], "unknown": p["unknown"], "unread": unread,
              "closures": [asdict(c) for c in p["closures"]]}
    if not dry_run:
        atomic_write_text(out / ARCH_REPORT_NAME, json.dumps(report, indent=1))
    return report
