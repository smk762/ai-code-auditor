"""Tests for blast-radius coordination, open-PR conflict deferral, co-assignment guardrails, and unproven-pack quarantine."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from auditor import agent_tokens, blast_radius, fix_loop, model_scope, pack_loop, work


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _make_mirror(tmp_path: Path) -> Path:
    """Create a bare-ish upstream + fetched mirror with 1-hop imports, a high-fan-in hub, and tests."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "dev")
    (upstream / "utils.py").write_text(
        "def rare_hub_helper(x: int) -> int:\n"
        "    return x + 1\n\n"
        "def other_hub_helper(y: int) -> int:\n"
        "    return y * 2\n",
        encoding="utf-8",
    )
    (upstream / "orders.py").write_text(
        "import utils\n\n"
        "def place_order(qty: int) -> int:\n"
        "    return utils.rare_hub_helper(qty)\n",
        encoding="utf-8",
    )
    (upstream / "shipments.py").write_text(
        "import orders\n"
        "import utils\n\n"
        "def ship_order(qty: int) -> int:\n"
        "    return orders.place_order(qty) - utils.other_hub_helper(1)\n",
        encoding="utf-8",
    )
    # Make utils.py a hub with > 3 importers when hub_importers=3
    for idx in range(4):
        (upstream / f"leaf_{idx}.py").write_text(
            f"import utils\n\ndef f_{idx}() -> int:\n    return utils.other_hub_helper({idx})\n",
            encoding="utf-8",
        )
    (upstream / "tests").mkdir()
    (upstream / "tests" / "test_orders.py").write_text(
        "import orders\n\ndef test_order():\n    assert orders.place_order(5) == 6\n",
        encoding="utf-8",
    )
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-q", "-m", "initial dev")

    # Add a branch already merged into dev, and an unmerged open PR branch touching orders.py
    _git(upstream, "checkout", "-q", "-b", "fix/already-merged")
    (upstream / "leaf_0.py").write_text(
        "import utils\n\ndef f_0() -> int:\n    return utils.other_hub_helper(10)\n",
        encoding="utf-8",
    )
    _git(upstream, "commit", "-q", "-am", "merged change")
    _git(upstream, "checkout", "-q", "dev")
    _git(upstream, "merge", "-q", "--no-ff", "fix/already-merged", "-m", "merge leaf_0")

    _git(upstream, "checkout", "-q", "-b", "fix/open-orders-pr")
    (upstream / "orders.py").write_text(
        "import utils\n\n"
        "def place_order(qty: int) -> int:\n"
        "    return utils.rare_hub_helper(qty + 10)\n",
        encoding="utf-8",
    )
    _git(upstream, "commit", "-q", "-am", "wip orders change")
    _git(upstream, "checkout", "-q", "dev")

    mirror = tmp_path / "mirror-demo"
    subprocess.run(["git", "clone", "-q", str(upstream), str(mirror)], check=True, capture_output=True)
    _git(mirror, "fetch", "--all", "--prune")
    return mirror


def test_blast_radius_reads_mirror_without_writing_and_dampens_hubs(tmp_path: Path) -> None:
    mirror = _make_mirror(tmp_path)
    before_status = _git(mirror, "status", "--porcelain")
    out = tmp_path / "out"
    out.mkdir()

    tracker = blast_radius.BlastRadiusTracker(out, mirror_dirs={"demo": mirror}, hub_importers=3)
    br_ord = tracker.for_pack("demo", "orders.py", line=4)
    br_ship = tracker.for_pack("demo", "shipments.py", line=5)
    br_leaf1 = tracker.for_pack("demo", "leaf_1.py", line=3)
    br_leaf2 = tracker.for_pack("demo", "leaf_2.py", line=3)
    br_hub_rare = tracker.for_pack("demo", "utils.py", line=2)  # inside rare_hub_helper

    # 1-hop non-hub import couples orders.py and shipments.py
    assert blast_radius.couples_for_coassign(br_ord, br_ship).startswith(("symbol_caller:", "hop1_import:"))
    assert "tests/test_orders.py" in br_ord.covering_tests

    # Two leaves sharing only high-fan-in hub utils.py do NOT couple
    assert blast_radius.couples_for_coassign(br_leaf1, br_leaf2) == ""

    # Editing rare_hub_helper inside hub utils.py couples with its actual caller orders.py, not unrelated leaf_2.py
    assert blast_radius.couples_for_coassign(br_hub_rare, br_ord).startswith("symbol_caller:")
    assert blast_radius.couples_for_coassign(br_hub_rare, br_leaf2) == ""

    # Mirror remains 100% clean and unwritten
    assert _git(mirror, "status", "--porcelain") == before_status == ""


def _with_open_pr(tmp_path: Path) -> Path:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    (out / "pack_loop" / "prs.json").write_text(json.dumps({
        "https://github.com/o/demo/pull/7": {"repo": "demo", "state": "open", "branch": "fix/open-orders-pr", "pack_id": "p"},
        "https://github.com/o/demo/pull/6": {"repo": "demo", "state": "open", "branch": "fix/already-merged", "pack_id": "q"},
    }), encoding="utf-8")
    return out


def _count_git(monkeypatch: pytest.MonkeyPatch, *, build_s: float = 0.0) -> list[str]:
    """The git commands run from here on. A graph's build is the one ``ls-tree``, which takes *build_s* longer."""
    git: list[str] = []
    real = subprocess.run

    def run(args: list[str], **kw: Any) -> Any:
        git.append(args[3])  # git -C <mirror> <command>
        if args[3] == "ls-tree":
            time.sleep(build_s)
        return real(args, **kw)

    monkeypatch.setattr(blast_radius, "subprocess", SimpleNamespace(run=run, SubprocessError=subprocess.SubprocessError,
                                                                   CompletedProcess=subprocess.CompletedProcess))
    return git


def _ask(out: Path, mirror: Path) -> tuple[blast_radius.BlastRadius, list[blast_radius.OpenPrEntry]]:
    """What one brief asks for, from a tracker of its own as every request has."""
    tracker = blast_radius.BlastRadiusTracker(out, mirror_dirs={"demo": mirror}, hub_importers=3)
    return tracker.for_pack("demo", "orders.py", line=4), tracker.open_prs_for_repo("demo")


def test_a_repo_graph_is_built_once_per_commit_not_once_per_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """On 2027-01-02, 96 briefs each built the same graph in the API process, and no other request got an answer for 8 min."""
    mirror, out = _make_mirror(tmp_path), _with_open_pr(tmp_path)
    git = _count_git(monkeypatch)
    first = _ask(out, mirror)
    assert [e.key for e in first[1]] == ["https://github.com/o/demo/pull/7"]
    assert git.count("ls-tree") == 1
    git.clear()
    assert _ask(out, mirror) == first
    assert sorted(git) == ["for-each-ref", "rev-parse"]  # which commits are they on? the rest is known

    # A new commit on dev is a new graph, and a branch that has merged since is no open PR any more
    _git(tmp_path / "upstream", "merge", "-q", "--no-ff", "fix/open-orders-pr", "-m", "merge orders")
    _git(mirror, "fetch", "-q", "--all")
    git.clear()
    assert _ask(out, mirror)[1] == []
    assert git.count("ls-tree") == 1


def test_a_moved_pr_branch_is_read_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mirror, out = _make_mirror(tmp_path), _with_open_pr(tmp_path)
    git = _count_git(monkeypatch)
    assert _ask(out, mirror)[1][0].blast_radius.direct_files == {"orders.py"}
    upstream = tmp_path / "upstream"
    _git(upstream, "checkout", "-q", "fix/open-orders-pr")
    (upstream / "leaf_3.py").write_text("X = 1\n", encoding="utf-8")
    _git(upstream, "commit", "-q", "-am", "one more file")
    _git(mirror, "fetch", "-q", "--all")
    assert _ask(out, mirror)[1][0].blast_radius.direct_files == {"orders.py", "leaf_3.py"}
    assert git.count("ls-tree") == 1


def test_requests_at_the_same_moment_share_one_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mirror, out = _make_mirror(tmp_path), _with_open_pr(tmp_path)
    git = _count_git(monkeypatch, build_s=0.5)
    start, got = threading.Barrier(8), []

    def request() -> None:
        start.wait()
        got.append(_ask(out, mirror))

    threads = [threading.Thread(target=request) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(got) == 8 and all(g == got[0] for g in got)
    assert git.count("ls-tree") == 1


def test_a_tracker_adding_a_pr_changes_no_other_trackers_list(tmp_path: Path) -> None:
    mirror, out = _make_mirror(tmp_path), _with_open_pr(tmp_path)
    one, two = (blast_radius.BlastRadiusTracker(out, mirror_dirs={"demo": mirror}, hub_importers=3) for _ in range(2))
    one.record_opened_pr("demo", "https://github.com/o/demo/pull/9", ["x"], one.for_pack("demo", "leaf_1.py", line=3))
    assert len(one.open_prs_for_repo("demo")) == 2
    assert len(two.open_prs_for_repo("demo")) == 1


def test_what_report_files_say_is_read_once_until_one_changes(tmp_path: Path) -> None:
    a, b = tmp_path / "a.json", tmp_path / "b.json"  # b isn't there yet
    a.write_text("1", encoding="utf-8")
    reads: list[int] = []

    def ask() -> int:
        return blast_radius.kept_for_files("t", [a, b], lambda: reads.append(1) or len(reads))

    assert [ask(), ask()] == [1, 1]
    b.write_text("2", encoding="utf-8")
    assert [ask(), ask()] == [2, 2]
    a.write_text("longer", encoding="utf-8")
    assert ask() == 3


def test_a_failed_read_reaches_its_caller_and_is_not_kept(tmp_path: Path) -> None:
    def fail() -> int:
        raise OSError("disk")

    with pytest.raises(OSError, match="disk"):
        blast_radius.kept_for_files("t", [tmp_path / "x"], fail)
    assert blast_radius.kept_for_files("t", [tmp_path / "x"], lambda: 3) == 3


def test_newline_in_a_tracked_path_does_not_shift_other_files_imports(tmp_path: Path) -> None:
    """A path with a newline would be two ``cat-file --batch`` requests, so every later blob would be misread."""
    mirror = tmp_path / "mirror-newline"
    mirror.mkdir()
    _git(mirror, "init", "-q", "-b", "dev")
    for idx in range(4):
        (mirror / f"base_{idx}.py").write_text(f"VALUE = {idx}\n", encoding="utf-8")
        (mirror / f"user_{idx}.py").write_text(f"import base_{idx}\n", encoding="utf-8")
    # The tree is read into a set: many bad paths, so some come before a good one whatever the hash seed.
    for idx in range(30):
        (mirror / f"bad\n{idx}.py").write_text("X = 1\n", encoding="utf-8")
    _git(mirror, "add", ".")
    _git(mirror, "commit", "-q", "-m", "paths with newlines")
    out = tmp_path / "out"
    out.mkdir()

    tracker = blast_radius.BlastRadiusTracker(out, mirror_dirs={"demo": mirror})
    neighbors = {idx: tracker.for_pack("demo", f"user_{idx}.py", line=1).non_hub_neighbors for idx in range(4)}

    assert neighbors == {idx: frozenset({f"base_{idx}.py"}) for idx in range(4)}


def _make_src_collision_mirror(tmp_path: Path) -> Path:
    """Mirror whose ``src/`` layout claims the name ``alpha`` twice: ``src/alpha.py`` and ``src/alpha/__init__.py``."""
    upstream = tmp_path / "upstream-src"
    (upstream / "src" / "alpha").mkdir(parents=True)
    _git(upstream, "init", "-q", "-b", "dev")
    (upstream / "src" / "alpha.py").write_text(
        "import beta\n\ndef alpha_fn() -> int:\n    return beta.BETA\n",
        encoding="utf-8",
    )
    (upstream / "src" / "alpha" / "__init__.py").write_text(
        "import gamma\n\ndef alpha_pkg() -> int:\n    return gamma.GAMMA\n",
        encoding="utf-8",
    )
    (upstream / "src" / "beta.py").write_text("BETA = 1\n", encoding="utf-8")
    (upstream / "src" / "gamma.py").write_text("GAMMA = 2\n", encoding="utf-8")
    (upstream / "src" / "user.py").write_text(
        "import alpha\n\ndef use() -> int:\n    return alpha.alpha_fn()\n",
        encoding="utf-8",
    )
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-q", "-m", "src collision")
    mirror = tmp_path / "mirror-src"
    subprocess.run(["git", "clone", "-q", str(upstream), str(mirror)], check=True, capture_output=True)
    _git(mirror, "fetch", "--all", "--prune")
    return mirror


def test_src_fallback_module_map_does_not_depend_on_input_order(tmp_path: Path) -> None:
    # pack-ai-code-auditor-14c744328a: the src/ fallback registrations used setdefault while iterating
    # py_files in frozenset order (PYTHONHASHSEED-dependent), so a name claimed by both src/alpha.py and
    # src/alpha/__init__.py resolved to whichever git listed first and blast radius changed run to run.
    import os
    import sys

    mirror = _make_src_collision_mirror(tmp_path)
    out = tmp_path / "out-src"
    out.mkdir()
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from auditor import blast_radius\n"
        "tracker = blast_radius.BlastRadiusTracker(Path(sys.argv[1]), mirror_dirs={'demo': Path(sys.argv[2])})\n"
        "br = tracker.for_pack('demo', 'src/alpha.py')\n"
        "print(','.join(sorted(br.non_hub_neighbors)))\n"
    )
    seen: set[str] = set()
    for seed in range(8):
        r = subprocess.run(
            [sys.executable, "-c", code, str(out), str(mirror)],
            capture_output=True,
            text=True,
            check=True,
            cwd=str(Path(__file__).resolve().parents[1]),
            env={**os.environ, "PYTHONHASHSEED": str(seed)},
        )
        seen.add(r.stdout.strip())
    assert seen == {"src/beta.py,src/user.py"}, seen


def test_open_pr_horizon_defers_overlapping_picks_and_ignores_merged_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _make_mirror(tmp_path)
    out = tmp_path / "out"
    (out / "agent_packs").mkdir(parents=True)
    (out / "pack_loop").mkdir(parents=True)
    ids = ["p-shipments", "p-leaf1"]
    (out / "agent_packs" / "INDEX.json").write_text(
        json.dumps({"packs": [{"id": i, "repo": "demo"} for i in ids]}), encoding="utf-8"
    )
    # Record both the open PR branch and the already-merged branch in prs.json
    (out / "pack_loop" / "prs.json").write_text(
        json.dumps({
            "https://github.com/org/demo/pull/10": {
                "repo": "demo", "branch": "fix/open-orders-pr", "pack_id": "p-ord", "state": "pending",
            },
            "https://github.com/org/demo/pull/9": {
                "repo": "demo", "branch": "fix/already-merged", "pack_id": "p-old", "state": "green",
            },
        }),
        encoding="utf-8",
    )

    picks = [
        pack_loop.Pick("p-shipments", "demo", "MEDIUM", 1.0, "open", str(tmp_path), file_path="shipments.py", line=5),
        pack_loop.Pick("p-leaf1", "demo", "MEDIUM", 1.0, "open", str(tmp_path), file_path="leaf_1.py", line=3),
    ]
    monkeypatch.setattr(pack_loop, "select", lambda *_a, **_k: (picks, []))
    monkeypatch.setattr(pack_loop, "route", lambda _p, **_k: pack_loop.Route(pack_loop.SONNET, "sonnet", "tier"))
    monkeypatch.setattr(pack_loop, "premint", lambda _a: None)

    ran: list[str] = []

    def worker(pick: pack_loop.Pick, **_kw: Any) -> pack_loop.Outcome:
        ran.append(pick.id)
        return pack_loop.Outcome(
            pick=pick, started_at=datetime.now(UTC).isoformat(), model=pack_loop.SONNET, status_after="resolved"
        )

    rep = pack_loop.run(
        out,
        api=pack_loop.Api("https://audit.example", "tok"),
        binary="claude",
        limit=None,
        budget_usd=20.0,
        per_pack_usd=3.0,
        month_left=lambda: 100.0,
        holds=lambda *_a: "",
        sync=lambda _r: "",
        ci=lambda *_a, **_k: [],
        recover_map={},
        worker=worker,
        mirror_dirs={"demo": mirror},
    )
    # p-shipments overlaps open PR #10 (via 1-hop / symbol caller to orders.py) so it is deferred with no spend
    assert ran == ["p-leaf1"]
    assert len(rep.preflight) == 1
    assert rep.preflight[0].pick.id == "p-shipments"
    assert rep.preflight[0].preflight.startswith("open_pr_blast_radius:")


def test_pack_loop_coassigns_same_tier_coupled_packs_scales_budget_and_records_opened_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _make_mirror(tmp_path)
    out = tmp_path / "out"
    (out / "agent_packs").mkdir(parents=True)
    ids = ["m1", "m2", "m3", "m4"]
    (out / "agent_packs" / "INDEX.json").write_text(
        json.dumps({"packs": [{"id": i, "repo": "demo"} for i in ids]}), encoding="utf-8"
    )
    picks = [
        pack_loop.Pick("m1", "demo", "MEDIUM", 4.0, "open", str(tmp_path), file_path="orders.py", line=4),
        pack_loop.Pick("m2", "demo", "MEDIUM", 3.0, "open", str(tmp_path), file_path="shipments.py", line=5),
        pack_loop.Pick("m3", "demo", "MEDIUM", 2.0, "open", str(tmp_path), file_path="orders.py", line=3),
        pack_loop.Pick("m4", "demo", "MEDIUM", 1.0, "open", str(tmp_path), file_path="shipments.py", line=4),
    ]
    monkeypatch.setattr(pack_loop, "select", lambda *_a, **_k: (picks, []))
    monkeypatch.setattr(pack_loop, "route", lambda _p, **_k: pack_loop.Route(pack_loop.SONNET, "sonnet", "tier"))
    monkeypatch.setattr(pack_loop, "premint", lambda _a: None)

    calls: list[tuple[str, tuple[str, ...], float]] = []

    def worker(pick: pack_loop.Pick, *, budget_usd: float, coassigned: tuple[pack_loop.Pick, ...] = (), **_kw: Any) -> pack_loop.Outcome:
        c_ids = tuple(p.id for p in coassigned)
        calls.append((pick.id, c_ids, budget_usd))
        o = pack_loop.Outcome(
            pick=pick,
            started_at=datetime.now(UTC).isoformat(),
            model=pack_loop.SONNET,
            cost_usd=1.0,
            status_after="resolved",
            pr_url="https://github.com/org/demo/pull/99",
            coassigned=list(c_ids),
        )
        return o

    rep = pack_loop.run(
        out,
        api=pack_loop.Api("https://audit.example", "tok"),
        binary="claude",
        limit=None,
        budget_usd=20.0,
        per_pack_usd=2.0,
        month_left=lambda: 100.0,
        holds=lambda *_a: "",
        sync=lambda _r: "",
        ci=lambda *_a, **_k: [],
        recover_map={},
        worker=worker,
        mirror_dirs={"demo": mirror},
        max_coassigned=3,
        coassign_extra_usd_pct=35,
    )
    # m1 co-assigns m2 and m3 (cap 3), budget = 2.0 * (1 + 0.35 * 2) = 3.40;
    # m4 sees PR #99 opened by the first session and defers via open_pr_blast_radius!
    assert calls == [("m1", ("m2", "m3"), 3.4)]
    assert [p.pick.id for p in rep.preflight] == ["m4"]
    assert rep.preflight[0].preflight.startswith("open_pr_blast_radius:")


def test_coassignment_enforces_rct_trial_tier_and_sensitivity_guardrails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _make_mirror(tmp_path)
    out = tmp_path / "out"
    (out / "agent_packs").mkdir(parents=True)
    ids = ["m-anchor", "m-trial", "h-tier", "h-raised", "m-sensitive", "m-guard", "m-clean"]
    (out / "agent_packs" / "INDEX.json").write_text(
        json.dumps({"packs": [{"id": i, "repo": "demo"} for i in ids]}), encoding="utf-8"
    )
    picks = [
        pack_loop.Pick("m-anchor", "demo", "MEDIUM", 6.0, "open", str(tmp_path), file_path="orders.py", line=4),
        pack_loop.Pick("m-trial", "demo", "MEDIUM", 5.0, "open", str(tmp_path), file_path="orders.py", line=4),
        pack_loop.Pick("h-tier", "demo", "HIGH", 4.5, "open", str(tmp_path), file_path="orders.py", line=4),
        pack_loop.Pick("h-raised", "demo", "HIGH", 4.0, "open", str(tmp_path), file_path="orders.py", line=3, raised=True),
        pack_loop.Pick("m-sensitive", "demo", "MEDIUM", 3.0, "open", str(tmp_path), file_path="payments.py", line=4,
                       finding_class="sql_injection", title="SQL injection in charge_invoice"),
        pack_loop.Pick("m-guard", "demo", "MEDIUM", 2.0, "open", str(tmp_path), file_path="orders.py", line=4,
                       kind="class_guard"),
        pack_loop.Pick("m-clean", "demo", "MEDIUM", 1.0, "open", str(tmp_path), file_path="shipments.py", line=5),
    ]
    monkeypatch.setattr(pack_loop, "select", lambda *_a, **_k: (picks, []))

    def fake_route(p: pack_loop.Pick, **_k: Any) -> pack_loop.Route:
        if p.id == "m-trial":
            return pack_loop.Route(pack_loop.SONNET, "compare", "trial", comparison="med-trial-1", deal={"pool": "trial"})
        return pack_loop.Route(pack_loop.SONNET, "sonnet", "tier")

    monkeypatch.setattr(pack_loop, "route", fake_route)
    monkeypatch.setattr(pack_loop, "premint", lambda _a: None)

    bundles: dict[str, tuple[str, ...]] = {}

    def worker(pick: pack_loop.Pick, *, coassigned: tuple[pack_loop.Pick, ...] = (), **_kw: Any) -> pack_loop.Outcome:
        bundles[pick.id] = tuple(p.id for p in coassigned)
        return pack_loop.Outcome(
            pick=pick, started_at=datetime.now(UTC).isoformat(), model=pack_loop.SONNET, status_after="resolved"
        )

    pack_loop.run(
        out,
        api=pack_loop.Api("https://audit.example", "tok"),
        binary="claude",
        limit=None,
        budget_usd=50.0,
        per_pack_usd=3.0,
        month_left=lambda: 100.0,
        holds=lambda *_a: "",
        sync=lambda _r: "",
        ci=lambda *_a, **_k: [],
        recover_map={},
        worker=worker,
        mirror_dirs={"demo": mirror},
        max_coassigned=3,
    )
    # m-anchor skips m-trial (RCT), h-tier (HIGH != MEDIUM), m-sensitive (security), and m-guard (class_guard),
    # and co-assigns ONLY m-clean! h-tier also skips h-raised (escalated packs run solo)!
    assert bundles["m-anchor"] == ("m-clean",)
    assert bundles["m-trial"] == ()
    assert bundles["h-tier"] == ()
    assert bundles["h-raised"] == ()
    assert bundles["m-sensitive"] == ()


def test_parallel_in_flight_sessions_wait_on_hop1_blast_radius_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _make_mirror(tmp_path)
    out = tmp_path / "out"
    (out / "agent_packs").mkdir(parents=True)
    ids = ["x-pay", "g-ref"]
    (out / "agent_packs" / "INDEX.json").write_text(
        json.dumps({"packs": [{"id": i, "repo": "demo"} for i in ids]}), encoding="utf-8"
    )
    picks = [
        pack_loop.Pick("x-pay", "demo", "MEDIUM", 2.0, "open", str(tmp_path), file_path="orders.py", line=4),
        pack_loop.Pick("g-ref", "demo", "MEDIUM", 1.0, "open", str(tmp_path), file_path="shipments.py", line=5),
    ]
    models = {"x-pay": "xai/grok-4.7", "g-ref": "gemini/gemini-helium"}
    monkeypatch.setattr(pack_loop, "select", lambda *_a, **_k: (picks, []))
    monkeypatch.setattr(
        pack_loop, "route", lambda p, **_k: pack_loop.Route(models[p.id], "compare", "", comparison="cmp")
    )
    monkeypatch.setattr(pack_loop, "premint", lambda _a: None)
    monkeypatch.setattr(pack_loop, "reserving", lambda w: w)

    lock = threading.Lock()
    active = 0
    peak = 0

    def worker(pick: pack_loop.Pick, **_kw: Any) -> pack_loop.Outcome:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.06)
        with lock:
            active -= 1
        return pack_loop.Outcome(
            pick=pick, started_at=datetime.now(UTC).isoformat(), model=models[pick.id], status_after="open"
        )

    rep = pack_loop.run(
        out,
        api=pack_loop.Api("https://audit.example", "tok"),
        binary="claude",
        limit=None,
        budget_usd=20.0,
        per_pack_usd=3.0,
        provider_budgets={"xai": 20.0, "gemini": 20.0},
        parallel=2,
        per_provider=2,
        month_left=lambda: 100.0,
        holds=lambda *_a: "",
        sync=lambda _r: "",
        ci=lambda *_a, **_k: [],
        recover_map={},
        worker=worker,
        mirror_dirs={"demo": mirror},
    )
    assert len(rep.outcomes) == 2
    assert peak == 1  # refunds.py waited for payments.py despite being on different files and providers


def test_fix_loop_coassign_quarantines_unproven_passenger_and_keeps_resolved_pr_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for k, v in (
        ("GIT_AUTHOR_NAME", "t"),
        ("GIT_AUTHOR_EMAIL", "t@example.invalid"),
        ("GIT_COMMITTER_NAME", "t"),
        ("GIT_COMMITTER_EMAIL", "t@example.invalid"),
    ):
        monkeypatch.setenv(k, v)
    wt_dir = tmp_path / "wt"
    wt_dir.mkdir()
    _git(wt_dir, "init", "-q", "-b", "fix/coassign-test")
    _git(wt_dir, "config", "user.name", "t")
    _git(wt_dir, "config", "user.email", "t@example.invalid")
    (wt_dir / "app.py").write_text("def calc(x: int) -> int:\n    return x\n", encoding="utf-8")
    _git(wt_dir, "add", "app.py")
    _git(wt_dir, "commit", "-q", "-m", "base")

    monkeypatch.setattr(model_scope, "check", lambda *_a, **_k: None)
    monkeypatch.setattr(agent_tokens, "session_token", lambda _a: "tok-test-123456")
    monkeypatch.setenv("XAI_API_KEY", "xai-fake-key")

    claimed: list[str] = []
    released: list[tuple[str, str]] = []
    validated_bodies: list[dict[str, Any]] = []
    summary_packs: list[str] = []

    class FakeApi(fix_loop.AgentApi):
        def __init__(self) -> None:
            super().__init__("https://audit.example", "tok-test-123456", "sess-1")

        def claim(self, pid: str) -> None:
            claimed.append(pid)

        def release(self, pid: str, note: str) -> None:
            released.append((pid, note))

        def brief(self, pid: str) -> str:
            return f"Brief for {pid}"

        def validate(self, body: dict[str, Any], *, sleep: Any = None) -> dict[str, Any]:
            validated_bodies.append(body)
            return {
                "passed": True,
                "patch_applied": True,
                "pack": {"status": "resolved", "evidence": {"kind": "repro"}},
                "packs": [
                    {"pack_id": "pack-demo-a1", "status": "resolved", "evidence": {"kind": "repro"}},
                    {"pack_id": "pack-demo-b2", "status": "unverified", "reason": "no test failed on dev"},
                ],
            }

        def pr_summary(self, pack_ids_csv: str, evidence: str, agent: str) -> dict[str, Any]:
            summary_packs.append(pack_ids_csv)
            return {
                "title": f"fix(demo): app.py ({pack_ids_csv})",
                "trailers": f"Pack: {pack_ids_csv}\nEvidence: {evidence}\nAgent: {agent}",
                "markdown": f"| {pack_ids_csv} | repro |",
            }

    turns = 0

    def fake_post(_url: str, *, json: dict[str, Any], **_kw: Any) -> Any:
        nonlocal turns
        turns += 1
        if turns == 1:
            tc = {
                "id": "c1",
                "type": "function",
                "function": {
                    "name": "write_file",
                    "arguments": '{"path": "app.py", "content": "def calc(x: int) -> int:\\n    return x + 1\\n"}',
                },
            }
        else:
            tc = {
                "id": "c2",
                "type": "function",
                "function": {
                    "name": "validate",
                    "arguments": '{"summary": "Fixed calc off-by-one", "pack_tests": {"pack-demo-a1": ["tests/test_app.py::test_calc"]}}',
                },
            }

        class Resp:
            status_code = 200
            text = ""

            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict[str, Any]:
                return {
                    "model": "grok-4.7",
                    "usage": {"prompt_tokens": 100, "completion_tokens": 30},
                    "choices": [{"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": [tc]}}],
                }

        return Resp()

    opened: list[tuple[str, str, bool]] = []

    def fake_open_pr(_wt: Path, _br: str, title: str, body: str, *, draft: bool, labels: Any = ()) -> str:
        opened.append((title, body, draft))
        return "https://github.com/org/demo/pull/42"

    res = fix_loop.run_pack(
        repo="demo",
        pack_id="pack-demo-a1",
        title="Bug A",
        finding_class="logic_bug",
        file_path="app.py",
        kind="finding",
        worktree=wt_dir,
        branch="fix/coassign-test",
        model="xai/grok-4.7",
        agent="fix-loop:grok-4.7",
        lane="pack_loop",
        budget_usd=3.0,
        api_base="https://audit.example",
        max_validates=1,
        output_dir=tmp_path / "out",
        post=fake_post,
        api=FakeApi(),
        pr=fake_open_pr,
        push=False,
        coassigned=[{"id": "pack-demo-b2", "title": "Bug B", "finding_class": "logic_bug", "file_path": "app.py", "kind": "finding"}],
    )
    assert res["is_error"] is False
    assert "RESULT: resolved https://github.com/org/demo/pull/42" in res["result"]
    assert claimed == ["pack-demo-a1", "pack-demo-b2"]
    assert validated_bodies[0]["pack_ids"] == ["pack-demo-a1", "pack-demo-b2"]
    # Per-pack pack_tests scoping: pack-demo-a1's test is NEVER broadcast onto pack-demo-b2!
    assert validated_bodies[0]["pack_tests"] == {"pack-demo-a1": ["tests/test_app.py::test_calc"]}
    # Unproven passenger pack-demo-b2 was released and quarantined out of pr-summary, commit trailers, and PR draft status!
    assert [pid for pid, _ in released] == ["pack-demo-b2"]
    assert summary_packs == ["pack-demo-a1"]
    assert len(opened) == 1 and opened[0][2] is False  # ready for review, NOT tainted into a draft!
    commit_msg = _git(wt_dir, "log", "-1", "--format=%B")
    assert "Pack: pack-demo-a1" in commit_msg
    assert "pack-demo-b2" not in commit_msg


def test_fix_loop_coassign_refuses_flat_pack_tests_and_finishes_early_on_subset_pack_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for k, v in (
        ("GIT_AUTHOR_NAME", "t"),
        ("GIT_AUTHOR_EMAIL", "t@example.invalid"),
        ("GIT_COMMITTER_NAME", "t"),
        ("GIT_COMMITTER_EMAIL", "t@example.invalid"),
    ):
        monkeypatch.setenv(k, v)
    wt_dir = tmp_path / "wt-sub"
    wt_dir.mkdir()
    _git(wt_dir, "init", "-q", "-b", "fix/coassign-sub")
    _git(wt_dir, "config", "user.name", "t")
    _git(wt_dir, "config", "user.email", "t@example.invalid")
    (wt_dir / "app.py").write_text("def calc(x: int) -> int:\n    return x\n", encoding="utf-8")
    _git(wt_dir, "add", "app.py")
    _git(wt_dir, "commit", "-q", "-m", "base")

    monkeypatch.setattr(model_scope, "check", lambda *_a, **_k: None)
    monkeypatch.setattr(agent_tokens, "session_token", lambda _a: "tok-test-123456")
    monkeypatch.setenv("XAI_API_KEY", "xai-fake-key")

    released: list[str] = []
    validated_bodies: list[dict[str, Any]] = []
    summary_packs: list[str] = []

    class FakeApi(fix_loop.AgentApi):
        def __init__(self) -> None:
            super().__init__("https://audit.example", "tok-test-123456", "sess-2")

        def claim(self, pid: str) -> None:
            return None

        def release(self, pid: str, note: str) -> None:
            released.append(pid)

        def brief(self, pid: str) -> str:
            return f"Brief for {pid}"

        def validate(self, body: dict[str, Any], *, sleep: Any = None) -> dict[str, Any]:
            validated_bodies.append(body)
            # Simulate real single-result response shape when pack_ids has length 1 (no "packs" array)
            return {
                "passed": True,
                "patch_applied": True,
                "pack": {"id": "pack-demo-b2", "status": "resolved", "evidence": "repro"},
            }

        def pr_summary(self, pack_ids_csv: str, evidence: str, agent: str) -> dict[str, Any]:
            summary_packs.append(pack_ids_csv)
            return {
                "title": f"fix(demo): app.py ({pack_ids_csv})",
                "trailers": f"Pack: {pack_ids_csv}\nEvidence: {evidence}\nAgent: {agent}",
                "markdown": f"| {pack_ids_csv} | repro |",
            }

    turns = 0

    def fake_post(_url: str, *, json: dict[str, Any], **_kw: Any) -> Any:
        nonlocal turns
        turns += 1
        if turns == 1:
            tc = {
                "id": "c1",
                "type": "function",
                "function": {
                    "name": "write_file",
                    "arguments": '{"path": "app.py", "content": "def calc(x: int) -> int:\\n    return x + 1\\n"}',
                },
            }
        elif turns == 2:
            # Flat list across multiple packs must be rejected with ToolError without burning a validation slot
            tc = {
                "id": "c2",
                "type": "function",
                "function": {
                    "name": "validate",
                    "arguments": '{"summary": "Try flat list", "pack_tests": ["tests/test_app.py::test_calc"]}',
                },
            }
        else:
            # Anchor pack-demo-a1 was unfixable; model validates only passenger pack-demo-b2 and finishes on val #1 of 3!
            tc = {
                "id": "c3",
                "type": "function",
                "function": {
                    "name": "validate",
                    "arguments": '{"summary": "Fix Bug B only", "pack_ids": ["pack-demo-b2"], "pack_tests": {"pack-demo-b2": ["tests/test_app.py::test_b"]}}',
                },
            }

        class Resp:
            status_code = 200
            text = ""

            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict[str, Any]:
                return {
                    "model": "grok-4.7",
                    "usage": {"prompt_tokens": 100, "completion_tokens": 30},
                    "choices": [{"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": [tc]}}],
                }

        return Resp()

    res = fix_loop.run_pack(
        repo="demo",
        pack_id="pack-demo-a1",
        title="Bug A",
        finding_class="logic_bug",
        file_path="app.py",
        kind="finding",
        worktree=wt_dir,
        branch="fix/coassign-sub",
        model="xai/grok-4.7",
        agent="fix-loop:grok-4.7",
        lane="pack_loop",
        budget_usd=3.0,
        api_base="https://audit.example",
        max_validates=3,
        output_dir=tmp_path / "out",
        post=fake_post,
        api=FakeApi(),
        pr=lambda *_a, **_k: "https://github.com/org/demo/pull/43",
        push=False,
        coassigned=[{"id": "pack-demo-b2", "title": "Bug B", "finding_class": "logic_bug", "file_path": "app.py", "kind": "finding"}],
    )
    assert res["is_error"] is False
    assert "RESULT: resolved https://github.com/org/demo/pull/43" in res["result"]
    assert res["pr_packs"] == ["pack-demo-b2"]
    assert len(validated_bodies) == 1  # turn 2's flat pack_tests raised ToolError without calling api.validate!
    assert validated_bodies[0]["pack_ids"] == ["pack-demo-b2"]
    assert validated_bodies[0]["pack_tests"] == {"pack-demo-b2": ["tests/test_app.py::test_b"]}
    # Anchor pack-demo-a1 was quarantined and released while passenger pack-demo-b2 landed cleanly!
    assert released == ["pack-demo-a1"]
    assert summary_packs == ["pack-demo-b2"]


def test_pr_intel_head_field_detected_and_cross_repo_fork_ignored(tmp_path: Path) -> None:
    mirror = _make_mirror(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    # PrIntel.to_dict() writes "head" (and "cross_repo"), not "head_ref" or "branch"
    (out / "pr_intel.json").write_text(
        json.dumps({
            "prs": [
                {
                    "repo": "demo",
                    "url": "https://github.com/org/demo/pull/77",
                    "base": "dev",
                    "head": "fix/open-orders-pr",
                    "state": "ready",
                    "cross_repo": False,
                },
                {
                    "repo": "demo",
                    "url": "https://github.com/org/demo/pull/78",
                    "base": "dev",
                    "head": "fix/open-orders-pr",
                    "state": "ready",
                    "cross_repo": True,
                },
            ]
        }),
        encoding="utf-8",
    )
    tracker = blast_radius.BlastRadiusTracker(out, mirror_dirs={"demo": mirror}, hub_importers=3)
    entries = tracker.open_prs_for_repo("demo")
    assert [e.key for e in entries] == ["https://github.com/org/demo/pull/77"]
    br_ship = tracker.for_pack("demo", "shipments.py", line=5)
    assert "pull/77" in tracker.open_pr_overlap("demo", "p-ship", br_ship)


def test_work_handoff_loop_multi_includes_quarantine_and_single_stays_unchanged(tmp_path: Path) -> None:
    out = tmp_path / "out"
    (out / "agent_packs").mkdir(parents=True)
    (out / "agent_packs" / "INDEX.json").write_text(
        json.dumps({
            "packs": [
                {"id": "pack-r-1", "repo": "r", "kind": "finding", "severity": "MEDIUM", "status": "open", "file_path": "a.py", "title": "First"},
                {"id": "pack-r-2", "repo": "r", "kind": "finding", "severity": "MEDIUM", "status": "open", "file_path": "b.py", "title": "Second"},
            ]
        }),
        encoding="utf-8",
    )
    single = work.handoff(out, "r", ["pack-r-1"], base_url="https://audit.example", loop=True)
    multi = work.handoff(out, "r", ["pack-r-1", "pack-r-2"], base_url="https://audit.example", loop=True)
    assert "Unproven-pack quarantine" not in single["prompt"]
    assert '"pack_ids"' not in single["prompt"]
    assert "Unproven-pack quarantine" in multi["prompt"]
    assert '"pack_ids"' in multi["prompt"]
    assert ", one per PR" not in multi["prompt"]


def test_closed_pr_in_prs_json_or_escalations_not_resurrected_by_stale_pr_intel(tmp_path: Path) -> None:
    mirror = _make_mirror(tmp_path)
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    # prs.json marks PR #77 closed, and pack_escalations.json marks PR #79 closed by Option A tier-up,
    # while stale hourly pr_intel.json still lists both as open on unmerged branch fix/open-orders-pr
    (out / "pack_loop" / "prs.json").write_text(
        json.dumps({
            "https://github.com/org/demo/pull/77": {
                "repo": "demo", "branch": "fix/open-orders-pr", "pack_id": "p-ord-1", "state": "closed",
            },
        }),
        encoding="utf-8",
    )
    (out / "pack_escalations.json").write_text(
        json.dumps({
            "packs": {
                "p-ord-2": {
                    "closed_pr_url": "https://github.com/org/demo/pull/79",
                    "min_severity": "HIGH",
                }
            }
        }),
        encoding="utf-8",
    )
    (out / "pr_intel.json").write_text(
        json.dumps({
            "prs": [
                {
                    "repo": "demo",
                    "url": "https://github.com/org/demo/pull/77",
                    "base": "dev",
                    "head": "fix/open-orders-pr",
                    "state": "ready",
                    "cross_repo": False,
                },
                {
                    "repo": "demo",
                    "url": "https://github.com/org/demo/pull/79",
                    "base": "dev",
                    "head": "fix/open-orders-pr",
                    "state": "draft",
                    "cross_repo": False,
                },
            ]
        }),
        encoding="utf-8",
    )
    tracker = blast_radius.BlastRadiusTracker(out, mirror_dirs={"demo": mirror}, hub_importers=3)
    assert tracker.open_prs_for_repo("demo") == []


def test_multi_pack_pr_packs_tracked_through_run_and_ci_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from auditor import pre_escalation

    mirror = _make_mirror(tmp_path)
    out = tmp_path / "out"
    (out / "agent_packs").mkdir(parents=True)
    ids = ["p-a", "p-b"]
    (out / "agent_packs" / "INDEX.json").write_text(
        json.dumps({"packs": [{"id": i, "repo": "demo"} for i in ids]}), encoding="utf-8"
    )
    picks = [
        pack_loop.Pick("p-a", "demo", "MEDIUM", 2.0, "open", str(tmp_path), file_path="orders.py", line=4),
        pack_loop.Pick("p-b", "demo", "MEDIUM", 1.0, "open", str(tmp_path), file_path="shipments.py", line=5),
    ]
    monkeypatch.setattr(pack_loop, "select", lambda *_a, **_k: (picks, []))
    monkeypatch.setattr(pack_loop, "route", lambda _p, **_k: pack_loop.Route(pack_loop.SONNET, "sonnet", "tier"))
    monkeypatch.setattr(pack_loop, "premint", lambda _a: None)

    def worker(pick: pack_loop.Pick, *, coassigned: tuple[pack_loop.Pick, ...] = (), **_kw: Any) -> pack_loop.Outcome:
        all_ids = [pick.id, *(p.id for p in coassigned)]
        return pack_loop.Outcome(
            pick=pick,
            started_at=datetime.now(UTC).isoformat(),
            model=pack_loop.SONNET,
            branch="pack/p-a",
            pr_url="https://github.com/org/demo/pull/101",
            status_after="resolved",
            coassigned=[p.id for p in coassigned],
            pr_packs=all_ids,
        )

    pack_loop.run(
        out,
        api=pack_loop.Api("https://audit.example", "tok"),
        binary="claude",
        limit=None,
        budget_usd=20.0,
        per_pack_usd=3.0,
        month_left=lambda: 100.0,
        holds=lambda *_a: "",
        sync=lambda _r: "",
        ci=lambda *_a, **_k: [],
        recover_map={},
        worker=worker,
        mirror_dirs={"demo": mirror},
        max_coassigned=3,
    )

    escalated_pack_ids: list[list[str]] = []

    def fake_eval(_out: Path, *, pack_ids: Any, **_kw: Any) -> pre_escalation.PreEscalationDecision:
        escalated_pack_ids.append(list(pack_ids))
        return pre_escalation.PreEscalationDecision(action="none", reason="checked")

    monkeypatch.setattr(pre_escalation, "evaluate_pre_escalation", fake_eval)

    def fake_view(_url: str) -> dict[str, Any]:
        return {
            "state": "OPEN",
            "mergeable": "MERGEABLE",
            "headRefName": "pack/p-a",
            "headRefOid": "a" * 40,
            "isDraft": False,
            "labels": [],
            "body": "",
            "statusCheckRollup": [{"__typename": "CheckRun", "name": "pytest", "status": "COMPLETED", "conclusion": "FAILURE"}],
        }

    pack_loop.ci_pass(
        out,
        binary="claude",
        per_pack_usd=3.0,
        budget_left=lambda *_a: 20.0,
        max_fixes=0,
        view=fake_view,
        sync=lambda _r: "",
    )
    assert escalated_pack_ids == [["p-a", "p-b"]]
    prs = json.loads((out / "pack_loop" / "prs.json").read_text(encoding="utf-8"))
    assert prs["https://github.com/org/demo/pull/101"]["pack_id"] == "p-a"
    assert prs["https://github.com/org/demo/pull/101"]["pack_ids"] == ["p-a", "p-b"]
