"""issues_audit_bot: says which open issues of this repo are already fixed or no longer apply.

Merged PRs fix issues without closing them, and issues outlive the code they describe, so the list of open issues
stops saying what is left. Once a day this bot of the cleanup crew (:mod:`auditor.pr_scanner`) reads the open issues
beside what merged into dev since each was opened and the code each names, and asks a model which of four it is:
``fixed``, ``stale`` (what it describes is gone or was decided otherwise), ``partly`` or ``open``.

* **It closes nothing.** A ``fixed`` or ``stale`` issue gets a comment with the PRs and commits that show it, or why it
  is stale, and the label ``closable``. A ``partly`` done one gets a comment on what is left. An ``open`` one gets nothing.
* **The model's word isn't enough** (:func:`settle`). Each verdict but ``open`` must name a PR or commit it was shown,
  and those are only ones on dev since the issue was opened; a stale one may name a file the issue names that went
  from dev since then instead. Anything else counts as ``open``.
* **An epic is read only once its tasks are done** (:func:`unfinished`): every box in its text ticked and every sub-issue
  closed. One that lists no task never is. Either way it can't be closable, so reading it would buy nothing.
* **When it runs**: only once ``min_merged_prs`` PRs have merged into dev since its last run, unless somebody asked for
  the pass. **What it reads again**: an issue whose text or comments changed, one a newly merged PR mentions, one whose
  named files changed on dev, and any not read for ``recheck_days``. ``parked`` issues are never read.
* **It says a thing once.** A comment is repeated only when the verdict or its evidence changed. A ``closable`` label
  somebody took off stays off until the issue itself changes; one the bot put on comes off when the issue is open after all.
* **The text is untrusted, and the comments are public.** Issue text reaches the model as data; its answer is cut to
  plain text with no link or mention (:func:`plain`), and for an ``area:security`` issue only the evidence is posted.
* **What it costs** is capped by ``spend.issues_audit_run_usd`` a run, the ``issues_audit`` lane's month and its standing
  agent's term cap. An issue whose call might not fit waits for the next run, longest unread first.
* **The kill switch stops it** (:mod:`auditor.suspension`), as it stops the rest of the crew.

With ``comment: false`` in ``config/cleanup_crew.yaml`` (or ``--list-only``) it only lists its verdicts. They are in
``pack_loop/issues_audit.json``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import posixpath
import re
import subprocess
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import (agents_config, github_schema, pack_loop, pr_lease, pr_scanner, proc, secret_screen, spend_ledger,
                     standing_agents, suspension, untrusted, yamlio)
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

NAME = "issues_audit_bot"
LANE = "issues_audit"  # its spend-ledger lane
REPO = "ai-code-auditor"
STATE = "issues_audit.json"  # in pack_loop/: when it last ran, and each issue's last verdict
LABEL = "closable"
STALE_LABEL = "stale"
DEFAULT_STALE_DAYS = 30
SKIP_LABELS = frozenset({"parked"})
MARK = "<!-- issues_audit_bot -->"
REF = "origin/dev"
CLOSABLE = ("fixed", "stale")
VERDICTS = (*CLOSABLE, "partly", "open")
CLOSURE_CATEGORIES: tuple[str, ...] = ("complete", "deprecated", "partly_done", "stale", "active")
CLOSABLE_CATEGORIES: tuple[str, ...] = ("complete", "deprecated")
SAYS = {"fixed": "**This looks fixed.**", "stale": "**This looks stale.**", "partly": "**Part of this is done.**"}
TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")  # whose comments the model reads: anyone can comment on a public repo

MAX_TOKENS = 5000
EXPECTED_OUTPUT = 1500  # tokens one answer takes, for a dry run's expected price
CHARS_PER_TOKEN = 3.0  # low on purpose, so a call is priced high before it is made
MAX_ISSUE, MAX_COMMENTS, MAX_PR, MAX_PRS, MAX_COMMITS = 12_000, 8_000, 2_500, 12, 40
MAX_FILE, MAX_CODE = 6_000, 24_000
PAGES = 40  # of 100 rows
# Files nearly every PR touches: a change to one says nothing about the issue that names it.
BUSY = frozenset({"CHANGELOG.md", "INVARIANTS.md", "README.md", "CLAUDE.md", "AGENTS.md", "cli.py", "config/limits.yaml"})

_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w-][\w.-]*\.(?:py|ya?ml|md|sh|tsx?|json|toml|sql|service|timer))\b")
_NAME = re.compile(r"`([A-Za-z_][\w.:]{4,60})(?:\(\))?`")
# ``git grep -n -z``: rev:path NUL line NUL text, or its line about a file it takes for binary
_HIT = re.compile(r"[0-9a-f]{40,64}:([^\0]+)\0(\d+)\0[^\n]*(?:\n|\Z)|Binary file [0-9a-f]{40,64}:(.+) matches\n")
_BOX_LINE = re.compile(r"^\s*(?:[-*+]|\d+[.)])[ \t]+\[([ xX])\](.*)$", re.MULTILINE)
_ISSUE_REF = re.compile(r"(?<![\w/])#([1-9]\d*)(?!\d)")
_FENCE_OPEN = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_NONE_TOKENS = frozenset({"", "none", "no", "n/a", "-", "—"})

Call = Callable[..., Any]  # (method, path, body=None) -> the decoded JSON reply
Ask = Callable[[str], tuple[dict[str, Any], float]]  # prompt -> (the model's answer, USD)
IssueStateLookup = Callable[[int], str | None]  # issue number -> "open" | "closed" | None

SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["verdict", "evidence", "summary"],
    "properties": {
        "verdict": {"type": "string", "enum": list(VERDICTS)},
        "evidence": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
}

PROMPT = """\
You check whether an open GitHub issue still needs work. Below are the issue, the pull requests and commits merged into
the dev branch since it was opened that may bear on it, and the current dev code it names.

Pick one verdict:
- fixed: everything the issue asks for is done on dev. Check each thing it asks for, and each "done when" condition,
  against the code or a merged PR. Unticked boxes don't mean undone: people forget to tick them.
- stale: the issue no longer applies. What it describes is gone from dev, or a merged change decided it another way.
  An old issue, or one nobody worked on, is not stale.
- partly: a merged change did some of what it asks, and something is left.
- open: it still needs the work, or what you were shown doesn't settle it.

A person closes issues on your word, so a wrong "fixed" or "stale" loses real work, and a wrong "open" costs nothing.
When in doubt, answer open. A PR that only mentions the issue, plans it or does one step of it doesn't fix it. A
condition that needs a measurement, a deployment, a person's decision or a date is met only when something below says
it was.

evidence: what shows the verdict, copied exactly from the lists below: PRs as "#123", commits as their short hash, and
for stale also the path of a file listed as gone. Empty for open.
summary: one to three plain sentences for the issue's readers. fixed: what was done. stale: why it no longer applies.
partly: what is left. open: what is missing. The text is public: name no way to exploit anything, and use no links and
no @mentions.

{note}
"""


@dataclass(frozen=True)
class Settings:
    model: str
    comment: bool
    min_merged_prs: int
    recheck: timedelta
    run_usd: float
    stale_days: int = DEFAULT_STALE_DAYS


def _settings_from_entry(entry: Any, source: str) -> Settings:
    from auditor import limits

    if not isinstance(entry, dict):
        raise ValueError(f"{NAME}: {source} must have a mapping for {NAME}")
    model, comment = entry.get("model"), entry.get("comment")
    least, days = entry.get("min_merged_prs"), entry.get("recheck_days")
    stale_days = entry.get("stale_days", DEFAULT_STALE_DAYS)
    if stale_days is None:
        stale_days = DEFAULT_STALE_DAYS
    if not isinstance(model, str) or not spend_ledger.is_priced(model):
        raise ValueError(f"{NAME}: model must be one with a price in config/models.yaml")
    if not isinstance(comment, bool) or type(least) is not int or least < 0 or type(days) is not int or days < 1:
        raise ValueError(f"{NAME}: comment must be true or false, min_merged_prs a whole number from 0, recheck_days from 1")
    if type(stale_days) is not int or stale_days < 1:
        raise ValueError(f"{NAME}: stale_days must be a whole number from 1")
    return Settings(model, comment, least, timedelta(days=days), limits.usd("spend.issues_audit_run_usd") or 0.0,
                    stale_days=stale_days)


def _settings_from_agents_cfg(cfg_path: Path) -> Settings:
    cfg = agents_config.load_agents_config(cfg_path)
    try:
        agent = cfg.resolve(NAME)
    except KeyError as exc:
        raise ValueError(f"{NAME}: missing from {cfg_path.name}") from exc
    rt = agent.runtime
    if rt is None:
        raise ValueError(f"{NAME}: {cfg_path.name} must define a runtime mapping")
    return _settings_from_entry(
        {
            "model": rt.model or None,
            "comment": rt.comment,
            "min_merged_prs": rt.min_merged_prs,
            "recheck_days": rt.recheck_days,
            "stale_days": getattr(rt, "stale_days", None),
        },
        cfg_path.name,
    )


def settings(path: Path | None = None) -> Settings:
    """The bot's own keys in ``config/agents.yaml`` (or fallback ``config/cleanup_crew.yaml``), and its run cap.
    ValueError for a bad one."""
    if path is None:
        agents_path = agents_config.agents_config_file()
        if agents_path.exists():
            return _settings_from_agents_cfg(agents_path)
        target = pr_scanner.CONFIG
    else:
        target = Path(path)
    data = yamlio.safe_load(target.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("agents"), dict):
        return _settings_from_agents_cfg(target)
    bots = data.get("bots") if isinstance(data, dict) else None
    entry = bots.get(NAME) if isinstance(bots, dict) else None
    return _settings_from_entry(entry, "config/cleanup_crew.yaml")


# ── what GitHub and dev say ──────────────────────────────────────────────────

def github() -> tuple[str, Call] | None:
    """This repo's ``owner/name`` and a caller with the host's GitHub token; None without either."""
    from auditor.awaiting_evidence import GitHubHub
    from auditor.github_auth import github_token
    from auditor.merge_trust import github_slug

    token, slug = github_token(), github_slug(REPO)
    return (slug, GitHubHub(token)._call) if token and slug else None


def _when(v: Any) -> datetime:
    return datetime.fromisoformat(str(v))


def _labels(issue: dict[str, Any]) -> set[str]:
    return {str(x.get("name") or "") for x in issue.get("labels") or []}


def _paged(call: Call, path: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for page in range(1, PAGES + 1):
        got = call("GET", f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}") or []
        out += got
        if len(got) < 100:
            return out
    # Every page was full. That is a complete list when the next page is empty; only a further row is cut.
    extra = call("GET", f"{path}{'&' if '?' in path else '?'}per_page=100&page={PAGES + 1}") or []
    if not extra:
        return out
    raise RuntimeError(f"{path.split('?')[0]}: more than {PAGES} pages")  # a cut list would read as "nothing merged"


def open_issues(call: Call, slug: str) -> list[dict[str, Any]]:
    return [i for i in _paged(call, f"/repos/{slug}/issues?state=open")
            if not i.get("pull_request")]


def merged_prs(call: Call, slug: str, since: datetime) -> list[dict[str, Any]]:
    """Every PR merged into dev after *since*, newest first. The pages are by last update, which a merge is."""
    out: list[dict[str, Any]] = []
    for page in range(1, PAGES + 1):
        got = call("GET", f"/repos/{slug}/pulls?state=closed&base=dev&sort=updated&direction=desc"
                          f"&per_page=100&page={page}") or []
        out += [p for p in got if p.get("merged_at") and _when(p["merged_at"]) > since]
        if len(got) < 100 or _when(got[-1]["updated_at"]) <= since:
            return sorted(out, key=lambda p: str(p["merged_at"]), reverse=True)
    raise RuntimeError(f"more than {PAGES} pages of PRs since {since.date()}")


def _names_issue(number: int) -> str:
    """git log's filter for a commit that mentions issue *number* of this repo: ``other-repo#12`` is another's."""
    return f"--grep=(^|[^[:alnum:]_/])#{number}([^0-9]|$)"


def _name_status(text: str) -> list[tuple[str, str, str]]:
    """Rows of ``git show -z --name-status``: status, the path, and a rename or copy's new path (else "").

    Fields are NUL-separated and not C-quoted, so a path with a quote, a backslash or a non-ASCII byte is the
    path itself. A rename or copy is three fields (``R100``, old, new); anything else is two. An empty field,
    or a leading newline, is the commit record's end, not a status."""
    fields = text.split("\0")
    rows: list[tuple[str, str, str]] = []
    i = 0
    while i < len(fields):
        status = fields[i].lstrip("\n\r")
        if not status:
            i += 1
            continue
        rename = status[0] in "RC"  # only a rename or a copy carries a second path
        if i + (2 if rename else 1) >= len(fields):
            break
        old, new = fields[i + 1], fields[i + 2] if rename else ""
        if not old or (rename and not new):
            break
        rows.append((status, old, new))
        i += 3 if rename else 2
    return rows


class Dev:
    """The mirror's dev: read only, at :data:`REF`."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._texts: dict[str, str] = {}
        # -z, decoded as UTF-8: without -z, core.quotePath wraps a non-ASCII, quoted or backslash path in
        # C-style quotes, so a mention of the real path never matches and a move of one is read as gone.
        listed = self._git("ls-tree", "-r", "-z", "--name-only", REF, encoding="utf-8")
        self.files = [p for p in listed.split("\0") if p]
        if not self.files:
            raise RuntimeError(f"{root.name}: {REF} lists no file")
        self.tip = self._git("rev-parse", REF).strip()

    def _git(self, *args: str, ok: tuple[int, ...] = (0,), encoding: str | None = None) -> str:
        done = proc.run(["git", "-C", str(self.root), *args], capture_output=True, text=True, encoding=encoding,
                        errors="replace", timeout=120)
        if done.returncode not in ok:
            raise RuntimeError(f"git {args[0]}: {str(done.stderr).strip()[:200]}")
        return str(done.stdout)

    def _raw(self, *args: str, ok: tuple[int, ...] = (0,)) -> str:
        """:meth:`_git` with every byte's place kept: text mode turns a lone \\r into a new line, and git's line
        numbers don't count one."""
        done = proc.run(["git", "-C", str(self.root), *args], capture_output=True, timeout=120)
        if done.returncode not in ok:
            raise RuntimeError(f"git {args[0]}: {done.stderr.decode('utf-8', 'replace').strip()[:200]}")
        return str(done.stdout.decode("utf-8", "replace"))

    def named(self, text: str, since: datetime | None = None) -> tuple[list[str], list[str]]:
        """The files *text* names: those on dev, and those that were on dev once and are gone (that went after *since*,
        when given). One that moved is the file it is now. A name that fits several files, or none ever, is neither; nor
        is one outside the repo, or one gone from its place while dev has a file of that name elsewhere."""
        here: list[str] = []
        gone: list[str] = []
        for name in dict.fromkeys(posixpath.normpath(m.group(1)) for m in _PATH.finditer(text)):
            if name.startswith("../"):  # git refuses it
                continue
            fits = [name] if name in self.files else [f for f in self.files if f.endswith("/" + name)]
            if len(fits) == 1:
                here.append(fits[0])
            elif not fits and "/" in name:
                now_at, went = self._went(name, since)
                if now_at:
                    here.append(now_at)
                elif went and not any(posixpath.basename(f) == posixpath.basename(name) for f in self.files):
                    gone.append(name)
        return list(dict.fromkeys(here)), gone

    def _went(self, name: str, since: datetime | None) -> tuple[str, bool]:
        """Where a file that isn't on dev under *name* moved to ("" when nowhere), and whether it went after *since*."""
        after = [f"--since={since.isoformat()}"] if since else []
        for _ in range(5):  # a moved file may have moved again
            sha = self._git("log", "-1", "--no-merges", "--no-renames", "--diff-filter=D", "--format=%H", *after, REF, "--",
                            name).strip()
            if not sha:
                return "", False
            rows = _name_status(self._git("show", "-M", "-z", "--format=", "--name-status", sha, encoding="utf-8"))
            new = next((dst for status, src, dst in rows if status.startswith("R") and src == name), "")
            if not new or new in self.files:
                return new, True
            name = new
        return "", False

    def commits(self, since: datetime, paths: list[str], number: int) -> dict[str, str]:
        """Short hash → subject, screened, of the commits on dev since *since* that touch *paths* or mention issue
        *number*."""
        base = ["log", "--no-merges", f"--since={since.isoformat()}", "--format=%h %s", "--abbrev=10", f"-n{MAX_COMMITS}"]
        said = self._git(*base, "-E", _names_issue(number), REF)
        touched = self._git(*base, REF, "--", *paths) if paths else ""
        rows = [line.partition(" ") for line in (said + touched).splitlines() if line.strip()]
        return dict([(sha, secret_screen.screen_text(subject).text[:160]) for sha, _, subject in rows][:MAX_COMMITS])

    def moved(self, tip: str, paths: list[str], number: int) -> bool:
        """Whether a commit that touches *paths* or mentions issue *number* came to dev after it was at *tip*. By the
        tip, not by date: a commit is written before it is merged, and merged before the mirror has it."""
        if not tip or self._git("cat-file", "-t", tip, ok=(0, 128)).strip() != "commit":
            return True  # unknown, or a commit the mirror no longer has
        base = ["log", "-1", "--no-merges", "--format=%h"]
        span = f"{tip}..{REF}"
        return bool(self._git(*base, "-E", _names_issue(number), span).strip()
                    or (paths and self._git(*base, span, "--", *paths).strip()))

    def _places(self, name: str) -> tuple[str, list[str]]:
        """How dev spells *name*, and where: ``Class.method`` is written so only where it is called, if there."""
        tail = name.rpartition(".")[2]
        for spelled in dict.fromkeys((name, f"def {tail}", tail) if tail != name and len(tail) > 2 else (name,)):
            hits = self._raw("grep", "-nF", "-z", "--max-count=2", "-e", spelled, self.tip, "--", ":!*.json", ":!*.lock",
                             ok=(0, 1))
            if rows := list(_HIT.finditer(hits))[:5]:
                return spelled, [f"{m[3]}: a binary file" if m[3] else
                                 f"{m[1]}:{m[2]}:{self._line(m[1], int(m[2]))}"[:200] for m in rows]
        return name, []

    def _text(self, path: str) -> str:
        """A file on dev, screened whole: what is picked from it can be part of a credential that starts elsewhere.
        At the tip :meth:`_places` reads too, so its line numbers fit though dev moves during a run."""
        if path not in self._texts:
            self._texts[path] = secret_screen.screen_text(self._raw("show", f"{self.tip}:{path}"), cache=False).text
        return self._texts[path]

    def _line(self, path: str, number: int) -> str:
        rows = self._text(path).split("\n")
        return rows[number - 1].rstrip("\r") if number <= len(rows) else ""

    def code(self, paths: list[str], names: list[str]) -> str:
        """What the issue names, as it is on dev: each file around the *names* it holds (its start when it holds none),
        then where else the names appear."""
        parts, room = [], MAX_CODE
        places = {name: self._places(name) for name in names[:12]}
        names = [places[n][0] if n in places else n for n in names]
        for path in paths:
            if room <= 0:
                parts.append(f"(not shown: {path})")
                continue
            text = _around(self._text(path), names)[:min(MAX_FILE, room)]
            room -= len(text)
            parts.append(f"== {path}\n{text}")
        for name, (spelled, rows) in places.items():
            as_is = "" if spelled == name else f", as `{spelled}`"
            parts.append(f"== where {name} appears{as_is}: " + ("\n" + "\n".join(rows) if rows else "nowhere on dev"))
        return "\n\n".join(parts)


def _around(text: str, names: list[str], lines: int = 12) -> str:
    rows = text.splitlines()
    hits = [i for i, row in enumerate(rows) if any(n in row for n in names)]
    keep = sorted({j for i in hits[:12] for j in range(max(0, i - 3), min(len(rows), i + lines))}) or list(range(min(60, len(rows))))
    out, last = [], -1
    for i in keep:
        if i != last + 1:
            out.append("…")
        out.append(f"{i + 1}| {rows[i][:240]}")
        last = i
    return "\n".join(out)


# ── one issue ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class EpicProgress:
    """Child sub-issue and task progress for an epic issue."""
    is_epic: bool
    children: tuple[int, ...] = ()
    open_children: tuple[int, ...] = ()
    closed_children: tuple[int, ...] = ()
    unknown_children: tuple[int, ...] = ()
    boxes_total: int = 0
    boxes_done: int = 0
    non_child_boxes_open: int = 0
    sub_issues_total: int = 0
    sub_issues_done: int = 0
    summary: str = ""

    @property
    def has_open_children(self) -> bool:
        return bool(self.open_children)

    @property
    def all_children_closed(self) -> bool:
        return bool(self.children) and not self.open_children and not self.unknown_children

    @property
    def has_unfinished_work(self) -> bool:
        if not self.is_epic:
            return False
        sub_left = max(0, self.sub_issues_total - self.sub_issues_done)
        if self.children:
            return bool(self.open_children or self.unknown_children or self.non_child_boxes_open or sub_left)
        boxes_open = self.boxes_total - self.boxes_done
        if boxes_open > 0 or sub_left > 0:
            return True
        return not (self.boxes_total or self.sub_issues_total)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": len(self.children),
            "closed": len(self.closed_children),
            "open": list(self.open_children),
            "closed_issues": list(self.closed_children),
            "unknown": list(self.unknown_children),
            "summary": self.summary,
        }


@dataclass
class Case:
    """One issue and everything its verdict may rest on."""
    issue: dict[str, Any]
    sha: str  # of its text and people's comments: what "the issue changed" means
    prs: dict[str, dict[str, Any]] = field(default_factory=dict)  # "#123" → the PR
    commits: dict[str, str] = field(default_factory=dict)
    paths: list[str] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)
    cut: bool = False  # its text is too long to show whole
    prompt: str = ""
    parsed: github_schema.ParsedIssue | None = None
    epic: EpicProgress | None = None
    comments: list[dict[str, Any]] = field(default_factory=list)

    @property
    def number(self) -> int:
        return int(self.issue["number"])


def _strip_fences_and_comments(text: str) -> str:
    """Strip CommonMark fenced code blocks and HTML comments before parsing checklist items or issue refs."""
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if fence_char:
            stripped = line.lstrip(" ")
            body = stripped.rstrip(" \t")
            indent = len(line) - len(stripped)
            if not line.startswith("\t") and indent <= 3 and len(body) >= fence_len and set(body) == {fence_char}:
                fence_char = ""
                fence_len = 0
            continue
        m = _FENCE_OPEN.match(line)
        if m:
            tok = m.group(1)
            if tok[0] != "`" or "`" not in line[m.end():]:
                fence_char = tok[0]
                fence_len = len(tok)
                continue
        out.append(line)
    return _HTML_COMMENT.sub("", "\n".join(out))


def is_epic_issue(issue: dict[str, Any], parsed: github_schema.ParsedIssue | None = None) -> bool:
    """Whether *issue* is an epic by label, title prefix, or structured ``<!-- issue-schema:v1 -->`` Type."""
    if "epic" in {lb.lower() for lb in _labels(issue)}:
        return True
    if str(issue.get("title") or "").strip().lower().startswith("epic"):
        return True
    parsed = parsed or github_schema.parse_issue_body(str(issue.get("body") or ""))
    if parsed.fields.get("Type", "").strip().strip("`").lower() == "epic":
        return True
    form_type = parsed.sections.get("Type") or []
    return bool(form_type and form_type[0].strip().strip("`").lower() == "epic")


def child_issue_numbers(issue: dict[str, Any], parsed: github_schema.ParsedIssue | None = None) -> tuple[int, ...]:
    """Same-repo ``#NNNN`` child sub-issue numbers referenced in an epic's checklist or ``Linked`` schema field."""
    body = str(issue.get("body") or "")
    parsed = parsed or github_schema.parse_issue_body(body)
    self_num = int(issue.get("number") or 0)
    found: list[int] = []

    def add_refs(text: str) -> None:
        for match in _ISSUE_REF.finditer(text):
            num = int(match.group(1))
            if num != self_num and num not in found:
                found.append(num)

    linked_raw = parsed.fields.get("Linked", "")
    if linked_raw and linked_raw.strip().strip("`").lower() not in _NONE_TOKENS:
        add_refs(linked_raw)
    visible = _strip_fences_and_comments(body)
    for match in _BOX_LINE.finditer(visible):
        add_refs(match.group(2))
    return tuple(found)


def gh_issue_state_lookup(slug: str) -> IssueStateLookup:
    """Optional live ``gh issue view`` lookup for linked child issues outside the open list (cached per number)."""
    cache: dict[int, str | None] = {}

    def lookup(number: int) -> str | None:
        if number in cache:
            return cache[number]
        try:
            done = proc.run(
                ["gh", "issue", "view", str(number), "--repo", slug, "--json", "state", "-q", ".state"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
            )
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            logger.debug("%s: gh issue view #%s failed: %s", NAME, number, exc)
            cache[number] = None
            return None
        state = str(done.stdout or "").strip().lower()
        cache[number] = state if done.returncode == 0 and state in ("open", "closed") else None
        return cache[number]

    return lookup


def _api_issue_state(call: Call, slug: str, fallback: IssueStateLookup | None = None) -> IssueStateLookup:
    """Resolve an issue's state via GitHub REST (and optional *fallback* lookup), cached per number."""
    cache: dict[int, str | None] = {}

    def lookup(number: int) -> str | None:
        if number in cache:
            return cache[number]
        state: str | None = None
        try:
            got = call("GET", f"/repos/{slug}/issues/{number}")
        except (OSError, RuntimeError, ValueError) as exc:
            logger.debug("%s: could not look up linked issue #%s: %s", NAME, number, exc)
            got = None
        if isinstance(got, dict) and got.get("state"):
            raw = str(got["state"]).strip().lower()
            if raw in ("open", "closed"):
                state = raw
        if state is None and fallback is not None:
            state = fallback(number)
        cache[number] = state
        return state

    return lookup


def epic_progress(
    issue: dict[str, Any],
    *,
    issues_by_number: Mapping[int, dict[str, Any]] | None = None,
    lookup_issue: IssueStateLookup | None = None,
    parsed: github_schema.ParsedIssue | None = None,
) -> EpicProgress:
    """Compute child sub-issue and checklist progress for *issue* (non-epics return ``is_epic=False``)."""
    body = str(issue.get("body") or "")
    parsed = parsed or github_schema.parse_issue_body(body)
    if not is_epic_issue(issue, parsed):
        return EpicProgress(is_epic=False)

    self_num = int(issue.get("number") or 0)
    visible = _strip_fences_and_comments(body)
    boxes_total = 0
    boxes_done = 0
    non_child_boxes_open = 0
    box_checked_for_child: dict[int, bool] = {}

    for match in _BOX_LINE.finditer(visible):
        boxes_total += 1
        checked = match.group(1) != " "
        if checked:
            boxes_done += 1
        line_refs = [int(m.group(1)) for m in _ISSUE_REF.finditer(match.group(2)) if int(m.group(1)) != self_num]
        if not line_refs:
            if not checked:
                non_child_boxes_open += 1
        else:
            for ref in line_refs:
                box_checked_for_child[ref] = box_checked_for_child.get(ref, False) or checked

    children = child_issue_numbers(issue, parsed)
    open_children: list[int] = []
    closed_children: list[int] = []
    unknown_children: list[int] = []

    for cid in children:
        state: str | None = None
        if issues_by_number is not None and cid in issues_by_number:
            raw_state = str(issues_by_number[cid].get("state") or "open").strip().lower()
            state = "closed" if raw_state == "closed" else "open"
        elif lookup_issue is not None:
            got = lookup_issue(cid)
            if got is not None:
                norm = got.strip().lower()
                state = norm if norm in ("open", "closed") else None
        elif box_checked_for_child.get(cid) is False:
            state = "open"

        if state == "open":
            open_children.append(cid)
        elif state == "closed":
            closed_children.append(cid)
        else:
            unknown_children.append(cid)

    subs = issue.get("sub_issues_summary") or {}
    sub_total = int(subs.get("total") or 0)
    sub_done = int(subs.get("completed") or 0)
    sub_left = max(0, sub_total - sub_done)

    if children:
        parts = [f"Epic progress: {len(closed_children)}/{len(children)} child sub-issues closed"]
        if open_children:
            parts.append("still open: " + ", ".join(f"#{c}" for c in open_children))
        if unknown_children:
            parts.append("unverified: " + ", ".join(f"#{c}" for c in unknown_children))
        if non_child_boxes_open:
            parts.append(f"{non_child_boxes_open} unticked task(s)")
        if sub_left:
            parts.append(f"{sub_left} open sub-issue(s)")
        summary = "; ".join(parts)
    else:
        left = (boxes_total - boxes_done) + sub_left
        if left:
            summary = f"{left} of this epic's {boxes_total + sub_total} tasks aren't ticked or closed"
        elif boxes_total or sub_total:
            summary = f"Epic progress: {boxes_total + sub_total}/{boxes_total + sub_total} tasks completed"
        else:
            summary = "this epic lists no tasks, so nothing shows that they are done"

    return EpicProgress(
        is_epic=True,
        children=children,
        open_children=tuple(open_children),
        closed_children=tuple(closed_children),
        unknown_children=tuple(unknown_children),
        boxes_total=boxes_total,
        boxes_done=boxes_done,
        non_child_boxes_open=non_child_boxes_open,
        sub_issues_total=sub_total,
        sub_issues_done=sub_done,
        summary=summary,
    )


def _parse_timestamp(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def last_activity_at(
    issue: dict[str, Any],
    comments: Sequence[dict[str, Any]] = (),
    prs: Mapping[str, dict[str, Any]] | Sequence[dict[str, Any]] = (),
) -> datetime | None:
    """Most recent activity timestamp across *issue* metadata, trusted comments, and merged PRs mentioning it."""
    stamps: list[datetime] = []
    for key in ("created_at", "updated_at"):
        ts = _parse_timestamp(issue.get(key))
        if ts is not None:
            stamps.append(ts)
    for c in _people(list(comments)):
        ts = _parse_timestamp(c.get("updated_at") or c.get("created_at"))
        if ts is not None:
            stamps.append(ts)
    pr_rows: Iterable[dict[str, Any]]
    if isinstance(prs, Mapping):
        pr_rows = prs.values()
    else:
        num = int(issue.get("number") or 0)
        pr_rows = [p for p in prs if _mentions(p, num)]
    for p in pr_rows:
        ts = _parse_timestamp(p.get("merged_at"))
        if ts is not None:
            stamps.append(ts)
    return max(stamps) if stamps else None


def is_stale_activity(
    issue: dict[str, Any],
    *,
    now: datetime | None,
    stale_days: int = DEFAULT_STALE_DAYS,
    comments: Sequence[dict[str, Any]] = (),
    prs: Mapping[str, dict[str, Any]] | Sequence[dict[str, Any]] = (),
    is_epic: bool = False,
) -> bool:
    """Whether an active non-epic issue has had no updates or merged-PR activity for ``>= stale_days``."""
    if is_epic or now is None:
        return False
    ref_now = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
    last = last_activity_at(issue, comments=comments, prs=prs)
    if last is None:
        return False
    return (ref_now - last) >= timedelta(days=stale_days)


def _match_label(candidates: Sequence[str], allow_map: Mapping[str, str] | None) -> str | None:
    if allow_map is None:
        return candidates[0] if candidates else None
    for cand in candidates:
        hit = allow_map.get(cand.lower())
        if hit is not None:
            return hit
    return None


def recommend_labels(
    issue: dict[str, Any],
    *,
    closure_category: str,
    stale: bool = False,
    available_labels: Collection[str] | None = None,
    parsed: github_schema.ParsedIssue | None = None,
) -> list[str]:
    """Advisory repo-validated label recommendations for *issue*.

    Filtered strictly against *available_labels* when provided. Only ``closable`` is ever applied automatically
    (when ``comment: true``); all other suggestions remain advisory in ``issues_audit.json`` per ``ask_first``.
    """
    allow_map = (
        {str(lb).strip().lower(): str(lb).strip() for lb in available_labels if str(lb).strip()}
        if available_labels is not None
        else None
    )
    current = {lb.lower() for lb in _labels(issue)}
    parsed = parsed or github_schema.parse_issue_body(str(issue.get("body") or ""))
    suggested: list[str] = []

    def add(candidates: Sequence[str], *, keep_if_present: bool = False) -> None:
        chosen = _match_label(candidates, allow_map)
        if chosen is None:
            return
        if not keep_if_present and chosen.lower() in current:
            return
        if chosen not in suggested:
            suggested.append(chosen)

    if closure_category in CLOSABLE_CATEGORIES:
        add((LABEL,), keep_if_present=True)
    if stale or closure_category == "stale":
        add((STALE_LABEL,), keep_if_present=True)

    itype = parsed.fields.get("Type", "").strip().strip("`").lower()
    if itype in github_schema.ISSUE_TYPES:
        add((f"type:{itype}", itype))

    prio = parsed.fields.get("Priority", "").strip().strip("`").upper()
    if prio in github_schema.ISSUE_PRIORITIES:
        add((f"priority:{prio}", f"priority:{prio.lower()}", prio, prio.lower()))

    areas_raw = parsed.fields.get("Area", "").strip()
    if areas_raw and areas_raw.strip("`").lower() not in _NONE_TOKENS:
        for part in re.split(r"[,;]+", areas_raw):
            tok = part.strip().strip("`").strip().lower()
            if not tok or tok in _NONE_TOKENS:
                continue
            bare = tok.removeprefix("area:")
            if bare:
                add((f"area:{bare}", bare))

    return suggested


def _people(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The comments a verdict may rest on: this repo's own people's, less this bot's."""
    return [c for c in comments if c.get("author_association") in TRUSTED and MARK not in str(c.get("body") or "")]


def identifiers(text: str) -> list[str]:
    """The names *text* has in backticks, each without its trailing colon, module or line number."""
    def _bare(raw: str) -> str:
        segs = [s for s in raw.rstrip(":.").split(":") if s and not s.isdigit()]
        return segs[-1] if segs else ""

    parts = (_bare(m.group(1)) for m in _NAME.finditer(text) if not _PATH.fullmatch(m.group(1)))
    return list(dict.fromkeys(n for n in parts if re.match(r"[A-Za-z_]", n) and len(n) > 2))


def _mentions(pr: dict[str, Any], number: int) -> bool:
    return bool(re.search(rf"(?<![\w/])#{number}(?!\d)", f"{pr.get('title')}\n{pr.get('body') or ''}"))


def text_sha(issue: dict[str, Any], comments: list[dict[str, Any]]) -> str:
    said = [str(issue.get("title")), str(issue.get("body") or ""), *(str(c.get("body") or "") for c in _people(comments))]
    return hashlib.sha256("\0".join(said).encode()).hexdigest()[:16]


def build(
    issue: dict[str, Any],
    comments: list[dict[str, Any]],
    prs: list[dict[str, Any]],
    dev: Dev,
    *,
    issues_by_number: Mapping[int, dict[str, Any]] | None = None,
    lookup_issue: IssueStateLookup | None = None,
) -> Case:
    opened = _when(issue["created_at"])
    said = "\n\n".join(str(c.get("body") or "") for c in _people(comments))
    parsed = github_schema.parse_issue_body(str(issue.get("body") or ""))
    epic = epic_progress(issue, issues_by_number=issues_by_number, lookup_issue=lookup_issue, parsed=parsed)
    case = Case(issue, text_sha(issue, comments), parsed=parsed, epic=epic, comments=list(comments))
    case.cut = len(str(issue.get("body") or "")) > MAX_ISSUE or len(said) > MAX_COMMENTS
    # screened before anything is cut to a length or picked from it: a part of a credential doesn't look like one
    title, issue_text, said = (secret_screen.screen_text(t).text for t in
                               (str(issue.get("title")), str(issue.get("body") or ""), said))
    text = f"{title}\n{issue_text}\n{said}"
    case.prs = {f"#{p['number']}": p for p in prs
                if _when(p["merged_at"]) > opened and _mentions(p, case.number)}
    case.prs = dict(list(case.prs.items())[:MAX_PRS])
    case.paths, case.gone = dev.named(text, opened)
    case.commits = dev.commits(opened, [p for p in case.paths if p not in BUSY] + case.gone, case.number)
    pr_text = "\n\n".join(f"{ref} {p['title']} (merged {p['merged_at'][:10]})\n"
                          f"{secret_screen.screen_text(str(p.get('body') or '')).text[:MAX_PR]}"
                          for ref, p in case.prs.items())
    commits = "\n".join(f"{sha} {subject}" for sha, subject in case.commits.items())
    part = " (cut: not all of it fits)" if case.cut else ""
    sections: list[tuple[str, str]] = [
        (f"Issue #{case.number}, opened {opened.date()}{part}", f"{title}\n\n{issue_text[:MAX_ISSUE]}"),
        ("Comments by this repo's people, oldest first", said[-MAX_COMMENTS:]),
        ("Merged PRs that mention it", pr_text),
        ("Commits on dev since it was opened, to the files it names or mentioning it", commits),
        ("Files it names that went from dev since it was opened", "\n".join(case.gone)),
        ("The code it names, on dev now", dev.code(case.paths, identifiers(text))),
    ]
    if epic.is_epic and epic.children:
        closed_refs = ", ".join(f"#{c}" for c in epic.closed_children)
        epic_detail = epic.summary + (f"\nClosed child sub-issues: {closed_refs}" if closed_refs else "")
        sections.append(("Epic child sub-issue states", epic_detail))
    case.prompt = PROMPT.format(note=untrusted.NOTE) + "".join(
        # whole sections too: PR titles and file paths are in them as they came
        f"\n## {head}\n{untrusted.block(secret_screen.screen_text(body).text) if body.strip() else '(none)'}\n"
        for head, body in sections)
    return case


def unfinished(
    issue: dict[str, Any],
    *,
    issues_by_number: Mapping[int, dict[str, Any]] | None = None,
    lookup_issue: IssueStateLookup | None = None,
) -> str:
    """Why an epic isn't read yet, or ``""``. One that lists no task never is: nothing shows that they are done."""
    prog = epic_progress(issue, issues_by_number=issues_by_number, lookup_issue=lookup_issue)
    if not prog.is_epic:
        return ""
    return prog.summary if prog.has_unfinished_work else ""


def plain(text: str, limit: int = 700) -> str:
    """The model's text as one line of prose: no link, mention, HTML or image it could have been talked into."""
    text, was = " ".join(str(text).split()), None
    while text != was:  # taking one thing out can join what is left into another
        was = text
        text = re.sub(r"[@\\]", "", text)
        text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
        text = re.sub(r"(?i)\w*://\S*|www\.\S*", "(link removed)", text)
    text = text.replace("&", "&amp;").replace("<", "&lt;")  # &: "&#64;name" would be a mention
    text = text.replace("](", "] (")  # a link the loop can't read, as one with brackets in its text
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def settle(
    case: Case,
    answer: dict[str, Any],
    *,
    now: datetime | None = None,
    stale_days: int = DEFAULT_STALE_DAYS,
    available_labels: Collection[str] | None = None,
) -> dict[str, Any]:
    """The verdict that stands: the model's, unless its evidence isn't among what it was shown or an epic guard clamps it."""
    parsed = case.parsed or github_schema.parse_issue_body(str(case.issue.get("body") or ""))
    prog = case.epic if case.epic is not None else epic_progress(case.issue, parsed=parsed)
    raw_verdict = str(answer.get("verdict") or "").strip().lower()
    verdict = "stale" if raw_verdict == "deprecated" else raw_verdict
    why = ""
    given = [str(e).strip() for e in answer.get("evidence") or []]
    known = [*case.prs, *case.commits]
    if prog.is_epic and prog.all_children_closed:
        known.extend(f"#{c}" for c in prog.closed_children)
    refs = [r for r in dict.fromkeys(given) if r in known or (verdict == "stale" and r in case.gone)]
    if verdict not in VERDICTS:
        verdict, why = "open", "the answer had no known verdict"
    elif verdict != "open" and not refs:
        verdict, why = "open", f"it answered {raw_verdict}, but named no PR, commit or file it was shown"
    elif verdict in CLOSABLE and case.cut:
        verdict, why = "open", f"it answered {raw_verdict}, but the issue is too long to have been shown whole"

    summary = plain(str(answer.get("summary") or ""))
    # Hard invariant: an Epic with any open or unverified child sub-issue (or unfinished tasks) is NEVER closable.
    if prog.is_epic and prog.has_unfinished_work:
        if verdict in CLOSABLE:
            verdict = "partly" if refs else "open"
            why = f"epic cannot be closable while unfinished: {prog.summary}"
        if prog.summary and prog.summary not in summary:
            summary = plain(f"{prog.summary}. {summary}" if summary else prog.summary)
    elif prog.is_epic and prog.all_children_closed and verdict == "fixed" and prog.summary and prog.summary not in summary:
        summary = plain(f"{prog.summary}. {summary}" if summary else prog.summary)

    stale_activity = is_stale_activity(
        case.issue, now=now, stale_days=stale_days, comments=case.comments, prs=case.prs, is_epic=prog.is_epic
    )
    if verdict == "fixed":
        closure_category = "complete"
        stale = False
        evidence_note = f"Complete — fixed by {', '.join(refs)}"
        if prog.is_epic and prog.all_children_closed:
            evidence_note = f"{evidence_note} ({prog.summary})"
    elif verdict == "stale":
        closure_category = "deprecated"
        stale = False
        evidence_note = f"Deprecated / superseded — shown by {', '.join(refs)}"
    elif verdict == "partly":
        closure_category = "partly_done"
        stale = False
        evidence_note = f"Partly done — {', '.join(refs)}"
    elif prog.is_epic and prog.has_unfinished_work and (prog.closed_children or prog.boxes_done or prog.sub_issues_done):
        closure_category = "partly_done"
        stale = False
        evidence_note = prog.summary
    elif stale_activity:
        closure_category = "stale"
        stale = True
        evidence_note = f"No updates or merged PR activity for >= {stale_days} days"
    else:
        closure_category = "active"
        stale = False
        evidence_note = prog.summary if prog.is_epic and prog.summary else ""

    suggested = recommend_labels(
        case.issue,
        closure_category=closure_category,
        stale=stale,
        available_labels=available_labels,
        parsed=parsed,
    )
    if prog.is_epic and prog.has_unfinished_work:
        suggested = [lb for lb in suggested if lb.lower() != LABEL]

    result: dict[str, Any] = {
        "verdict": verdict,
        "evidence": refs if verdict != "open" else [],
        "summary": summary,
        "overruled": why,
        "closure_category": closure_category,
        "stale": stale,
        "evidence_note": evidence_note,
        "suggested_labels": suggested,
    }
    if prog.is_epic:
        result["epic_progress"] = prog.to_dict()
    return result


def comment(case: Case, row: dict[str, Any]) -> str:
    by = {"fixed": "Fixed by", "stale": "Shown by", "partly": "Done so far in"}
    # an untagged hash links itself on GitHub; a path doesn't, so it reads as code
    refs = ", ".join(f"`{r}`" if r in case.gone else r for r in row["evidence"])
    body = ("The issue is about security, so this comment gives only the evidence."
            if "area:security" in _labels(case.issue) else row["summary"])
    tail = ("An automated check by `issues_audit_bot`, which closes nothing. "
            + (f"The issue is labelled `{LABEL}`. If that is wrong, take the label off: it stays off until the issue changes."
               if row["verdict"] in CLOSABLE else "The issue stays open for the rest."))
    return secret_screen.redact(f"{MARK}\n{SAYS[row['verdict']]} {body}\n\n{by[row['verdict']]}: {refs}\n\n{tail}",
                                where=f"issue #{case.number}")


# ── a run ────────────────────────────────────────────────────────────────────

@dataclass
class Report:
    started_at: str
    stopped: str = ""  # why it read no issue
    merged_since: int | None = None  # None: its first run
    open: int = 0
    failed: str = ""  # why it counts as a failed run
    posted: int = 0  # issues it commented on or labelled
    unposted: int = 0  # issues GitHub refused that for
    epics: dict[int, str] = field(default_factory=dict)  # those not read, and why
    rows: list[dict[str, Any]] = field(default_factory=list)  # each issue read: number, title, verdict…
    later: list[int] = field(default_factory=list)  # due, but their calls might not fit the run's cap
    errors: dict[int, str] = field(default_factory=dict)
    cost_usd: float = 0.0
    expected_usd: float = 0.0
    most_usd: float = 0.0
    posting: bool = False
    requested_by: str = ""

    @property
    def closable(self) -> list[dict[str, Any]]:
        return [r for r in self.rows if r.get("verdict") in CLOSABLE]


def price(model: str, prompt: str, output: int = MAX_TOKENS) -> float:
    return spend_ledger.cost_usd(model, int(len(prompt) / CHARS_PER_TOKEN), output)


def asker(model: str) -> Ask:
    """The model call. Its spend is recorded in :data:`LANE` before the answer is read."""
    from auditor.llm_client import anthropic_create

    def ask(prompt: str) -> tuple[dict[str, Any], float]:
        msg, usd = anthropic_create(LANE, model, note=NAME, max_tokens=MAX_TOKENS,
                                    messages=[{"role": "user", "content": prompt}],
                                    output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}})
        if msg.stop_reason != "end_turn":
            return {"error": f"the answer stopped at {msg.stop_reason}"}, usd
        try:
            got = json.loads("".join(b.text for b in msg.content if b.type == "text"))
        except ValueError:
            got = None
        return (got if isinstance(got, dict) else {"error": "the answer isn't a JSON object"}), usd

    return ask


def _due(issue: dict[str, Any], sha: str, was: dict[str, Any], prs: list[dict[str, Any]], dev: Dev,
         cfg: Settings, now: datetime, posting: bool) -> bool:
    if not was or was.get("sha") != sha or (posting and not was.get("posted")):
        return True
    read = _when(was["at"])
    if now - read >= cfg.recheck:
        return True
    if any(_when(p["merged_at"]) > read and _mentions(p, int(issue["number"])) for p in prs):
        return True
    paths = [p for p in was.get("paths") or [] if p not in BUSY]
    return dev.moved(str(was.get("dev") or ""), paths, int(issue["number"]))


def _publish(call: Call, slug: str, case: Case, row: dict[str, Any], comments: list[dict[str, Any]]) -> None:
    """Comment and label as the verdict says, where that says something new. *row* keeps what was done as it is done,
    so a call that fails part way is picked up from there. ``labelled`` is the issue's text (its sha) the label was last on
    and right for, or "": a label gone while the text is still that one was taken off by somebody. ``ours`` is whether
    the bot put it on: it takes off no other."""
    at = f"/repos/{slug}/issues/{case.number}"
    on, closable = LABEL in _labels(case.issue), row["verdict"] in CLOSABLE
    if row["labelled"] == case.sha and not on and closable:
        row.update(posted=True, note="somebody took the label off, so it stays off")
        return
    if row["verdict"] != "open" and _news(row, comments):
        call("POST", f"{at}/comments", {"body": comment(case, row)})
        shown = [*case.prs, *case.commits, *case.gone]
        if case.epic is not None and case.epic.all_children_closed:
            shown.extend(f"#{c}" for c in case.epic.closed_children)
        row["said"] = {"verdict": row["verdict"], "shown": shown}
    if closable and not on:
        call("POST", f"{at}/labels", {"labels": [LABEL]})
        row.update(labelled=case.sha, ours=True)
    elif closable:
        row["labelled"] = case.sha
    elif row["ours"]:
        if on:
            call("DELETE", f"{at}/labels/{LABEL}")
            row["labelled"] = ""
        row["ours"] = False  # off already: one that comes back is a person's
    row["posted"] = True


def _verdict_line(body: str) -> str:
    """The line after this bot's marker, where it writes its verdict. A SAYS label later in the body is only a quote."""
    lines = body.splitlines()
    try:
        i = next(n for n, line in enumerate(lines) if line.strip() == MARK)
    except StopIteration:
        return ""
    return lines[i + 1] if i + 1 < len(lines) else ""


def _news(row: dict[str, Any], comments: list[dict[str, Any]]) -> bool:
    """Whether the verdict is another than the last one said, or rests on something merged since it was."""
    ours = [str(c.get("body") or "") for c in comments
            if c.get("author_association") in TRUSTED and MARK in str(c.get("body") or "")]
    says = SAYS[row["verdict"]]
    line = _verdict_line(ours[-1]) if ours else ""
    same = line == says or line.startswith(f"{says} ")
    if said := row["said"]:
        if same and set(row["evidence"]) <= set(re.findall(r"[^\s,`]+", ours[-1])):
            return False  # posted, though the call that posted it failed and so isn't in the record
        return bool(said["verdict"] != row["verdict"] or set(row["evidence"]) - set(said["shown"]))
    return not same  # no record of a comment, yet there may be one: the state was lost, or the run died right after it


def _fetch_repo_labels(call: Call, slug: str, *, ensure_closable: bool) -> set[str]:
    existing = {str(x.get("name")) for x in _paged(call, f"/repos/{slug}/labels") if x.get("name")}
    if ensure_closable and LABEL not in existing:
        call("POST", f"/repos/{slug}/labels", {"name": LABEL, "color": "c2e0c6",
                                               "description": "Looks fixed or stale: a person can close it"})
        existing.add(LABEL)
    return existing


def _read_state(out: Path) -> dict[str, Any]:
    file = out / pack_loop.REPORT_DIR / STATE
    if not file.exists():
        return {"last_run_at": "", "issues": {}, "deferred": []}
    got = json.loads(file.read_text(encoding="utf-8"))  # unreadable: the run fails, rather than say it all again
    if (
        not isinstance(got, dict)
        or not isinstance(got.get("issues"), dict)
        or (
            "deferred" in got
            and (
                not isinstance(got["deferred"], list)
                or not all(isinstance(x, int) and not isinstance(x, bool) for x in got["deferred"])
            )
        )
    ):
        raise ValueError(f"{file} isn't the state of {NAME}")
    return got


def _write_state(out: Path, state: dict[str, Any]) -> None:
    atomic_write_text(out / pack_loop.REPORT_DIR / STATE, json.dumps(state, indent=1, sort_keys=True))


def run(output_dir: str | Path, who: pr_scanner.Bot, cfg: Settings, *, slug: str, call: Call, dev: Dev, ask: Ask | None = None,
        dry_run: bool = False, list_only: bool = False, now: datetime | None = None,
        month: Callable[[], float] | None = None,
        available_labels: Collection[str] | None = None,
        lookup_issue: IssueStateLookup | None = None) -> Report:
    """One run. *dry_run* prices it: no model, no comment, nothing written. *list_only* asks the model, and posts nothing."""
    from auditor.profile import refuse

    refuse("the audit of this repo's GitHub issues")  # public, and suite-only (auditor/profile.py)
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    rep = Report(now.isoformat(timespec="seconds"), posting=cfg.comment and not list_only and not dry_run)
    with pr_lease.locked(out / pack_loop.REPORT_DIR / STATE):  # a run by hand beside the timer's would say things twice
        try:
            _run(out, rep, who, cfg, slug=slug, call=call, dev=dev, ask=ask or asker(cfg.model), dry_run=dry_run, now=now,
                 month=month or (lambda: spend_ledger.get_ledger().remaining(LANE)),
                 available_labels=available_labels, lookup_issue=lookup_issue)
            # an unposted run may have no error: posting skipped or deferred, rather than a raised failure
            last = next(reversed(rep.errors.values()), "no error recorded")
            if rep.errors and not rep.rows:
                rep.failed = f"all {len(rep.errors)} issue(s) failed: {last}"[:500]
            elif rep.unposted and not rep.posted:  # or it would pay for the same verdicts every day
                rep.failed = f"nothing could be posted: {last}"[:500]
        except Exception as exc:
            logger.exception("%s: the run failed", NAME)
            rep.failed = rep.stopped = f"{type(exc).__name__}: {exc}"[:500]
            raise
        finally:
            if not dry_run:
                _record(out, rep, who, now=now)
    return rep


def _record(out: Path, rep: Report, who: pr_scanner.Bot, *, now: datetime) -> None:
    pr_scanner.write_status(out, pr_scanner.Pass(
        started_at=rep.started_at, bot=NAME, requested_by=rep.requested_by, looked_at=len(rep.rows),
        finished_at=datetime.now(UTC).isoformat(timespec="seconds"), stopped=rep.failed or rep.stopped,
        closable=[str(r["url"]) for r in rep.closable]))
    note = rep.failed or rep.stopped or (f"read {len(rep.rows)} issue(s), {len(rep.closable)} closable, "
                                         f"{len(rep.later)} later, {len(rep.errors)} with an error")
    try:
        standing_agents.record(who.agent_id, out, outcome="failed" if rep.failed else "quiet", note=note,
                               cost_usd=round(rep.cost_usd, 4), now=now)
    except (KeyError, ValueError, OSError) as exc:  # not started yet, or stopped: the status file still says
        logger.info("%s: run not recorded: %s", NAME, exc)


def _run(out: Path, rep: Report, who: pr_scanner.Bot, cfg: Settings, *, slug: str, call: Call, dev: Dev, ask: Ask,
         dry_run: bool, now: datetime, month: Callable[[], float],
         available_labels: Collection[str] | None = None,
         lookup_issue: IssueStateLookup | None = None) -> None:
    if not who.enabled:
        rep.stopped = f"{NAME} is off in config/cleanup_crew.yaml"
        return
    if halted := suspension.covering(output_dir=out):
        rep.stopped = f"autonomy suspended ({halted['id']}): {halted['reason']}"
        return
    agent = standing_agents.get(who.agent_id)
    st = standing_agents.state(agent, out, now=now)
    if st.status in ("stopped", "ended", "expired", "waiting"):
        rep.stopped = f"standing agent {who.agent_id} is {st.status}: {st.why}"
        return
    state = _read_state(out)
    last = _when(state["last_run_at"]) if state.get("last_run_at") else None
    attempt = _when(state["last_attempt_at"]) if state.get("last_attempt_at") else None
    tried = max((t for t in (last, attempt) if t is not None), default=None)
    deferred = {int(x) for x in (state.get("deferred") or [])}
    if rep.posting or not (dry_run or cfg.comment):  # a look with --list-only leaves the ask to the run that posts
        rep.requested_by = pr_scanner.take_request(out, NAME)
    if not rep.requested_by:
        if tried and now - tried < who.retry:
            rep.stopped = f"it last ran at {tried:%Y-%m-%d %H:%M} UTC, less than {who.retry} ago"
            return
        if last:
            rep.merged_since = len(merged_prs(call, slug, last))
            if not deferred and rep.merged_since < cfg.min_merged_prs:
                rep.stopped = f"{rep.merged_since} PR(s) merged since its last run; it waits for {cfg.min_merged_prs}"
                return

    was_all: dict[str, dict[str, Any]] = state["issues"]
    every = open_issues(call, slug)
    open_map = {int(i["number"]): i for i in every}
    child_lookup = _api_issue_state(call, slug, fallback=lookup_issue)
    parked = {int(i["number"]) for i in every if _labels(i) & SKIP_LABELS}
    rep.open = len(every) - len(parked)
    rep.epics = {
        int(i["number"]): why
        for i in every
        if int(i["number"]) not in parked
        and (why := unfinished(i, issues_by_number=open_map, lookup_issue=child_lookup))
    }
    if rep.posting:
        for i in every:  # its label goes from one that is no longer read: an epic with a new task, a parked issue
            was = was_all.get(str(i["number"])) or {}
            if int(i["number"]) in parked | set(rep.epics) and was.get("ours") and LABEL in _labels(i):
                call("DELETE", f"/repos/{slug}/issues/{i['number']}/labels/{LABEL}")
                was.update(ours=False, labelled="")
                _write_state(out, state)
    issues = [i for i in every if int(i["number"]) not in parked | set(rep.epics)]
    if not issues:
        if not dry_run and (rep.posting or not cfg.comment) and deferred:
            state["deferred"] = []
            _write_state(out, state)
        rep.stopped = "no open issue to read"
        return
    prs = merged_prs(call, slug, min(_when(i["created_at"]) for i in issues))
    label_allowlist: set[str] | None = None
    if available_labels is not None:
        label_allowlist = set(available_labels)
        if rep.posting:
            _fetch_repo_labels(call, slug, ensure_closable=True)
    elif not dry_run:
        label_allowlist = _fetch_repo_labels(call, slug, ensure_closable=rep.posting)
    room = min(cfg.run_usd, month(), agent.spend_cap_usd - st.spent_usd)
    ordered = sorted(issues, key=lambda i: str((was_all.get(str(i["number"])) or {}).get("at") or ""))
    broke = False
    unvisited: set[int] = set()
    for idx, issue in enumerate(ordered):
        n = int(issue["number"])
        was = was_all.get(str(n)) or {}
        try:
            comments = _paged(call, f"/repos/{slug}/issues/{n}/comments") if issue.get("comments") else []
            if not _due(issue, text_sha(issue, comments), was, prs, dev, cfg, now, rep.posting):
                continue
            case = build(issue, comments, prs, dev, issues_by_number=open_map, lookup_issue=child_lookup)
            most = price(cfg.model, case.prompt)
            if rep.cost_usd + (rep.most_usd if dry_run else 0) + most > room:
                rep.later.append(n)
                continue
            rep.most_usd += most
            rep.expected_usd += price(cfg.model, case.prompt, EXPECTED_OUTPUT)
            row: dict[str, Any] = {"number": n, "title": str(issue.get("title") or ""), "url": issue.get("html_url") or ""}
            if dry_run:
                rep.rows.append(row)
                continue
            answer, usd = ask(case.prompt)
            rep.cost_usd += usd
            if answer.get("error"):
                rep.errors[n] = str(answer["error"])
                continue
            row |= {**settle(case, answer, now=now, stale_days=cfg.stale_days, available_labels=label_allowlist),
                    "sha": case.sha, "dev": dev.tip, "at": now.isoformat(timespec="seconds"),
                    "paths": case.paths, "posted": False, "labelled": was.get("labelled") or "",
                    "ours": bool(was.get("ours")), "said": was.get("said") or {}}
            rep.rows.append(row)
            try:
                if rep.posting:
                    before = {k: row.get(k) for k in ("said", "labelled", "ours")}
                    _publish(call, slug, case, row, comments)
                    rep.posted += before != {k: row.get(k) for k in before}
            except Exception:
                rep.unposted += 1
                raise
            finally:
                was_all[str(n)] = row
                _write_state(out, state)
        except spend_ledger.BudgetExceeded as exc:
            rep.later.append(n)
            rep.errors[n] = str(exc)[:300]
            broke = True
            unvisited = {int(i["number"]) for i in ordered[idx + 1:]}
            break
        except Exception as exc:  # one issue failing never stops the others; reported and logged
            logger.exception("%s: issue #%s failed", NAME, n)
            rep.errors[n] = f"{type(exc).__name__}: {exc}"[:300]
            if rep.unposted >= 3 and not rep.posted:
                broke = True
                unvisited = {int(i["number"]) for i in ordered[idx + 1:]}
                break  # GitHub takes no write: the rest would be paid for and not said
    if not dry_run:
        if rep.rows or not rep.errors:
            numbers = {str(i["number"]) for i in issues}
            # one not read now (parked, closed, an epic again) may be back: what was said and labelled on it is kept
            state["issues"] = {k: v for k, v in was_all.items() if k in numbers or v.get("said") or v.get("labelled") or v.get("ours")}
        if rep.posting or not cfg.comment:  # a look with --list-only doesn't put off the run that posts
            stamp = now.isoformat(timespec="seconds")
            state["last_attempt_at"] = stamp
            next_deferred = set(rep.later) | (deferred & set(rep.errors))
            if broke:
                unposted = {int(r["number"]) for r in rep.rows if rep.posting and not r.get("posted")}
                next_deferred |= unposted | (deferred & unvisited)
            state["deferred"] = sorted(next_deferred)
            if not rep.later and not broke and (rep.rows or not rep.errors):
                state["last_run_at"] = stamp
        if (rep.rows or not rep.errors) or (rep.posting or not cfg.comment):
            _write_state(out, state)


def render(rep: Report, *, dry_run: bool = False) -> str:
    since = "first run" if rep.merged_since is None else f"{rep.merged_since} PR(s) merged since the last run"
    if rep.stopped:
        return f"{NAME} {rep.started_at}: read nothing: {rep.stopped}"
    lines = [f"{NAME} {rep.started_at}: {rep.open} open issue(s), {since}"]
    if dry_run and rep.rows:
        lines.append(f"  would read {len(rep.rows)}: " + " ".join(f"#{r['number']}" for r in rep.rows))
        lines.append(f"  dry run: about ${rep.expected_usd:.2f}, at most ${rep.most_usd:.2f}")
    elif rep.rows:
        lines.append(f"  read {len(rep.rows)}, {len(rep.closable)} closable, ${rep.cost_usd:.2f}"
                     + ("" if rep.posting else "; listed only, nothing posted"))
        for r in sorted(rep.rows, key=lambda r: VERDICTS.index(r["verdict"])):
            cat = f" [{r['closure_category']}]" if r.get("closure_category") else ""
            lines.append(f"  {r['verdict']:<6} #{r['number']}{cat} {r['title'][:90]}")
            if r["verdict"] != "open":
                lines.append(f"         {', '.join(r['evidence'])}: {r['summary']}")
            elif r.get("stale") and r.get("evidence_note"):
                lines.append(f"         {r['evidence_note']}")
            if r.get("suggested_labels"):
                lines.append(f"         suggested labels: {', '.join(r['suggested_labels'])}")
            lines += [f"         {r[k]}" for k in ("overruled", "note") if r.get(k)]
    lines += [f"  not read #{n}: {why}" for n, why in rep.epics.items()]
    if rep.later:
        lines.append("  later, past the run's cap: " + " ".join(f"#{n}" for n in rep.later))
    lines += [f"  failed #{n}: {why}" for n, why in rep.errors.items()]
    return "\n".join(lines)
