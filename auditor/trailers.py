"""Commit trailers for agent fixes (#73): machine-readable in git, readable in the PR.

An agent fix commit ends with one trailer block, the same convention as ``Co-Authored-By:``.
Trailers survive squash merges, show in ``git log``, and parse with ``git interpret-trailers``::

    Pack: pack-argus-lens-0a9ba5beb5
    Pack: pack-argus-lens-77c1d2e3f4
    Evidence: repro
    Class: path_traversal
    Agent: claude-code:claude-opus-5.5

* ``Pack`` (one line per pack the commit fixes): the key one. A revert of the commit then maps to
  exactly these packs.
* ``Evidence``: the kind ``validate_patch`` reported (repro, tests, test_only, non_code, waiver).
* ``Class``: the packs' finding class (#53), when they have one.
* ``Waiver``: the reason, when the fix went through on an ``evidence_waiver``.
* ``Agent``: who says they made the fix, as ``<tool>:<model>`` (``antigravity:gemini-4-neon``) or just
  ``<tool>``. A commit without one is read from a ``Co-Authored-By:`` line a known agent writes
  (:data:`CO_AUTHOR_AGENTS`). Display only: trust is credited to the agent whose own token validated the
  PR's diff (``merge_trust``, ``trust_metrics.attribute``), never to what a commit says (#546).

``Evidence`` and ``Class`` describe the commit as its author saw it. The pack store stays the
truth: the PR summary looks every pack up, so it shows the current status, class and evidence.
"""
from __future__ import annotations

import re
import subprocess
import unicodedata
from pathlib import Path
from typing import Any

from auditor.textio import LENIENT_TEXT

# The pack loop's last step. Every surface that hands an agent the loop (AGENTS.md, the awareness block, the MCP
# instructions, the work hand-off) says it in these words: test_pack_flow_ends_in_a_pr pins them together.
_PR_OPEN = ("Push the branch and open a PR into dev without asking (never main), titled with the pr-summary's title "
            "(the same as the commit's subject; never the finding's title), with the pr-summary markdown in its "
            "\"Audit packs\" section. Open it ready for review; open it as a draft only when the change touches auth, "
            "secrets, migrations, data deletion or another sensitive area, or when it waits on something (a test that "
            "can't run yet, evidence still unverified), and say in its body what it waits for, starting with a "
            "Draft: line (Draft: evidence, sensitive or blocked; the house rules, section 2). "
            "Once the PR is open, register it with your own agent token (MCP pr_opened, or POST /audit/prs/opened "
            "with the repo and the PR number). The server records who opened it from that token. Registering does "
            "not merge the PR and does not change merge trust.")
# What every text that offers a move says of its limit: without it agents, and the commands they gave their user, asked
# for a move the server refuses.
MOVE_LIMIT = ("A move to a repo with more readers (public, or opened to outside models, when this one isn't) is refused, and "
              "the refusal says what to do instead.")
PR_STEP = (_PR_OPEN + " Then take it to a result by the house rules at GET /audit/house-rules on the audit API: "
           "watch CI, fix red or label it needs-human with the reason and the way past it, resolve conflicts "
           "without asking, and once it is green merge only by asking the server (MCP merge_pr, or "
           "POST /audit/autonomy/merge) where GET /audit/autonomy/decide answers route.would_merge, "
           "never any other way.")
# The one statement of how an agent may not merge (#546): the house rules say it, and no agent-facing text names
# `gh pr merge` anywhere else (test_house_rules::test_no_agent_text_tells_an_agent_to_run_gh_pr_merge).
# The one statement of how an agent may not tag (#608): the house rules say it, and no agent-facing text names a way to
# make a tag (`git tag`, `gh release`, pushing tags) anywhere else (test_house_rules::test_no_agent_text_tells_an_agent_
# to_make_a_tag).
NO_OTHER_TAG = ("Never create, move, delete or push a `nightly-*` or `v*` tag yourself: no `git tag` pushed to the "
                "forge, no `git push --tags`, no `gh release create`, no tag or ref made through the GitHub API, even "
                "where your GitHub login would allow it.")
# When an agent may ask for a tag, as the tag route's auth allows it (#608): every surface that tells an agent about
# merging says this too (the house rules, AGENTS.md's flow, the MCP instructions).
TAG_RULE = ("Tags come only from the server's tag route (MCP tag_repo, POST /audit/autonomy/tag) under a person's tag "
            "grant; never make one yourself. The route takes your work token, but who asks decides nothing: it tags "
            "only where a person's live grant covers the repo at that level and every condition holds. Ask it only "
            "when a person or your task asks for a tag, after tag_decide answers would_tag; a refusal is the answer. "
            "You never need to ask after a merge: the nightly step asks every night for every granted repo.")
NO_OTHER_MERGE = ("Never merge any other way: no `gh pr merge` (with or without `--admin`), no bypass, no push to "
                  "`dev` or `main`, no change to a ruleset or the merge App's settings, even where your GitHub login "
                  "would allow it.")
# The same step for the unattended pack loop (#417): its session stops at the open PR, and the loop's CI pass
# follows CI, conflicts and needs-human, so its hand-off (``loop=1``) must not also tell it to watch CI.
LOOP_PR_STEP = (_PR_OPEN + " Then stop: don't watch CI or wait for it. The pack loop follows the PR's CI and "
                "conflicts itself and sends a session to fix it if it's red.")

KEYS = ("Pack", "Evidence", "Class", "Waiver", "Agent", "Co-Authored-By")
EVIDENCE_KINDS = ("repro", "property", "tests", "test_only", "non_code", "structure", "waiver")
# What each kind needs before validate_patch resolves a pack on it, in a line (the full rules: auditor/evidence.py).
# Shown on the trust policy page; test_trust_policy checks every kind has one.
EVIDENCE_NEEDS = {
    "repro": "A test in the patch that fails on dev and passes with the fix (not one that only fails for a name the "
             "patch adds). Bug and security packs that change code need it; it proves any other pack too, a docs or "
             "config fix included, where a touched project got lint alone.",
    "property": "Verification-target packs (#917): the patch adds or extends a non-trivial property-based or stateful "
                "model test (hypothesis / RuleBasedStateMachine, fast-check, proptest, rapid) covering the cited module "
                "with real assertions, and the test suite ran and passed.",
    "tests": "Other packs that change code: the project's tests ran and passed (lint alone, or all skipped, is not "
             "enough).",
    "test_only": "The patch changes only tests, and they ran and passed. Not for a bug or security pack that cites "
                 "code.",
    "non_code": "The patch changes only docs or config.",
    "structure": "Structural packs (module cycles, private imports) and shared-helper copies: the violation is on dev "
                 "and gone with the patch, and the tests ran.",
    "waiver": "A reason of 20+ characters why it can't be proven here (hardware, a live service). Recorded and "
              "counted: it never earns a promotion.",
}
_TRAILER_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9-]*)\s*:\s*(.*)$")
_PACK_RE = re.compile(r"^pack-[a-z0-9][a-z0-9-]*$")
# A finding pack's id anywhere in prose: the hash tells it from a word like "pack-loop".
PACK_ID_RE = re.compile(r"\bpack-[a-z0-9][a-z0-9-]*-[0-9a-f]{10}\b")
UNKNOWN_AGENT = "unknown"
# An agent id is a scope-key segment (``repo/class/agent``): never a "/", and short.
_AGENT_PART_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
# Co-author addresses only an agent writes, and the tool behind each. A person's address is
# never an agent, so it attributes nothing. ``None`` takes the model from the co-author's name.
CO_AUTHOR_AGENTS = {"noreply@anthropic.com": "claude-code", "cursoragent@cursor.com": "cursor"}
_CO_AUTHOR_RE = re.compile(r"^(.*?)\s*<([^>]+)>\s*$")


def parse(message: str) -> dict[str, list[str]]:
    """Trailers of a commit message, keyed by canonical name (``pack`` → ``Pack``).

    Like git, only the last paragraph counts, and only when every line in it is a trailer or an
    indented continuation of one. That way a body line such as "Note: see below" in the middle of
    the message is never read as a trailer."""
    paras = [p for p in re.split(r"\n\s*\n", (message or "").strip()) if p.strip()]
    if len(paras) < 2:  # a subject alone has no trailers
        return {}
    out: dict[str, list[str]] = {}
    last_key = ""
    lines = paras[-1].splitlines()
    parsed: list[tuple[str, str]] = []
    for line in lines:
        if line[:1] in (" ", "\t") and parsed:
            k, v = parsed[-1]
            parsed[-1] = (k, f"{v} {line.strip()}")
            continue
        m = _TRAILER_RE.match(line)
        if not m:
            return {}
        parsed.append((m.group(1), m.group(2).strip()))
    canon = {k.lower(): k for k in KEYS}
    for k, v in parsed:
        last_key = canon.get(k.lower(), k)
        out.setdefault(last_key, []).append(v)
    return out


def pack_ids(message: str) -> list[str]:
    """``Pack:`` trailer values that look like pack ids, in order, de-duplicated."""
    return list(dict.fromkeys(v for v in parse(message).get("Pack", []) if _PACK_RE.match(v)))


def _slug(text: str) -> str:
    """``Claude Opus 5.5`` → ``claude-opus-5.5``."""
    text = str(text or "").strip().lower()
    return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9._-]+", "-", text)).strip("-.")


# A Claude model id writes its version with a dash (``claude-opus-5-5``), its display name with a dot (``Claude Opus
# 5.5``). Both are one agent: the dotted form is the reference (the token store's ids, the Co-Authored-By line).
_CLAUDE_VERSION_RE = re.compile(r"^(claude-[a-z]+-\d+)-(\d{1,2})$")


def canonical_model(model: str) -> str:
    """The canonical model segment: slugged, provider dropped, a Claude version dotted (``claude-opus-5-5`` →
    ``claude-opus-5.5``). A dated snapshot id (``claude-sonnet-4-20250514``) is left as it is. Whoever hosts the
    model, it is one agent (``providers.model_name_of``): ``vertex_ai/claude-opus-5-5`` is ``claude-opus-5.5``."""
    from auditor.providers import model_name_of

    m = _slug(model_name_of(str(model or "")))
    return _CLAUDE_VERSION_RE.sub(r"\1.\2", m)


def agent_id(tool: str, model: str = "") -> str:
    """The canonical ``<tool>:<model>`` (or ``<tool>``). Raises ValueError for an id that can't be
    one: it is a scope-key segment, so a bad one would split or merge scopes. A LiteLLM model id
    drops its provider, and a Claude model id's version is dotted (``anthropic/claude-opus-4-5`` →
    ``claude-opus-4.5``), so a model id and its display name are one agent."""
    if "/" in str(tool):
        raise ValueError(f"not an agent id: {tool!r} (a tool name has no '/')")
    t, m = _slug(tool), canonical_model(model)
    if not _AGENT_PART_RE.match(t) or (m and not _AGENT_PART_RE.match(m)):
        raise ValueError(f"not an agent id: {tool!r} {model!r} (want <tool>[:<model>], letters, digits, . _ -)")
    return f"{t}:{m}" if m else t


def parse_agent(value: str) -> str:
    """An ``Agent:`` trailer value (or any stored agent id) as the canonical agent id, or "" when it can't be one.
    Every place that compares agent ids reads them through this, so ids stored before :func:`agent_id` dotted
    Claude versions (``claude-code:claude-opus-5-5``) are the same agent as the reference form."""
    if "/" in str(value or ""):
        return ""
    tool, _, model = str(value or "").strip().partition(":")
    try:
        return agent_id(tool, model)
    except ValueError:
        return ""


def agents(message: str) -> list[str]:
    """Who made the commit: its ``Agent:`` trailers, else the known agents among its
    ``Co-Authored-By:`` lines, in order. Empty when neither says (a person, or an unmarked agent)."""
    t = parse(message)
    explicit = [a for v in t.get("Agent", []) if (a := parse_agent(v))]
    if explicit:
        return list(dict.fromkeys(explicit))
    out = []
    for v in t.get("Co-Authored-By", []):
        m = _CO_AUTHOR_RE.match(v)
        tool = CO_AUTHOR_AGENTS.get(m.group(2).strip().lower()) if m else None
        if not tool:
            continue
        name = m.group(1).strip()
        model = name if tool == "claude-code" else ""  # "Claude Opus 5.5"; Cursor's name is just "Cursor"
        try:
            out.append(agent_id(tool, model))
        except ValueError:
            out.append(tool)
    return list(dict.fromkeys(out))


def _pack_facts(output_dir: str | Path, pack_id: str) -> dict[str, Any]:
    from auditor.agent_pack import load_pack
    from auditor.finding_class import pack_rel_path

    data = load_pack(output_dir, pack_id) or {}
    gov, ver = data.get("governance") or {}, data.get("verification") or {}
    ev = ver.get("evidence") or {}
    return {
        "id": pack_id, "found": bool(data),
        "title": (data.get("narrative") or {}).get("title", ""),
        "repo": (data.get("repo") or {}).get("name", ""),
        "status": data.get("status", ""),
        "class": (gov.get("finding_class") or {}).get("id") or "",
        "kind": str(data.get("kind") or ""),
        "file_path": pack_rel_path(data) if data else "",
        "class_parent": gov.get("class_parent") or "",
        "evidence": ev.get("kind") or "",
        "repro": list((ev.get("repro") or {}).get("repro") or [])[:3] if isinstance(ev.get("repro"), dict) else [],
        "waiver": ev.get("waiver") or "",
    }


def validate_pack_ids(ids: list[str]) -> list[str]:
    """Deduplicate and validate pack ids against ``_PACK_RE``; raises ValueError on invalid entries."""
    cleaned: list[str] = []
    bad: list[str] = []
    for raw in ids:
        i = str(raw or "").strip()
        if not i or not _PACK_RE.match(i):
            bad.append(str(raw or ""))
        elif i not in cleaned:
            cleaned.append(i)
    if bad:
        raise ValueError(f"not pack ids: {', '.join(bad)}")
    return cleaned


def render(output_dir: str | Path, ids: list[str], *, evidence: str = "", waiver: str = "", agent: str = "") -> str:
    """The trailer block for a commit fixing *ids*. *evidence* overrides what the packs record
    (the agent knows it from ``validate_patch`` before the pack is updated). *agent* is who made
    the fix (``<tool>[:<model>]``); a bad one raises ValueError rather than be dropped."""
    ids = validate_pack_ids([i for i in ids if i and i.strip()])
    facts = [_pack_facts(output_dir, i) for i in ids]
    lines = [f"Pack: {i}" for i in ids]
    kinds = list(dict.fromkeys([evidence] if evidence else [f["evidence"] for f in facts if f["evidence"]]))
    if evidence and evidence not in EVIDENCE_KINDS:
        raise ValueError(f"evidence must be one of {', '.join(EVIDENCE_KINDS)}")
    lines += [f"Evidence: {k}" for k in kinds]
    lines += [f"Class: {c}" for c in dict.fromkeys(f["class"] for f in facts if f["class"])]
    waiver = " ".join(waiver.split())  # a blank one is no waiver: the pack's recorded reason stands instead
    reason = waiver or next((f["waiver"] for f in facts if f["waiver"]), "")
    if reason:
        lines.append(f"Waiver: {' '.join(reason.split())}")
    if agent.strip():
        aid = parse_agent(agent)
        if not aid:
            raise ValueError(f"not an agent id: {agent[:60]!r} (want <tool>[:<model>], e.g. antigravity:gemini-4-neon)")
        lines.append(f"Agent: {aid}")
    return "\n".join(lines)


def summary_markdown(output_dir: str | Path, ids: list[str]) -> str:
    """The visible PR-body section: one row per pack, looked up in the pack store. Packs are named by
    id, never linked: a PR body is public, and the audit API's base URL is a private host (#128). Finding
    titles and test ids are scanned-repo text, quoted as code spans that can't leave their cell (:func:`code_span`)."""
    ids = list(dict.fromkeys(ids))
    if not ids:
        return "### Audit packs\n\nThis PR fixes no audit packs."
    from auditor import secret_screen

    def cell(text: str, limit: int = 90) -> str:
        # pasted into a PR body, which leaves the host (#759 task 3): screened before the cell cuts, joins or escapes
        # it, so a value cut at the limit is never quoted in part
        return _cell(secret_screen.redact(str(text or ""), where="pack summary"), limit)

    rows = ["### Audit packs", "", "| Pack | Class | Evidence | Status |", "|---|---|---|---|"]
    for i in ids:
        f = _pack_facts(output_dir, i)
        name = cell(i, 120)
        if not f["found"]:
            rows.append(f"| {name} | | | not found |")
            continue
        ev = f["evidence"] or "none yet"
        if f["repro"]:
            ev += " (" + ", ".join(cell(t, 200) for t in f["repro"]) + ")"
        rows.append(f"| {name} {cell(f['title'])} | {f['class'] or ''} | {ev} | {f['status']} |")
    rows += ["", "<sub>From the commits' `Pack:` trailers (ai-code-auditor #73).</sub>"]
    return secret_screen.redact("\n".join(rows), where="pack summary")


# A pack fix's PR title and commit subject (#311): built only from facts the server holds, never from the finding's
# title (scanned-repo text, which goes in the PR body as a code span instead, :func:`code_span`).
PR_TITLE_CHARS = 72
MIXED = "mixed"  # in the class's place when the packs of one fix aren't all of one class
_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")  # a taxonomy class id or a pack kind
_PATH_UNSAFE = re.compile(r"[^A-Za-z0-9._/+-]+")  # no "@": a path part never reads as a mention
# the shape pr_title gives, so a caller can trust a title the server sent: ``<verb>(<class>): ...``, one line
_PR_TITLE_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}\([a-z][a-z0-9_]{0,39}\):[ A-Za-z0-9._/+\-\[\]…]*$")
# control, format (bidi, zero-width, BOM) and line/paragraph separator characters: a code span on one line shows
# them as nothing, or reorders what follows
_CONTROL_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def _visible(text: str) -> str:
    """*text* with every control or format character a space."""
    return "".join(" " if unicodedata.category(ch) in _CONTROL_CATEGORIES else ch for ch in text)


def _rel_path(file_path: str, repo: str = "") -> str:
    """*file_path* relative to its repo (a pack may hold the mirror's absolute path), in path characters only."""
    fp = str(file_path or "").replace("\\", "/")
    if fp.startswith("/") and repo and (i := fp.find(f"/{repo}/")) >= 0:  # only an absolute path: a relative one
        fp = fp[i + len(repo) + 2:]  # is the repo's already, and may hold a directory named like the repo
    elif fp.startswith("/"):
        fp = fp.rsplit("/", 1)[-1]  # an absolute path outside the repo: never a host path in a PR title
    fp = _PATH_UNSAFE.sub("_", fp).strip("_")
    while fp.startswith(("./", "/")):
        fp = fp.removeprefix("./").lstrip("/")
    return fp


def _middle_cut(text: str, limit: int) -> str:
    """*text* cut to *limit* by dropping its middle (a path's file name is at its end)."""
    if len(text) <= limit:
        return text
    if limit < 2:
        return text[:max(limit, 0)]
    head = (limit - 1) // 3
    return text[:head] + "…" + text[len(text) - (limit - 1 - head):]


def pack_suffix(pack_id: str) -> str:
    """The last segment of a pack id (its digest), which names it in a title without matching a full pack id."""
    return re.sub(r"[^a-z0-9]", "", str(pack_id or "").lower().rsplit("-", 1)[-1])[:12]


def _fit_title_parts(verb: str, cls: str, suffix: str) -> tuple[str, str, str]:
    """*verb*, *cls* and *suffix* shortened so ``verb(cls): [suffix]`` fits in :data:`PR_TITLE_CHARS`.

    The path is cut separately and gets only the room left. A long ``+N`` gives way before the pack digest,
    then the class, then the verb; each ident keeps one character so the title keeps its shape (#311)."""
    def over(v: str, c: str, s: str) -> int:
        tail = len(s) + 3 if s else 0  # " [" + s + "]"
        return len(v) + len(c) + 4 + tail - PR_TITLE_CHARS  # "v(c): "

    if suffix and over(verb, cls, suffix) > 0 and "+" in suffix:
        suffix = suffix.split("+", 1)[0]
    extra = over(verb, cls, suffix)
    if extra > 0 and suffix:
        suffix = suffix[:max(0, len(suffix) - extra)]
        extra = over(verb, cls, suffix)
    if extra > 0:
        cut = min(extra, max(0, len(cls) - 1))
        cls = cls[:len(cls) - cut]
        extra -= cut
    if extra > 0:
        cut = min(extra, max(0, len(verb) - 1))
        verb = verb[:len(verb) - cut]
    return verb, cls, suffix


def pr_title(*, pack_ids: list[str], finding_class: str = "", kind: str = "", file_path: str = "", repo: str = "",
             verb: str = "fix") -> str:
    """``<verb>(<class>): <path> [<pack suffix>]``, at most :data:`PR_TITLE_CHARS` characters (#311).

    Every part is a server-side fact: the class is a taxonomy id (else the pack's kind, else ``pack``), the path is
    the finding's file relative to its repo in path characters only (its middle cut when long), and the suffix is the
    pack id's last segment (``+N`` for N more packs). A verb, class or suffix long enough that those fixed parts pass
    the cap is shortened (the suffix first) so the total still holds. The finding's title never goes in. The path is
    still the scanned repo's own names: it can't break the line, add a trailer or a mention, but its words are the repo's."""
    ids = [i for i in dict.fromkeys(str(x).strip() for x in pack_ids) if i]
    cls = next((c for c in (finding_class, kind) if _IDENT_RE.match(str(c or ""))), "pack")
    verb = verb if _IDENT_RE.match(verb) else "fix"
    suffix = pack_suffix(ids[0]) if ids else ""
    if len(ids) > 1:
        suffix += f"+{len(ids) - 1}"
    # A 40-character verb and class, or a long "+N", make head+tail longer than the cap. Shorten them before the
    # path gets a budget, and never hand _middle_cut a negative room (#311).
    verb, cls, suffix = _fit_title_parts(verb, cls, suffix)
    head, tail = f"{verb}({cls}): ", f" [{suffix}]" if suffix else ""
    path = _rel_path(file_path, repo) or (f"{len(ids)} packs" if len(ids) > 1 else "")
    room = max(0, PR_TITLE_CHARS - len(head) - len(tail))
    return ((head + _middle_cut(path, room)).rstrip() + tail)[:PR_TITLE_CHARS]


def pack_found(output_dir: str | Path, pack_id: str) -> bool:
    """Whether *pack_id* is in the pack store."""
    return bool(_pack_facts(output_dir, pack_id)["found"])


def pack_pr_title(output_dir: str | Path, ids: list[str]) -> str:
    """:func:`pr_title` for a fix of *ids*, from the pack store: the class and the file when all the packs share
    them, else :data:`MIXED` for the class and the pack count for the file. A pack without a class counts as its
    kind, so one classified pack never names a fix of unclassified ones."""
    facts = [f for f in (_pack_facts(output_dir, i) for i in dict.fromkeys(ids)) if f["found"]]
    classes = list(dict.fromkeys(f["class"] or f["kind"] for f in facts))
    paths = list(dict.fromkeys(f["file_path"] for f in facts))
    return pr_title(pack_ids=list(ids), finding_class=MIXED if len(classes) > 1 else "".join(classes),
                    file_path=paths[0] if len(paths) == 1 else "",
                    repo=facts[0]["repo"] if facts else "")


def is_pr_title(text: Any) -> bool:
    """Whether *text* has :func:`pr_title`'s shape: one line of at most :data:`PR_TITLE_CHARS` characters."""
    return isinstance(text, str) and len(text) <= PR_TITLE_CHARS and bool(_PR_TITLE_RE.match(text))


def code_span(text: str, limit: int = 90, *, table: bool = True) -> str:
    """Pack-store text (a finding title, a test id) as one code span (#311), by default in one table cell.

    The PR body is pasted by agents and read on GitHub, so it can't hold an untrusted-data block: the text goes in as
    quoted code instead. It is one line (no fence or heading can start), cut to *limit*, its pipes escaped in a
    *table* (so it can't add a cell or a row; outside one GitHub would show the backslash), and the span's backtick
    run is longer than any run inside (so the text can't close it early)."""
    text = " ".join(_visible(str(text or "")).split())[:limit]
    if not text:
        return ""
    ticks = "`" * (max((len(r) for r in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if text[0] == "`" or text[-1] == "`" else ""
    return f"{ticks}{pad}{text.replace('|', chr(92) + '|') if table else text}{pad}{ticks}"


_cell = code_span


def range_pack_ids(repo_path: str | Path, rev_range: str) -> list[str]:
    """Pack ids from the trailers of every commit in *rev_range* (e.g. ``origin/dev..HEAD``)."""
    # A value such as --output=/path would be read as an option: refuse it, and end the options
    # before the range so it can only ever be a revision.
    if not rev_range or rev_range.startswith("-"):
        raise ValueError(f"not a revision range: {rev_range[:60]!r}")
    r = subprocess.run(["git", "log", "--format=%B%x1e", "--end-of-options", rev_range, "--"], cwd=repo_path,
                       capture_output=True, timeout=60, check=False, **LENIENT_TEXT)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[:300] or f"git log {rev_range} failed")
    out: list[str] = []
    for msg in r.stdout.split("\x1e"):
        out += pack_ids(msg)
    return list(dict.fromkeys(out))


def issue_fields(body: str) -> dict[str, str]:
    """Answers from an issue filed with the audit-finding form: GitHub renders each field as
    ``### <label>`` followed by the answer (``_No response_`` when left empty)."""
    out: dict[str, str] = {}
    for m in re.finditer(r"^### (.+?)\s*\n(.*?)(?=^### |\Z)", body or "", re.MULTILINE | re.DOTALL):
        val = m.group(2).strip()
        out[m.group(1).strip()] = "" if val == "_No response_" else val
    return out


CLAUDE_CODE_TOOL = "claude-code"  # the tool part of a Claude Code session's agent id


def agent_for(model: str, harness: str = "") -> str:
    """The agent id a session on *model* run in *harness* signs and is credited as (``claude-sonnet-5-5`` in Claude
    Code → ``claude-code:claude-sonnet-5.5``, ``xai/grok-4.7`` in the fix loop → ``fix-loop:grok-4.7``): autonomy
    earns and loses levels per agent, so each model must sign as itself. Every agent starts at autonomy's ``default``
    and moves by the same rules, whatever its provider. Here, not in ``pack_loop``, so ``comparisons`` checks its
    arms without a cycle.

    The tool part is the *harness* that ran the session, which the code launching it passes (:func:`harness_for`):
    a Claude model run in the fix loop is ``fix-loop:claude-…``, never Claude Code's agent, whose track record it
    didn't earn. The model part ignores the host (#571): ``vertex_ai/claude-opus-5-5`` is ``claude-opus-5.5``. With
    no *harness* (an old run-log row, a model named without its session) the tool is inferred from who made the
    model, as every id before the harness was passed was: a Claude or local model's is ``claude-code``, whoever hosts
    it, and any other maker's, known or not, ``fix-loop``."""
    from auditor.providers import OUTSIDE_TOOL, is_outside_maker

    tool = harness or (OUTSIDE_TOOL if is_outside_maker(model) else CLAUDE_CODE_TOOL)
    return agent_id(tool, model)


def harness_for(model: str) -> str:
    """The harness the pack loop runs a session on *model* in: the fix loop (:mod:`auditor.fix_loop`) for a model
    hosted outside Anthropic or on our own hardware (``providers.runs_in_fix_loop``: the host decides, so
    ``vertex_ai/claude-…`` is the fix loop's), Claude Code otherwise. The pack loop launches by this, and names the session's agent by it."""
    from auditor.providers import OUTSIDE_TOOL, runs_in_fix_loop

    return OUTSIDE_TOOL if runs_in_fix_loop(model) else CLAUDE_CODE_TOOL


def session_agent(model: str) -> str:
    """The agent a pack-loop session on *model* runs as: :func:`agent_for` in the harness :func:`harness_for` picks.
    What the pack loop launches as, and what anything predicting its sessions (comparison arms, model tiers, token
    scopes) names."""
    return agent_for(model, harness_for(model))
