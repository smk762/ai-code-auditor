"""Ecosystem map: how the argus packages and the services around them connect.

Edges come from four sources, each kept as its own kind so the page can toggle them:

* ``flow``: the documented pipeline, parsed from the diagram in ``ecosystem/ecosystem.md``
  (horizontal ``──►`` arrows and vertical ``│ … ▼`` drops).
* ``imports``: repo A's source imports repo B's Python package (``import argus_cortex``).
* ``uses``: repo A's source mentions a known external service (catalogue below), with up to
  three file:line examples as evidence. Services one repo of the suite provides (ComfyUI →
  voluptas, rag-chat/rag-ingest → agent-composer) point at that repo instead.
* ``violation``: an architecture-policy violation from ``service_topology.json``.

Scanning every mirror takes a few seconds, so the result is cached until a mirror's HEAD,
the ecosystem doc or the topology sidecar changes.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from argus_cortex.fs import PathRefused, safe_join

from auditor.brand import STAGES, has_mark, stage_of

logger = logging.getLogger(__name__)

ECOSYSTEM_DOC = Path(__file__).resolve().parents[1] / "ecosystem" / "ecosystem.md"


def _ecosystem_doc() -> Path:
    """``ECOSYSTEM_DOC``, or in an audit profile only the profile's own ``ecosystem.md`` (``auditor/profile.py``)."""
    from auditor.profile import active, ecosystem_doc

    return ECOSYSTEM_DOC if active() is None else ecosystem_doc()
MIN_FILES = 2  # a service mentioned in a single file is shown in details, not drawn
MAX_EVIDENCE = 3

# id → (label, category, side, regex, provider repo or None)
SERVICES: dict[str, tuple[str, str, str, str, str | None]] = {
    "comfyui": ("ComfyUI", "AI inference", "left", r"(?i)comfy", "voluptas"),
    "rag": ("rag-chat / rag-ingest", "AI inference", "left", r"(?i)rag[-_]?(chat|ingest)|:9150\b|:9050\b", "agent-composer"),
    "ollama": ("Ollama", "AI inference", "left", r"(?i)ollama|:11434\b", None),
    "openai": ("OpenAI-compatible API", "AI inference", "left", r"(?i)api\.openai|\bopenai\b", None),
    "anthropic": ("Anthropic API", "AI inference", "left", r"(?i)\banthropic\b", None),
    "nudenet": ("NudeNet", "Moderation", "left", r"(?i)nudenet", None),
    "singguard": ("SingGuard", "Moderation", "left", r"(?i)sing_?guard", None),
    "qdrant": ("Qdrant", "Data stores", "right", r"(?i)qdrant|:6333\b", None),
    "postgres": ("Postgres", "Data stores", "right", r"(?i)psycopg|postgres(ql)?://|asyncpg", None),
    "redis": ("Redis", "Data stores", "right", r"(?i)\bredis\b", None),
    "s3": ("S3 / MinIO", "Data stores", "right", r"(?i)minio|boto3", None),
    "ipfs": ("IPFS", "Chain", "right", r"(?i)\bipfs\b|pinata", None),
    "ethereum": ("Ethereum (ERC-721)", "Chain", "right", r"(?i)\bweb3\b|erc-?721|\bethers\b", None),
    "mithrandir": ("mithrandir", "Ops", "right", r"(?i)mithrandir", None),
    "huggingface": ("Hugging Face", "ML tooling", "top", r"(?i)huggingface|hf_hub", None),
    "diffusers": ("diffusers", "ML tooling", "top", r"\bdiffusers\b", None),
    "trainers": ("kohya / OneTrainer", "ML tooling", "top", r"(?i)kohya|onetrainer", None),
    "geo": ("GDAL / PDAL", "Geo tooling", "top", r"(?i)\bpdal\b|\bgdal\b|osgeo|rasterio", None),
}
_SERVICE_RE = {k: re.compile(v[3]) for k, v in SERVICES.items()}


# Lower-case words, one of which is in any text a service's pattern matches. A pattern runs only on a file holding one:
# a substring test is far cheaper than a case-insensitive regex, and running every pattern over every mirror took about
# 10 s per rebuild. tests/test_hot_paths.py holds each branch of each pattern to a word here.
SERVICE_WORDS: dict[str, tuple[str, ...]] = {
    "comfyui": ("comfy",), "rag": ("rag", ":9150", ":9050"), "ollama": ("ollama", ":11434"), "openai": ("openai",),
    "anthropic": ("anthropic",), "nudenet": ("nudenet",), "singguard": ("guard",), "qdrant": ("qdrant", ":6333"),
    "postgres": ("psycopg", "postgres", "asyncpg"), "redis": ("redis",), "s3": ("minio", "boto3"),
    "ipfs": ("ipfs", "pinata"), "ethereum": ("web3", "erc", "ethers"), "mithrandir": ("mithrandir",),
    "huggingface": ("huggingface", "hf_hub"), "diffusers": ("diffusers",), "trainers": ("kohya", "onetrainer"),
    "geo": ("pdal", "gdal", "osgeo", "rasterio"),
}

_cache: dict[str, Any] = {"key": None, "data": None}
_lock = threading.Lock()


# ── ecosystem doc ────────────────────────────────────────────────────────────

def parse_ecosystem_doc(text: str) -> tuple[dict[str, dict[str, str]], list[tuple[str, str]]]:
    """(repo → {area, role, url}, documented flow edges as (from, to) short names)."""
    repos: dict[str, dict[str, str]] = {}
    for m in re.finditer(r"^\|\s*([^|]+?)\s*\|\s*\[([\w.-]+)\]\(([^)]+)\)\s*\|\s*([^|]+?)\s*\|\s*$", text, re.M):
        name = m.group(2)
        if name in repos:
            raise ValueError(f"Duplicate repository entry in ecosystem doc: {name}")
        repos[name] = {"area": m.group(1), "url": m.group(3), "role": m.group(4)}
    flow: list[tuple[str, str]] = []
    # the first fence in the section, tolerating a language tag, CRLF and prose before it
    text = text.replace("\r\n", "\n")
    section = re.search(r"^## Ecosystem flow\b[^\n]*\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    block = re.search(r"^[ \t]*```[^\n]*\n(.*?)^[ \t]*```", section.group(1), re.S | re.M) if section else None
    if not block:
        return repos, flow
    grid = block.group(1).splitlines()

    name = r"(?<![A-Za-z0-9])[a-z][a-z0-9-]*(?![A-Za-z0-9])"
    group_re = re.compile(rf"{name}(?:\s*/\s*{name})*")

    def groups_in(segment: str) -> list[list[str]]:
        """Runs of names joined by "/" ("curator / cull"); anything else (prose, a parallel
        column) separates runs, so only the run touching an arrow is connected through it."""
        segment = re.sub(r"\([^)]*\)", " ", segment)
        return [re.findall(name, m.group(0)) for m in group_re.finditer(segment)]

    for line in grid:
        if "──►" not in line or ":" in line.split("──►")[0]:
            continue  # skip "Shared AI / RAG:" style legend lines
        parts = [groups_in(p) for p in line.split("──►")]
        parts = [p for p in parts if p]  # "(train)" drops out, chaining forge → proof
        for left, right in zip(parts, parts[1:], strict=False):  # adjacent pairs
            flow += [(a, b) for a in left[-1] for b in right[0]]

    def word_at(row: int, col: int) -> str | None:
        if not (0 <= row < len(grid)) or col >= len(grid[row]):
            return None
        line = grid[row]
        if not re.match(r"[a-z0-9-]", line[col]):
            return None
        a = col
        while a > 0 and re.match(r"[a-z0-9-]", line[a - 1]):
            a -= 1
        b = col
        while b < len(line) and re.match(r"[a-z0-9-]", line[b]):
            b += 1
        return line[a:b]

    for r, line in enumerate(grid):
        for c, ch in enumerate(line):
            if ch != "▼":
                continue
            up = r - 1
            while up >= 0 and c < len(grid[up]) and grid[up][c] == "│":
                up -= 1
            src, dst = word_at(up, c), word_at(r + 1, c)
            if src and dst:
                flow.append((src, dst))
    return repos, list(dict.fromkeys(flow))


def _resolve(short: str, names: set[str]) -> str | None:
    for cand in (short, f"argus-{short}"):
        if cand in names:
            return cand
    return None


# ── code scan ────────────────────────────────────────────────────────────────

def _scan(repos: list[Any]) -> tuple[dict[str, dict[str, list]], dict[str, dict[str, list]], dict[str, int]]:
    """(imports[a][b] = evidence, uses[a][service] = evidence, files scanned per repo)."""
    from auditor.repo_resolver import RESOLVE_ERRORS, resolve_scan_root
    from wiki.sources import MAX_FILE_CHARS, read_text, source_files

    modules = {r.name: r.name.replace("-", "_") for r in repos}
    import_re = {n: re.compile(rf"^\s*(?:from|import)\s+{m}\b", re.M) for n, m in modules.items()}
    any_import = re.compile(rf"^\s*(?:from|import)\s+(?:{'|'.join(map(re.escape, modules.values()))})\b", re.M)
    imports: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    uses: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    files: Counter = Counter()
    for repo in repos:
        try:
            root = resolve_scan_root(repo)
            paths = source_files(repo)
        except RESOLVE_ERRORS:  # a missing mirror just has no edges
            continue
        for f in paths:
            rel = f.relative_to(root).as_posix()
            if rel.startswith("tests/") or "/tests/" in rel or Path(rel).name.startswith("test_"):
                continue
            text = read_text(f)
            if text is None or len(text) > MAX_FILE_CHARS:
                continue
            files[repo.name] += 1
            if any_import.search(text):
                for other, rx in import_re.items():
                    if other != repo.name and (m := rx.search(text)):
                        imports[repo.name][other].append({"path": rel, "line": text.count("\n", 0, m.start()) + 1})
            low = text.lower()
            for sid, rx in _SERVICE_RE.items():
                if any(w in low for w in SERVICE_WORDS[sid]) and (m := rx.search(text)):
                    uses[repo.name][sid].append({"path": rel, "line": text.count("\n", 0, m.start()) + 1})
    return imports, uses, dict(files)


# ── what kind of package a repo is (from its files, not the declared role) ──
FACET_ORDER = ["UI", "API", "CLI", "library", "infra", "CI", "template"]
_API_RE = re.compile(r"FastAPI\(|APIRouter\(|Flask\(|Starlette\(|express\(\)|from aiohttp import web|@app\.(?:get|post|route)\(")
_CLI_RE = re.compile(r"\btyper\.Typer\(|@click\.(?:command|group)|argparse\.ArgumentParser\(")
_UI_EXT = (".tsx", ".jsx", ".vue", ".svelte", ".astro")
_UI_DEPS = re.compile(r'"(?:vite|next|react|svelte|astro|vue)"\s*:')
_SKIP = re.compile(r"(^|/)(tests?|docs?|examples?|vendor|node_modules|dist|build)/")


def _facets(path: str) -> list[dict[str, str]]:
    """UI / API / CLI / library / infra / CI / template, each with one piece of evidence."""
    import tomllib

    root = Path(path)
    try:
        r = subprocess.run(["git", "-C", path, "ls-files"], capture_output=True, text=True, timeout=10)
        files = [f for f in r.stdout.splitlines() if f and not _SKIP.search(f)] if r.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired):
        files = []
    found: dict[str, str] = {}

    def text(rel: str) -> str:
        try:
            p = safe_join(root, rel, label="tracked path")
            return p.read_text(encoding="utf-8", errors="replace") if p.stat().st_size < 400_000 else ""
        except (OSError, PathRefused):
            return ""

    def hit(facet: str, evidence: str) -> None:
        found.setdefault(facet, evidence)

    for rel in files:
        if rel.endswith(_UI_EXT):
            hit("UI", rel)
        elif rel.endswith("package.json") and _UI_DEPS.search(text(rel)):
            hit("UI", rel)
        elif rel.endswith(".tf"):
            hit("infra", rel)
        elif Path(rel).name in ("copier.yml", "copier.yaml", "cookiecutter.json"):
            hit("template", rel)
        elif rel.startswith(".github/workflows/") and "workflow_call" in text(rel):
            hit("CI", rel)
        elif rel.endswith((".py", ".ts", ".js", ".mjs")) and ("API" not in found or "CLI" not in found):
            src = text(rel)
            for facet, rx in (("API", _API_RE), ("CLI", _CLI_RE)):
                if facet not in found and (m := rx.search(src)):
                    hit(facet, f"{rel}:{src.count(chr(10), 0, m.start()) + 1}")
    if "infra" in found:
        found.pop("CI", None)  # an infra repo's workflows deploy it; they aren't a CI product
    pyproject = root / "pyproject.toml"
    if pyproject.is_file() and "pyproject.toml" in files:
        try:
            proj = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project") or {}
        except (ValueError, OSError):
            proj = {}
        if proj.get("scripts"):
            hit("CLI", "pyproject.toml [project.scripts]")
        if proj.get("name") and "template" not in found:
            hit("library", f"pyproject.toml: {proj['name']}")
    return [{"facet": f, "evidence": found[f]} for f in FACET_ORDER if f in found]


def _badges(facets: list[dict[str, str]]) -> list[str]:
    """At most two short tags for the map: UI and/or API, else the repo's main kind."""
    names = [f["facet"] for f in facets]
    main: list[str] = [n for n in ("UI", "API") if n in names]
    return main or names[:1]


def _head(path: str) -> str:
    try:
        r = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    # without a commit, git echoes the literal "HEAD" (exit 128): that is not a revision
    return r.stdout.strip() if r.returncode == 0 else ""


# ── assembly ─────────────────────────────────────────────────────────────────

_build_lock = threading.Lock()  # one rebuild at a time; requests that arrive meanwhile reuse it
BUILD_TIMEOUT_S = 300


def _reap(ex: Any, deadline_s: float = 10.0) -> None:
    """Stop every worker of *ex* and make sure it's gone. SIGTERM first, SIGKILL for one that
    ignores it, and keep looking until none is alive: the pool can start a replacement worker
    while the first one is dying, and one terminate() pass would leave that one running.

    shutdown() sets the executor's ``_processes`` and ``_executor_manager_thread`` to None, so both
    are taken first: the manager thread keeps adding to that same process table after shutdown."""
    seen: dict[int, Any] = {}
    table = getattr(ex, "_processes", None)
    thread = getattr(ex, "_executor_manager_thread", None)

    def collect() -> None:
        for procs in (table, getattr(ex, "_processes", None)):
            for proc in list((procs or {}).values()):
                seen.setdefault(id(proc), proc)

    collect()
    stop = time.monotonic() + deadline_s
    ex.shutdown(wait=False, cancel_futures=True)
    while True:
        collect()
        alive = [p for p in seen.values() if p.is_alive()]
        if not alive or time.monotonic() > stop:
            break
        for proc in alive:
            proc.terminate()
        for proc in alive:
            proc.join(1)
            if proc.is_alive():
                proc.kill()
                proc.join(1)
    if thread is not None:
        thread.join(2)
    collect()
    for proc in seen.values():  # pick up anything the manager thread started on its way out
        if proc.is_alive():
            proc.kill()
            proc.join(1)
    if any(p.is_alive() for p in seen.values()):
        logger.warning("topology build: a worker survived SIGKILL")


def _build_isolated(out: Path, repos: list[Any], side: Path) -> dict[str, Any]:
    """Run :func:`_build` in a child process. Scanning every mirror is seconds of pure-Python
    CPU; in the API process it holds the GIL and stalls every other request."""
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor
    from concurrent.futures import TimeoutError as FutureTimeout

    ex = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
    try:
        # Inputs go in as arguments: the child imports this module afresh and sees only defaults.
        result = ex.submit(_build, out, repos, side, _ecosystem_doc()).result(timeout=BUILD_TIMEOUT_S)
    except FutureTimeout:
        # A running future can't be cancelled and shutdown(wait=True) would wait for it, so the
        # timeout only bounds anything if the hung child is killed.
        _reap(ex)
        raise
    except BaseException:
        ex.shutdown(wait=False, cancel_futures=True)
        raise
    ex.shutdown(wait=True)
    return result


def topology_data(output_dir: str | Path, *, isolate: bool = False) -> dict[str, Any]:
    """The map's data, cached until a mirror's HEAD, the ecosystem doc or the sidecar changes.

    ``isolate`` (the API) rebuilds in a child process so the server stays responsive."""
    from auditor.config import load_ecosystem_config

    out = Path(output_dir)
    repos = [r for r in load_ecosystem_config().repos if r.enabled]
    side = out / "service_topology.json"
    doc = _ecosystem_doc()
    key = (str(out.resolve()), tuple((r.name, _head(r.path)) for r in repos),
           doc.stat().st_mtime if doc.is_file() else 0,
           side.stat().st_mtime if side.is_file() else 0)
    with _lock:
        if _cache["key"] == key:
            return _cache["data"]
    with _build_lock:
        with _lock:
            if _cache["key"] == key:  # built while this request waited
                return _cache["data"]
        data = _build_isolated(out, repos, side) if isolate else _build(out, repos, side)
        with _lock:
            _cache.update(key=key, data=data)
    return data


def _count(value: Any) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def _build(out: Path, repos: list[Any], side: Path, doc_path: Path | None = None) -> dict[str, Any]:
    from auditor.merge_poll import load_state, merge_poll_state_path

    names = {r.name for r in repos}
    doc_path = doc_path or _ecosystem_doc()
    doc = doc_path.read_text(encoding="utf-8") if doc_path.is_file() else ""
    meta, flow_short = parse_ecosystem_doc(doc)
    try:  # optional enrichment: a half-written or malformed sidecar just adds nothing
        topo = json.loads(side.read_text(encoding="utf-8")) if side.is_file() else {}
    except (OSError, ValueError):
        topo = {}
    if not isinstance(topo, dict):
        topo = {}
    topo_nodes, topo_edges = topo.get("nodes"), topo.get("edges")
    # inner entries of the wrong shape are dropped, like a malformed sidecar
    node_info = {n["name"]: n for n in (topo_nodes if isinstance(topo_nodes, list) else [])
                 if isinstance(n, dict) and isinstance(n.get("name"), str)}
    topo_edges = [e for e in (topo_edges if isinstance(topo_edges, list) else [])
                  if isinstance(e, dict) and isinstance(e.get("from"), str) and isinstance(e.get("to"), str)]
    try:
        poll = load_state(merge_poll_state_path(out)).get("repos") or {}
    except OSError as exc:  # optional enrichment, but say it is missing (an unreadable state reads as empty already)
        logger.warning("topology: no merge-poll state: %s", exc)
        poll = {}
    imports, uses, files = _scan(repos)

    nodes: list[dict[str, Any]] = []
    for r in repos:
        m = meta.get(r.name, {})
        slug = (poll.get(r.name) or {}).get("slug")
        nodes.append({
            "id": r.name, "label": r.name.removeprefix("argus-"), "kind": "repo",
            # brand stage (argus-cortex brand/): the colour of the package mark's single eye
            "group": stage_of(r.name) or "external", "mark": has_mark(r.name),
            "area": m.get("area", ""), "role": m.get("role", ""),
            "service_role": (node_info.get(r.name) or {}).get("role"),
            "violations": _count((node_info.get(r.name) or {}).get("violation_count")),
            "files": files.get(r.name, 0),
            "facets": (fc := _facets(r.path)), "badges": _badges(fc),
            "wiki": (out / "wiki" / r.name / "INDEX.json").is_file(),
            "github": f"https://github.com/{slug}" if slug else m.get("url"),
            "head": (poll.get(r.name) or {}).get("sha"),
        })

    edges: list[dict[str, Any]] = []
    for a, b in flow_short:
        src, dst = _resolve(a, names), _resolve(b, names)
        if src and dst and src != dst:
            edges.append({"source": src, "target": dst, "kind": "flow", "weight": 1, "label": "documented flow"})
    for a, targets in imports.items():
        for b, ev in targets.items():
            edges.append({"source": a, "target": b, "kind": "imports", "weight": len(ev),
                          "label": f"imports {b.replace('-', '_')}", "evidence": ev[:MAX_EVIDENCE]})

    used_services: set[str] = set()
    mentions: list[dict[str, Any]] = []
    for a, svcs in uses.items():
        for sid, ev in svcs.items():
            label, category, _side, _rx, provider = SERVICES[sid]
            target = provider if provider in names else f"svc:{sid}"
            if target == a:
                continue  # a repo "using" the service it provides
            rec = {"source": a, "target": target, "kind": "uses", "weight": len(ev), "service": sid,
                   "label": f"uses {label}", "evidence": ev[:MAX_EVIDENCE]}
            if len(ev) >= MIN_FILES:
                edges.append(rec)
                used_services.add(sid)
            else:
                mentions.append(rec)
    for sid in sorted(used_services):
        label, category, side_, _rx, provider = SERVICES[sid]
        if provider in names:
            continue
        nodes.append({"id": f"svc:{sid}", "label": label, "kind": "service", "category": category, "side": side_})

    from auditor.agent_pack import architecture_pack_id

    for e in topo_edges:
        if "violation" in str(e.get("kind")) and e.get("from") in names and e.get("to") in names:
            # The pack the ecosystem run filed for it (call-graph violations are "from → to").
            pack = architecture_pack_id(e["from"], "call_graph_violation", f"{e['from']} → {e['to']}")
            edges.append({"source": e["from"], "target": e["to"], "kind": "violation", "weight": 1,
                          "label": str(e.get("kind")).replace("_", " "), "pack": pack})

    groups = {s: label for s, (label, _l, _d) in STAGES.items()} | {"external": "Ecosystem dependency"}
    stage_colours = {s: {"light": light, "dark": dark} for s, (_label, light, dark) in STAGES.items()}
    return {
        "nodes": nodes, "edges": edges, "mentions": mentions, "groups": groups, "stage_colours": stage_colours,
        "counts": dict(Counter(e["kind"] for e in edges)),
        "topology_generated_at": topo.get("generated_at"),
        "min_files": MIN_FILES,
    }
