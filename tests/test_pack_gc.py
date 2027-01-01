"""Pack GC (#67): stale open finding packs close as obsolete; a re-found issue reopens its pack."""
from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import pack_gc
from auditor import trust_metrics as tm
from auditor.agent_pack import emit_packs_from_findings, load_pack, update_pack_status
from auditor.contracts import Finding
from auditor.pack_gc import Mirror, cited_core, code_still_there, plan

T0 = datetime(2026, 11, 1, tzinfo=UTC)
NOW = T0 + timedelta(days=5)


def at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def snippet(start: int, lines: list[str]) -> str:
    return "\n".join(f"{start + i:>5}| {ln}" for i, ln in enumerate(lines))


CODE = ["def add(a, b):", "    total = a - b  # bug", "    log(total)", "    return total", ""]


def pack(pid: str, *, kind: str = "nightly", status: str = "open", path: str = "app/calc.py", line: int = 2,
         title: str = "add subtracts instead of adding", seen: float = 0, snip: str | None = None,
         repo: str = "x", **gov) -> tm.PackView:
    return tm.pack_view({
        "work_item_id": pid, "kind": kind, "status": status, "repo": {"name": repo},
        "location": {"file_path": path, "line": line, "code_snippet": snippet(1, CODE) if snip is None else snip},
        "narrative": {"title": title}, "provenance": {"detected_at": at(seen).isoformat(), "run_id": "r0"},
        "governance": gov,
    })


def scan(run: str, hours: float, findings: list[tuple[str, str, int]] = (), repo: str = "x") -> tm.Scan:
    return tm.Scan(run_id=run, repo=repo, at=at(hours),
                   findings=[{"path": p, "title": t, "line": ln, "type": "bug"} for p, t, ln in findings])


class FakeMirror(Mirror):
    def __init__(self, files: dict[str, list[str]], changes: dict[str, datetime] | None = None,
                 old: dict[str, list[str]] | None = None):
        self.path, self.ref = Path("/m"), "origin/dev"
        self._files, self._text = set(files), dict(files)
        self._changes = changes or {}
        self._old = old or {}  # the text at a wontfix decision, where it differs from now

    def lines_at(self, path: str, when: datetime) -> list[str] | None:
        return self._old.get(path, self._text.get(path))

    def last_change(self, path: str) -> datetime | None:
        return self._changes.get(path)

    def last_landed(self, path: str) -> datetime | None:
        return self._changes.get(path)

    def lines(self, path: str) -> list[str] | None:
        return self._text.get(path)  # a real mirror's git show fails for a file that isn't there


FIXED = ["def add(a, b):", "    return a + b", ""]


def ids(result: dict) -> dict[str, str]:
    return {c.pack_id: c.rule for c in result["closures"]}


# ── cited code ───────────────────────────────────────────────────────────────

def test_cited_core_and_search() -> None:
    core = cited_core(snippet(1, CODE), 2)
    assert core == ["def add(a, b):", "total = a - b # bug", "log(total)", "return total"]
    moved = ["# header", "", "", *CODE]  # same code further down, blank lines around: still there
    assert code_still_there(core, moved) and not code_still_there(core, FIXED)
    assert cited_core(snippet(1, ["}", ")", "", "]"]), 2) == []  # nothing distinctive to look for
    assert cited_core("no numbered lines here", 2) == []


# ── rules ────────────────────────────────────────────────────────────────────

def test_file_gone_closes_any_open_finding_pack_including_ask() -> None:
    m = {"x": FakeMirror({"other.py": ["x"]})}
    r = plan([pack("n"), pack("a", kind="ask"), pack("d", kind="diff_audit")], [], m, now=NOW)
    assert ids(r) == {"n": "file_gone", "a": "file_gone", "d": "file_gone"}


@pytest.mark.parametrize("stored", [
    "x/app/calc.py",              # the repo was configured with a relative path
    "./x/app/calc.py",
    "/srv/checkout/app/calc.py",  # the checkout isn't named after the repo
    "/srv/x/ws/x/app/calc.py",    # the repo's name comes up earlier in the path
])
@pytest.mark.parametrize("status", ["open", "wontfix"])
def test_a_path_that_cannot_be_anchored_is_not_a_deleted_file(stored: str, status: str) -> None:
    packs = [pack("p", path=stored, status=status)]
    live = plan(packs, [], {"x": FakeMirror({"app/calc.py": CODE})}, now=NOW)
    assert ids(live) == {}
    gone = plan(packs, [], {"x": FakeMirror({"other.py": CODE})}, now=NOW)
    assert list(ids(gone)) == ["p"]


def test_an_anchored_path_still_closes_when_only_its_name_matches() -> None:
    packs = [pack("p", path="/m/x/app/calc.py")]
    assert ids(plan(packs, [], {"x": FakeMirror({"calc.py": CODE})}, now=NOW)) == {"p": "file_gone"}


def test_nightly_pack_closes_after_n_consecutive_misses() -> None:
    m = {"x": FakeMirror({"app/calc.py": CODE}, {"app/calc.py": at(0)})}  # last changed before it was seen
    p = pack("n", seen=1)
    two = [scan("s1", 10), scan("s2", 20)]
    assert ids(plan([p], two, m, now=NOW, misses=3, unchanged_misses=3)) == {}
    three = [*two, scan("s3", 30)]
    r = plan([p], three, m, now=NOW, misses=3, unchanged_misses=3)
    assert ids(r) == {"n": "not_rescanned"} and "detector drift" in r["closures"][0].reason
    # reported in any of the last three: stays open
    hit = [scan("s1", 10), scan("s2", 20, [("app/calc.py", "add subtracts instead of adding", 2)]), scan("s3", 30)]
    assert ids(plan([p], hit, m, now=NOW, misses=3, unchanged_misses=3)) == {}


def test_a_scan_miss_alone_never_closes_a_pack_whose_file_is_unchanged() -> None:
    """#656: with its file unchanged since it was last seen, the scan's silence is the model's, not the code's. It
    closes once the cited lines are gone, or after unchanged_misses silent scans in a row, not after misses."""
    unchanged = {"x": FakeMirror({"app/calc.py": CODE}, {"app/calc.py": at(0)})}
    p = pack("n", seen=1)
    silent = [scan(f"s{i}", 10 * i) for i in range(1, 11)]
    assert ids(plan([p], silent[:3], unchanged, now=NOW, misses=3)) == {}
    assert ids(plan([p], silent[:9], unchanged, now=NOW, misses=3, unchanged_misses=10)) == {}
    r = plan([p], silent, unchanged, now=NOW, misses=3, unchanged_misses=10)
    assert ids(r) == {"n": "not_rescanned"} and "last 10 nightly scans" in r["closures"][0].reason
    assert "detector drift" in r["closures"][0].reason
    reported = [*silent[:5], scan("hit", 55, [("app/calc.py", "add subtracts instead of adding", 2)]), *silent[5:]]
    assert ids(plan([p], reported, unchanged, now=NOW, misses=3, unchanged_misses=10)) == {}  # not 10 in a row
    assert ids(plan([p], silent[:3], {}, now=NOW, misses=3)) == {}  # history unknown: as unchanged

    # The code really is gone: the usual misses are enough.
    gone = {"x": FakeMirror({"app/calc.py": FIXED}, {"app/calc.py": at(0)})}
    r = plan([p], silent[:3], gone, now=NOW, misses=3)
    assert ids(r) == {"n": "not_rescanned"} and "cited lines around L2 are gone" in r["closures"][0].reason
    changed_gone = {"x": FakeMirror({"app/calc.py": FIXED}, {"app/calc.py": at(5)})}
    assert ids(plan([p], silent[:3], changed_gone, now=NOW, misses=3)) == {"n": "not_rescanned"}


def test_a_changed_file_that_still_holds_the_cited_lines_waits_like_an_unchanged_one() -> None:
    """#656 extended: a change elsewhere in the file doesn't make the scan's silence about these lines mean more.
    While the cited lines are on dev the pack waits for unchanged_misses; a pack whose lines can't be checked
    (no snippet, or an unreadable file whose cited lines cannot be verified) still closes at misses when its
    file changed."""
    changed = {"x": FakeMirror({"app/calc.py": ["# new header", *CODE]}, {"app/calc.py": at(5)})}
    p = pack("n", seen=1)
    silent = [scan(f"s{i}", 10 * i) for i in range(1, 11)]
    assert ids(plan([p], silent[:3], changed, now=NOW, misses=3)) == {}
    assert ids(plan([p], silent[:9], changed, now=NOW, misses=3, unchanged_misses=10)) == {}
    r = plan([p], silent, changed, now=NOW, misses=3, unchanged_misses=10)
    assert ids(r) == {"n": "not_rescanned"} and "last 10 nightly scans" in r["closures"][0].reason
    assert "cited lines are still there" in r["closures"][0].reason

    unchecked = pack("u", seen=1, snip="")  # nothing to look for: the old rule
    r = plan([unchecked], silent[:3], changed, now=NOW, misses=3)
    assert ids(r) == {"u": "not_rescanned"} and "the file changed since" in r["closures"][0].reason
    unreadable = {"x": FakeMirror({"app/calc.py": CODE}, {"app/calc.py": at(5)})}
    unreadable["x"]._text = {}  # listed, but its text can't be read
    # Unreadable is the no-snippet case: the pack has a snippet, but the cited lines cannot be verified, so a
    # file change is the best evidence and the pack closes at misses rather than waiting for unchanged_misses.
    r = plan([p], silent[:3], unreadable, now=NOW, misses=3)
    assert ids(r) == {"n": "not_rescanned"} and "the file changed since" in r["closures"][0].reason
    assert "cited lines" not in r["closures"][0].reason


def test_changed_file_rule_documents_the_unreadable_case_it_asserts() -> None:
    """The changed-file rule's docstring must name the unreadable branch its last assertion locks, or a
    regression in that handling can pass for a reason the docstring never states."""
    doc = test_a_changed_file_that_still_holds_the_cited_lines_waits_like_an_unchanged_one.__doc__ or ""
    assert "unreadable" in doc and "cannot be verified" in doc
    assert "no snippet" in doc and "closes at misses" in doc


def test_not_rescanned_says_when_the_file_changed() -> None:
    m = {"x": FakeMirror({"app/calc.py": CODE}, {"app/calc.py": at(15)})}
    r = plan([pack("n", seen=1, snip="")], [scan("s1", 10), scan("s2", 20), scan("s3", 30)], m, now=NOW, misses=3)
    assert "the file changed since" in r["closures"][0].reason


def test_code_changed_needs_a_silent_scan_for_scanned_files() -> None:
    m = {"x": FakeMirror({"app/calc.py": FIXED})}
    d = pack("d", kind="diff_audit", seen=1)
    assert ids(plan([d], [], m, now=NOW)) == {}  # code gone, but no nightly scan has looked since
    assert ids(plan([d], [scan("s1", 10)], m, now=NOW)) == {"d": "code_changed"}
    reported = [scan("s1", 10, [("app/calc.py", "add subtracts instead of adding", 2)])]
    assert ids(plan([d], reported, m, now=NOW)) == {}
    # code still there (merely moved): never closed on the scan's silence alone
    moved = {"x": FakeMirror({"app/calc.py": ["# moved", *CODE]})}
    assert ids(plan([d], [scan("s1", 10), scan("s2", 20), scan("s3", 30)], moved, now=NOW)) == {}


def test_code_changed_in_a_file_the_scanner_never_reads() -> None:
    doc = ["## Config", "Set AUDIT_API_ALLOWED_HOSTS=* to allow any host", "and restart.", ""]
    p = pack("d", kind="diff_audit", path="docs/config.md", line=2, snip=snippet(1, doc), seen=1)
    m = {"x": FakeMirror({"docs/config.md": ["## Config", "Hosts must be listed explicitly.", ""]})}
    r = plan([p], [], m, now=NOW)
    assert ids(r) == {"d": "code_changed"} and "doesn't read" in r["closures"][0].reason
    assert pack_gc.nightly_covers("src/a.py") and not pack_gc.nightly_covers("docs/config.md")
    assert not pack_gc.nightly_covers("web/node_modules/x/index.js")


def test_nightly_covers_ignores_ancestor_dirs_outside_repo_root() -> None:
    assert pack_gc.nightly_covers("/srv/build/ai-code-auditor/auditor/pack_gc.py",
                                  repo_root="/srv/build/ai-code-auditor")
    assert not pack_gc.nightly_covers("/srv/build/ai-code-auditor/dist/bundle.js",
                                      repo_root="/srv/build/ai-code-auditor")
    assert pack_gc.nightly_covers("/srv/build/ai-code-auditor/auditor/pack_gc.py",
                                  repo="ai-code-auditor")
    assert not pack_gc.nightly_covers("/srv/build/ai-code-auditor/build/gen.py",
                                      repo="ai-code-auditor")


def test_nightly_covers_outside_repo_root_without_repo_does_not_match_ancestors() -> None:
    """A path not under repo_root, and no repo name, is not covered.

    ``relative_to`` raises. Absolute parts used to decide: ``/tmp/.../app.py`` looked covered,
    while ``/srv/build/.../app.py`` looked ignored because of the ancestor ``build``. Ancestors
    are not matched; both are not covered.
    """
    assert not pack_gc.nightly_covers("/tmp/workspace/src/app.py", repo_root="/var/mirrors/unrelated")
    assert not pack_gc.nightly_covers("/srv/build/ai-code-auditor/auditor/pack_gc.py",
                                      repo_root="/var/mirrors/unrelated")


def test_diff_audit_ttl_and_ask_never_expires() -> None:
    m = {"x": FakeMirror({"app/calc.py": CODE})}
    old = NOW + timedelta(days=40)
    r = plan([pack("d", kind="diff_audit"), pack("a", kind="ask"), pack("n")], [], m, now=old, ttl_days=30)
    assert ids(r) == {"d": "expired"}


def test_invariants_packs_expire_like_a_diff_review() -> None:
    """#657: an invariants pack (its producer retired, #416, and no file) is a one-off review nothing re-detects, so
    it stayed open for good. It closes at the TTL, from open only."""
    m = {"x": FakeMirror({"app/calc.py": CODE})}
    packs = [pack("i", kind="invariants", path="", snip=""),
             pack("iw", kind="invariants", path="", snip="", status="wontfix"),
             pack("ic", kind="invariants", path="", snip="", status="claimed"),
             pack("arch", kind="architecture", path="", snip="")]
    assert ids(plan(packs, [], m, now=NOW, ttl_days=30)) == {}  # within the TTL
    r = plan(packs, [], m, now=NOW + timedelta(days=40), ttl_days=30)
    assert ids(r) == {"i": "expired"}


def test_security_packs_never_expire() -> None:
    """A conductor security pack (a CVE) stays open however long nothing re-detects it; only its file going away
    closes it."""
    m = {"x": FakeMirror({"app/calc.py": CODE})}
    packs = [pack("s", kind="security"), pack("snf", kind="security", path="", snip="")]
    assert ids(plan(packs, [], m, now=NOW + timedelta(days=400), ttl_days=30)) == {}
    assert ids(plan(packs, [], {"x": FakeMirror({})}, now=NOW, ttl_days=30)) == {"s": "file_gone"}


def test_only_open_finding_packs_are_considered() -> None:
    m = {"x": FakeMirror({})}  # every file gone
    packs = [pack(f"s-{st}", status=st) for st in ("claimed", "in_progress", "unverified", "resolved")]
    packs += [pack("w", kind="world_model"), pack("arch", kind="architecture"), pack("dup", duplicate_of="s-claimed")]
    r = plan(packs, [], m, now=NOW)
    assert ids(r) == {} and r["open_considered"] == 0


# ── wontfix ──────────────────────────────────────────────────────────────────

def test_wontfix_is_kept_while_its_code_is_there() -> None:
    """The decision is what keeps a re-found false positive closed: no rescans, age or moved code ends it."""
    moved = {"x": FakeMirror({"app/calc.py": ["# moved", *CODE]}, {"app/calc.py": at(0)})}
    silent = [scan(f"s{i}", 10 * i) for i in range(1, 6)]
    packs = [pack("n", status="wontfix", seen=1), pack("d", kind="diff_audit", status="wontfix", seen=1),
             pack("a", kind="ask", status="wontfix", seen=1, snip=snippet(1, ["gone()"]))]
    r = plan(packs, silent, moved, now=NOW + timedelta(days=400), misses=3, ttl_days=30)
    assert ids(r) == {} and r["wontfix_considered"] == 3
    assert ids(plan(packs, silent, {}, now=NOW, misses=3)) == {}  # no mirror: nothing to judge by


def test_wontfix_closes_when_its_code_is_gone() -> None:
    gone = {"x": FakeMirror({"other.py": ["x"]})}
    r = plan([pack("n", status="wontfix"), pack("a", kind="ask", status="wontfix")], [], gone, now=NOW)
    assert ids(r) == {"n": "wontfix_file_gone", "a": "wontfix_file_gone"}
    assert {c.from_status for c in r["closures"]} == {"wontfix"}

    fixed = {"x": FakeMirror({"app/calc.py": FIXED})}
    w = pack("n", status="wontfix", seen=1)
    assert ids(plan([w], [], fixed, now=NOW)) == {}  # code gone, but no scan has looked since
    assert ids(plan([w], [scan("s1", 10)], fixed, now=NOW)) == {"n": "wontfix_code_changed"}
    reported = [scan("s1", 10, [("app/calc.py", "add subtracts instead of adding", 2)])]
    assert ids(plan([w], reported, fixed, now=NOW)) == {}
    ask = pack("a", kind="ask", status="wontfix", seen=1)
    assert ids(plan([ask], [scan("s1", 10)], fixed, now=NOW)) == {}  # filed by a person: file_gone only


def decided(pid: str, note: str, hours: float = 2, **kw) -> tm.PackView:
    p = pack(pid, status="wontfix", seen=1, **kw)
    p.history = [{"status": "wontfix", "note": note, "at": at(hours).isoformat()}]
    return p


def test_cited_files_resolve_to_one_repo_file_or_nothing() -> None:
    files = {"app/calc.py", "app/controls.py", "src/a/util.py", "src/b/util.py", "docs/x.md"}
    note = ("Not caller-supplied: controls.py:330-331 builds it; see app/calc.py:2, util.py, "
            "https://github.com/o/r/blob/dev/app/controls.py and missing.py")
    assert pack_gc.cited_files(note, files, own="app/calc.py") == ["app/controls.py"]  # own file, ambiguous, absent out
    assert pack_gc.cited_files("src/a/util.py is the only caller", files, own="") == ["src/a/util.py"]
    assert pack_gc.cited_files("", files, own="") == []
    tests = {"tests/test_calc.py", "web/src/lib/scan.test.ts", "app/controls.py"}
    assert pack_gc.cited_files("tests/test_calc.py pins it; scan.test.ts too; controls.py", tests, own="") == \
        ["app/controls.py"]


def test_note_names_ignores_a_backticked_file_name_or_host() -> None:
    """A backticked file name or host names no code: the dotted-suffix filter the un-backticked branch applies
    applies to ticks too, so the extension is not collected as a code name."""
    assert pack_gc.note_names("the sample in `samples.rst` is intentional") == set()
    assert pack_gc.note_names("the lookup of `api.example.com` is not user data") == set()
    assert pack_gc.note_names("see `example.org` for the host") == set()
    assert pack_gc.note_names("Already handled: `x200` guards `controls.rst`") == {"x200"}
    assert pack_gc.note_names("`Provenance._frame_and_art` reads it") == {"Provenance", "_frame_and_art"}


def test_a_backticked_host_in_a_reason_does_not_reopen_its_pack() -> None:
    """The leaked suffix ("net" out of `example.net`) matched a line of the cited file and reopened the pack on a
    change that says nothing about the reason."""
    old = ["def sanitise(v):", "    net = clean(v)", "    return net", ""]
    cited = ["def sanitise(v):", "    net = scrub(v)", "    return net", ""]
    later = {"x": FakeMirror({"app/calc.py": CODE, "app/controls.py": cited}, {"app/controls.py": at(5)},
                             old={"app/controls.py": old})}
    note = "False positive: `example.net` is a host, not a call; controls.py sanitises it"
    assert ids(plan([decided("w", note)], [], later, now=NOW)) == {}


CONTROLS = [f"x{i} = {i}" for i in range(1, 341)]  # app/controls.py at the decision: line 330 is "x330 = 330"


def controls(*edits: int) -> list[str]:
    return [f"x{i} = 0" if i in edits else ln for i, ln in enumerate(CONTROLS, 1)]


def test_wontfix_reopens_when_a_file_its_reason_cites_changed_since() -> None:
    """A reason resting on another file is looked at again when the lines it cites there change, not on a
    calendar."""
    files = {"app/calc.py": CODE, "app/controls.py": controls(330)}
    note = "False positive: controls.py:330 validates the value before calling add"
    later = {"x": FakeMirror(files, {"app/controls.py": at(5)}, old={"app/controls.py": CONTROLS})}
    r = plan([decided("w", note)], [], later, now=NOW)
    assert ids(r) == {"w": "wontfix_reason_changed"}
    [c] = r["closures"]
    assert (c.from_status, c.to_status) == ("wontfix", "open")
    assert "app/controls.py:330 changed on origin/dev" in c.reason and note in c.reason

    before = {"x": FakeMirror(files, {"app/controls.py": at(1)})}
    assert ids(plan([decided("w", note)], [], before, now=NOW)) == {}  # unchanged since the decision
    own = {"x": FakeMirror(files, {"app/calc.py": at(5)})}
    assert ids(plan([decided("w", "calc.py line 2 is intended")], [], own, now=NOW)) == {}  # own file: code_changed's job
    assert ids(plan([decided("w", "the value is trusted")], [], later, now=NOW)) == {}  # cites no file
    assert ids(plan([decided("w", "Duplicate of pack-x-1 (controls.py:330)")], [], later, now=NOW)) == {}  # rests on a pack
    assert ids(plan([decided("a", note, kind="ask")], [], later, now=NOW)) == {}  # a person's call: file_gone only
    dup = decided("d", note, duplicate_of="k")
    assert ids(plan([dup, pack("k")], [], later, now=NOW)) == {}  # a duplicate follows its keeper


def test_wontfix_reopens_only_when_the_code_its_reason_rests_on_changed() -> None:
    """#642: a change elsewhere in a cited file leaves the decision alone; a change to the lines or the code names
    the note cites in another file reopens it, and the finding's own code never does. Unreadable history falls back
    to the whole cited file."""
    def plan_for(note: str, now_controls: list[str], **mirror) -> dict[str, str]:
        files = {"app/calc.py": CODE, "app/controls.py": now_controls}
        m = FakeMirror(files, {"app/controls.py": at(5)}, old=mirror.get("old", {"app/controls.py": CONTROLS}))
        return ids(plan([decided("w", note)], [], {"x": m}, now=NOW))

    reopened = {"w": "wontfix_reason_changed"}
    lines = "False positive: controls.py:330-331 validates the value before calling add"
    assert plan_for(lines, controls(100)) == {}  # elsewhere in the file
    assert plan_for(lines, controls(332)) == reopened  # within CORE_RADIUS of the cited range
    assert plan_for("see app/controls.py#L330 for the check", controls(330)) == reopened
    assert plan_for("see controls.py ~L328-330 for the check", controls(10, 329)) == reopened

    named = "Already handled: `x200` in controls.py refuses it"
    assert plan_for(named, controls(100)) == {}
    assert plan_for(named, controls(200)) == reopened
    body = ["def check_value(v):", "    if v < 0:", "        raise ValueError(v)", "", "def other():", "    pass"]
    edited = [*body[:2], "        return v", *body[3:]]
    called = "Not a bug: check_value() in controls.py raises first"
    assert plan_for(called, edited, old={"app/controls.py": body}) == reopened  # inside the body it names
    assert plan_for(called, [*body[:5], "    return 1"], old={"app/controls.py": body}) == {}  # another def

    bare = "Not caller-supplied: controls.py builds it"  # a file, no lines, no code names: never enough alone
    assert plan_for(bare, controls(330)) == {}
    unreadable = {"x": FakeMirror({"app/calc.py": CODE, "app/controls.py": ["x"]}, {"app/controls.py": at(5)})}
    unreadable["x"]._old = {"app/controls.py": None}
    r = plan([decided("w", lines)], [], unreadable, now=NOW)
    assert ids(r) == reopened and "unreadable" in r["closures"][0].reason
    # pack-ai-code-auditor-0a56108096: unreadable history doesn't make a bare file citation count
    assert ids(plan([decided("w", bare)], [], unreadable, now=NOW)) == {}
    unreadable["x"]._text["app/controls.py"] = ["def x200():", "    pass"]  # a name the note gives, in the file now
    assert ids(plan([decided("w", "Already handled: `x200` in controls.py")], [], unreadable, now=NOW)) == reopened

    # The finding's own code is the scanner's to judge (a re-detection merges into the pack), never a reason to
    # reopen: a change to its own snippet lines, its own file cited with lines or not, reopens nothing.
    tweaked = ["def add(a, b):", "    total = a - b  # bug, still", *CODE[2:]]
    for note in ("the value is trusted", "calc.py:2 is intended", "false positive: print() in a README example"):
        m = FakeMirror({"app/calc.py": tweaked}, {"app/calc.py": at(5)}, old={"app/calc.py": CODE})
        assert ids(plan([decided("w", note)], [], {"x": m}, now=NOW)) == {}
    both = FakeMirror({"app/calc.py": tweaked, "app/controls.py": controls(330)},
                      {"app/calc.py": at(5), "app/controls.py": at(5)},
                      old={"app/calc.py": CODE, "app/controls.py": CONTROLS})
    r = plan([decided("w", lines)], [], {"x": both}, now=NOW)
    assert ids(r) == reopened and "own code" not in r["closures"][0].reason  # the cited other file still counts


def test_a_named_body_runs_past_a_string_whose_lines_are_at_the_margin() -> None:
    """The body ended at the string's first line, so a change below it never reopened the decision resting on it."""
    body = ["def check_value(v):", '    sql = """', "select 1", '"""', "    if v < 0:", "        raise ValueError(v)", "",
            "def other():", "    pass"]

    def plan_for(old: list[str], now: list[str]) -> dict[str, str]:
        m = FakeMirror({"app/calc.py": CODE, "app/controls.py": now}, {"app/controls.py": at(5)},
                       old={"app/controls.py": old})
        return ids(plan([decided("w", "Not a bug: check_value() in controls.py raises first")], [], {"x": m}, now=NOW))

    assert plan_for(body, [*body[:5], "        return v", *body[6:]]) == {"w": "wontfix_reason_changed"}
    assert plan_for(body, [*body[:8], "    return 1"]) == {}  # the next def is still not part of it
    broken = ["def check_value(v):", "    if v < 0:", "        raise ValueError(v)", "", "def other(:", "    pass"]
    assert plan_for(broken, [*broken[:2], "        return v", *broken[3:]]) == {"w": "wontfix_reason_changed"}


def test_wontfix_duplicate_follows_its_keeper() -> None:
    statuses = ("open", "claimed", "wontfix", "resolved", "obsolete")
    packs = [pack(f"k-{st}", status=st, path=f"{st}.py") for st in statuses]
    m = {"x": FakeMirror({f"{st}.py": CODE for st in statuses})}  # dups' file is gone: judged by keeper alone
    dups = [pack(f"d-{st}", status="wontfix", duplicate_of=f"k-{st}") for st in
            ("open", "claimed", "wontfix", "resolved", "obsolete", "missing")]
    r = plan(packs + dups, [], m, now=NOW)
    assert ids(r) == {"d-resolved": "keeper_closed", "d-obsolete": "keeper_closed"}
    assert "which is resolved" in next(c.reason for c in r["closures"] if c.pack_id == "d-resolved")


def test_mass_wontfix_closure_is_held_separately() -> None:
    m = {"x": FakeMirror({"app/calc.py": CODE})}
    packs = [pack(f"w{i}", status="wontfix", path=f"f{i}.py") for i in range(12)]
    packs += [pack(f"o{i}", path="app/calc.py", title=f"t{i}") for i in range(30)]  # many open: not the denominator
    r = plan(packs, [], m, now=NOW)
    assert ids(r) == {} and "would close 12 of 12 wontfix" in r["held"]["x"]
    assert len(plan(packs, [], m, now=NOW, force=True)["closures"]) == 12


def test_missing_mirror_only_disables_mirror_rules() -> None:
    p = pack("n", seen=1)
    r = plan([p], [scan("s1", 10), scan("s2", 20), scan("s3", 30)], {}, now=NOW, misses=3, unchanged_misses=3)
    assert ids(r) == {"n": "not_rescanned"} and "file history unavailable" in r["closures"][0].reason


# ── safety ───────────────────────────────────────────────────────────────────

def test_broken_latest_scan_skips_the_repo_but_not_file_gone() -> None:
    m = {"x": FakeMirror({"app/calc.py": CODE})}
    scans = [scan("s1", 10, [("app/other.py", "something", 1)]), scan("s2", 20, [("app/other.py", "something", 1)]),
             scan("s3", 30)]  # latest reports nothing at all
    r = plan([pack("n", seen=1), pack("g", path="gone.py")], scans, m, now=NOW, misses=2)
    assert ids(r) == {"g": "file_gone"} and "reports nothing" in r["skipped"]["x"]


def test_mass_closure_is_held_unless_forced() -> None:
    m = {"x": FakeMirror({})}
    packs = [pack(f"p{i}", path=f"f{i}.py") for i in range(12)] + [pack("keep", path="app/calc.py")]
    m["x"]._files = {"app/calc.py"}
    r = plan(packs, [], m, now=NOW)
    assert ids(r) == {} and "would close 12 of 13" in r["held"]["x"]
    assert len(plan(packs, [], m, now=NOW, force=True)["closures"]) == 12
    few = [pack(f"p{i}", path=f"f{i}.py") for i in range(3)]
    assert len(plan(few, [], m, now=NOW)["closures"]) == 3  # small numbers are never held


# ── end to end: apply, reopen, metrics, CLI/API ──────────────────────────────

def _git(cwd: Path, *a: str) -> None:
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def live(tmp_path: Path, monkeypatch, memdb):
    """A mirror (git repo) whose dev lacks one file, packs for it, and a mirrors config."""
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    repo = tmp_path / "mirror" / "x"
    repo.mkdir(parents=True)
    (repo / "keep.py").write_text("def ok():\n    return 1\n")
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text(f"mirrors:\n  - name: x\n    path: {repo}\n")
    out = tmp_path / "reports"

    def f(path: str, title: str, line: int = 1) -> Finding:
        return Finding(id=f"llm:{path}:{line}", type="bug", severity="HIGH", repo="x", file_path=f"/m/x/{path}",
                       line=line, title=title, description="d", evidence="e", recommendation="r", source="llm")
    [gone] = emit_packs_from_findings([f("deleted.py", "Pickle loaded with weights_only=False")],
                                      output_dir=out, kind="nightly", run_id="run-1")
    [kept] = emit_packs_from_findings([f("keep.py", "Return value ignored by caller")],
                                      output_dir=out, kind="nightly", run_id="run-1")
    return {"out": out, "mirrors": mirrors, "gone": gone.work_item_id, "kept": kept.work_item_id, "f": f}


def test_the_merge_time_pass_closes_one_repo_and_keeps_the_nightly_report(live) -> None:
    out = live["out"]
    (out / pack_gc.REPORT_NAME).write_text('{"nightly": true}')
    rep = pack_gc.run(out, repo="x", mirrors_path=live["mirrors"], report_name=pack_gc.MERGE_REPORT_NAME)
    assert rep["closed"] == 1 and load_pack(out, live["gone"])["status"] == "obsolete"
    assert (out / pack_gc.MERGE_REPORT_NAME).exists() and (out / pack_gc.REPORT_NAME).read_text() == '{"nightly": true}'
    assert pack_gc.run(out, repo="other", mirrors_path=live["mirrors"])["planned"] == 0  # another repo's pass


def test_a_mirror_reads_a_fetched_commit_from_another_git_dir(tmp_path: Path) -> None:
    """The merge hook's pass reads the merge in the validate cache; the mirror has it only after the nightly sync."""
    def git(cwd: Path, *a: str) -> str:
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=cwd, check=True,
                              capture_output=True, text=True).stdout.strip()

    up, mirror, cache = tmp_path / "up", tmp_path / "mirror", tmp_path / "cache.git"
    up.mkdir()
    git(up, "init", "-q", "-b", "dev")
    (up / "a.py").write_text("bug = 1\n")
    git(up, "add", ".")
    git(up, "commit", "-qm", "one")
    git(tmp_path, "clone", "-q", str(up), str(mirror))
    (up / "a.py").write_text("fixed = 1\n")
    git(up, "commit", "-qam", "merge")
    merged = git(up, "rev-parse", "HEAD")
    git(tmp_path, "clone", "-q", "--bare", str(up), str(cache))

    assert Mirror(mirror).lines("a.py") == ["bug = 1"]  # the mirror's dev: before the merge
    fetched = Mirror(mirror, git_dir=cache, ref=merged)
    assert fetched.ok and fetched.lines("a.py") == ["fixed = 1"] and fetched.files() == {"a.py"}
    assert fetched.blob("a.py") == b"fixed = 1\n"
    assert not Mirror(mirror, git_dir=cache, ref="ab" * 20).ok  # a commit it doesn't hold reads nothing


def test_apply_closes_records_and_reopens_on_comeback(live) -> None:
    out = live["out"]
    dry = pack_gc.run(out, dry_run=True, mirrors_path=live["mirrors"])
    assert [c["pack_id"] for c in dry["closures"]] == [live["gone"]] and dry["closed"] == 0
    assert load_pack(out, live["gone"])["status"] == "open" and not (out / pack_gc.REPORT_NAME).exists()

    rep = pack_gc.run(out, mirrors_path=live["mirrors"])
    assert rep["closed"] == 1 and (out / pack_gc.REPORT_NAME).exists()
    data = load_pack(out, live["gone"])
    assert data["status"] == "obsolete" and data["status_note"].startswith("gc (file_gone)")
    assert data["governance"]["gc"]["rule"] == "file_gone"
    assert load_pack(out, live["kept"])["status"] == "open"
    assert pack_gc.run(out, mirrors_path=live["mirrors"])["closed"] == 0  # idempotent

    # the issue is reported again (reworded, next run): the same pack reopens, no twin
    [back] = emit_packs_from_findings([live["f"]("deleted.py", "Pickle loaded with weights_only=False again", 3)],
                                      output_dir=out, kind="nightly", run_id="run-2")
    assert back.work_item_id == live["gone"]
    data = load_pack(out, live["gone"])
    assert data["status"] == "open" and "reported again after pack GC" in data["status_note"]
    g = tm.gc_metric(tm.load_packs(out))
    assert (g["closed"], g["reopened"], g["rate"]) == (1, 1, 1.0) and g["by_rule"]["file_gone"]["reopened"] == 1


def test_apply_closes_stale_wontfix_and_a_later_report_reopens_it(live) -> None:
    out = live["out"]
    update_pack_status(out, live["gone"], "wontfix", "false positive: weights are ours")
    update_pack_status(out, live["kept"], "wontfix", "false positive: return value unused on purpose")
    rep = pack_gc.run(out, mirrors_path=live["mirrors"])
    assert rep["closed"] == 1 and rep["wontfix_considered"] == 2 and rep["by_rule"] == {"wontfix_file_gone": 1}
    data = load_pack(out, live["gone"])
    assert data["status"] == "obsolete" and data["governance"]["gc"]["from"] == "wontfix"
    assert any(h["status"] == "wontfix" for h in data["status_history"])  # the decision stays on record
    assert load_pack(out, live["kept"])["status"] == "wontfix"
    emit_packs_from_findings([live["f"]("deleted.py", "Pickle loaded with weights_only=False")],
                             output_dir=out, kind="nightly", run_id="run-2")
    assert load_pack(out, live["gone"])["status"] == "open"


def test_apply_skips_a_wontfix_reopened_since_planning(live) -> None:
    out = live["out"]
    update_pack_status(out, live["gone"], "wontfix", "false positive")
    planned = pack_gc.plan(tm.load_packs(out), [], {"x": Mirror(live["mirrors"].parent / "mirror" / "x")}, now=NOW)
    assert ids(planned) == {live["gone"]: "wontfix_file_gone"}
    update_pack_status(out, live["gone"], "open", "a person reopened it")
    assert pack_gc.apply(out, planned["closures"]) == 0 and load_pack(out, live["gone"])["status"] == "open"


def test_apply_reopens_a_wontfix_whose_cited_file_landed_a_change(live) -> None:
    out = live["out"]
    repo = live["mirrors"].parent / "mirror" / "x"
    tail = "".join(f"\ndef f{i}():\n    return {i}\n" for i in range(10))
    (repo / "caller.py").write_text("def call():\n    return ok()\n" + tail)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "caller")
    update_pack_status(out, live["kept"], "wontfix", "False positive: caller.py:2 uses the return value")
    rep = pack_gc.run(out, mirrors_path=live["mirrors"])
    assert load_pack(out, live["kept"])["status"] == "wontfix" and rep["reopen_planned"] == 0

    def land(text: str, msg: str, hours: int) -> None:
        (repo / "caller.py").write_text(text)
        _git(repo, "add", ".")
        when = (datetime.now(UTC) + timedelta(hours=hours)).isoformat()
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", msg], cwd=repo,
                       check=True, capture_output=True, env={**__import__("os").environ, "GIT_COMMITTER_DATE": when})

    land("def call():\n    return ok()\n" + tail.replace("return 9", "return 99"), "elsewhere", 1)
    rep = pack_gc.run(out, mirrors_path=live["mirrors"])
    assert load_pack(out, live["kept"])["status"] == "wontfix" and rep["reopen_planned"] == 0  # not the cited line
    land("def call():\n    ok()\n" + tail, "drop the use", 2)
    rep = pack_gc.run(out, mirrors_path=live["mirrors"])
    assert rep["reopen_planned"] == 1 and rep["by_rule"] == {"wontfix_reason_changed": 1}
    data = load_pack(out, live["kept"])
    assert data["status"] == "open" and data["status_note"].startswith("gc (wontfix_reason_changed): caller.py:2")
    assert "uses the return value" in data["status_note"]  # the old reason travels with it
    assert data["governance"]["gc"]["to"] == "open"
    assert "wontfix_reason_changed" not in tm.gc_metric(tm.load_packs(out))["by_rule"]  # a recheck is not a GC close
    assert pack_gc.run(out, mirrors_path=live["mirrors"])["planned"] == 0  # open now: nothing more to do


def test_exact_id_reemit_also_reopens(live) -> None:
    out = live["out"]
    update_pack_status(out, live["kept"], "obsolete", "gc (not_rescanned): test")
    [again] = emit_packs_from_findings([live["f"]("keep.py", "Return value ignored by caller")],
                                       output_dir=out, kind="nightly", run_id="run-1")
    assert again.work_item_id == live["kept"] and load_pack(out, live["kept"])["status"] == "open"


def test_obsolete_is_closed_work(live) -> None:
    from auditor.agent_pack import ACTIVE_PACK_STATUSES, build_pack_bundle

    pack_gc.run(live["out"], mirrors_path=live["mirrors"])
    assert "obsolete" not in ACTIVE_PACK_STATUSES
    b = build_pack_bundle(live["out"], repo="x")
    assert live["gone"] not in {s["work_item_id"] for s in b["specialists"]}


def test_a_write_failing_midway_still_indexes_the_packs_already_closed(live, monkeypatch) -> None:
    import json

    from auditor import agent_pack

    out = live["out"]
    real, calls = agent_pack.write_pack, []

    def flaky(pack, output_dir, **kw):
        calls.append(pack.work_item_id)
        if len(calls) == 2:
            raise OSError("disk full")
        return real(pack, output_dir, **kw)

    monkeypatch.setattr(agent_pack, "write_pack", flaky)
    closures = [pack_gc.Closure(pack_id=pid, repo="x", path="p", title="t", kind="nightly", rule="file_gone",
                                reason="gone") for pid in (live["gone"], live["kept"])]
    with pytest.raises(OSError):
        pack_gc.apply(out, closures)
    assert load_pack(out, live["gone"])["status"] == "obsolete"
    index = json.loads((out / "agent_packs" / "INDEX.json").read_text(encoding="utf-8"))
    entries = {e["id"]: e for e in index["packs"]} if isinstance(index, dict) else {e["id"]: e for e in index}
    assert entries[live["gone"]]["status"] == "obsolete"  # the disk and the index agree
    assert entries[live["kept"]]["status"] == "open"


def test_a_write_failing_midway_still_takes_the_packs_already_closed_out_of_the_rag(live, monkeypatch) -> None:
    """The next run skips them (they aren't open), so nothing else would stop agents being served closed work."""
    from auditor import agent_pack

    real, writes, refreshed = agent_pack.write_pack, [], []

    def flaky(pack, output_dir, **kw):
        writes.append(pack.work_item_id)
        if len(writes) == 2:
            raise OSError("disk full")
        return real(pack, output_dir, **kw)

    monkeypatch.setattr(agent_pack, "write_pack", flaky)
    monkeypatch.setattr(agent_pack, "refresh_pack_rag", lambda _out, d: refreshed.append((d["work_item_id"], d["status"])))
    closures = [pack_gc.Closure(pack_id=pid, repo="x", path="p", title="t", kind="nightly", rule="file_gone",
                                reason="gone") for pid in (live["gone"], live["kept"])]
    with pytest.raises(OSError, match="disk full"):
        pack_gc.apply(live["out"], closures)
    assert refreshed == [(live["gone"], "obsolete")]


def test_api_is_dry_run_by_default_and_needs_auth(live, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from auditor.audit_api import app

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(live["out"]))
    monkeypatch.setattr(pack_gc, "mirror_paths", lambda *_a, **_k: {"x": live["mirrors"].parent / "mirror" / "x"})
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "secret")
    client = TestClient(app)
    auth = {"X-API-Token": "secret"}
    body = client.post("/audit/packs/gc", headers=auth).json()
    assert body["dry_run"] is True and body["planned"] == 1 and body["closed"] == 0
    assert load_pack(live["out"], live["gone"])["status"] == "open"
    assert client.post("/audit/packs/gc").status_code in (401, 403)
    assert client.post("/audit/packs/gc?dry_run=0").status_code in (401, 403)
    assert load_pack(live["out"], live["gone"])["status"] == "open"
    assert client.post("/audit/packs/gc?dry_run=0", headers=auth).json()["closed"] == 1


def test_gc_is_refused_when_no_auth_is_configured(live, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from auditor.audit_api import app

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(live["out"]))
    monkeypatch.setattr(pack_gc, "mirror_paths", lambda *_a, **_k: {"x": live["mirrors"].parent / "mirror" / "x"})
    monkeypatch.delenv("AI_AUDIT_API_TOKEN", raising=False)
    monkeypatch.delenv("AI_AUDIT_AUTH_OPEN", raising=False)  # a token gone missing: fail closed
    r = TestClient(app).post("/audit/packs/gc?dry_run=0")
    assert r.status_code == 401 and "AI_AUDIT_API_TOKEN" in r.json()["detail"]
    assert load_pack(live["out"], live["gone"])["status"] == "open"


def test_a_report_name_that_leaves_the_output_dir_is_refused(tmp_path: Path, memdb, monkeypatch) -> None:
    """``run``'s report_name is a caller argument joined under the output dir and written. A name that
    climbs out (what POST /audit/packs/gc, the CLI and the nightly/merge jobs call ``run`` with, if a
    caller ever passes one) must be refused before the write, not created beside the output dir."""
    from argus_cortex.fs import PathRefused

    out = tmp_path / "reports"
    out.mkdir()
    escaped = tmp_path / "escaped.json"
    monkeypatch.setattr(pack_gc, "mirror_paths", lambda *_a, **_k: {})
    with pytest.raises(PathRefused):
        pack_gc.run(out, report_name="../escaped.json")
    assert not escaped.exists()
    assert not list(out.glob("*.json"))


def test_run_quietly_toggle_and_errors(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_PACK_GC", "0")
    assert "skipped" in pack_gc.run_quietly(tmp_path)
    monkeypatch.setenv("AI_AUDIT_PACK_GC", "1")
    monkeypatch.setattr(pack_gc, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert pack_gc.run_quietly(tmp_path) == {"error": "boom"}
