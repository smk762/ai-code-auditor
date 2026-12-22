"""Public export of the wiki: a gated, self-contained bundle for dragonhound.dev (#8, section 3).

dragonhound.dev is the only public copy of the docs: GitHub wikis were rejected so that there is
only one copy, and it has passed the gate.

``export()`` turns the internal wiki (``reports/wiki/``) into a bundle that a site build can
consume without reaching the auditor:

    <out>/manifest.json            repos, dev SHAs, pages, sha256 per file, bundle_sha256
    <out>/README.md                "generated, published at dragonhound.dev, do not edit"
    <out>/<repo>/<page>.html       an HTML fragment from the shared renderer, citations linked
                                   to the GitHub blob at the page's SHA

Built output only (no browsable markdown): the bundle is consumed by the site build, which pins
an argus-docs commit and its bundle_sha256 in dragonhound-site's docs.lock.json.

Scope is decided at export time from GitHub, never from a list: a repo is exported only if its
name starts with ``argus-``, GitHub reports it public, and it has a built wiki. A failed lookup
counts as private. "Notable findings" (built from audit data) is never exported, nor is the
internal INDEX (dropped claims, citation stats, cited-file hashes).

The opsec gate fails closed: a page is refused whole, never redacted, if it contains a private
or link-local IP, a home or mount path, an email address, a LAN hostname, the name of a private
ecosystem repo (argus ones included: a private or unlooked-up argus repo is no more public than any
other), or any term from the private deny-list (a file outside
the repo; the export refuses to run without it). Refused pages are listed in a report written
*outside* the bundle, since the report quotes what leaked. A repo with any refused page is left
out entirely rather than shipped half-documented.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from argus_cortex.fs import PathRefused, safe_join, safe_name
from argus_cortex.hashing import sha256_hex

from auditor import secret_screen

PUBLIC_PAGES = ("overview", "architecture", "interfaces", "integration")  # never "findings"
DEFAULT_DENYLIST = Path.home() / ".config" / "ai-code-auditor" / "opsec-denylist.txt"
OWNER = "smk762"

# an address may end a sentence ("… at 192.168.200.9."), so only a dot followed by a digit
# means "part of a longer dotted number"
_IPV4 = re.compile(r"(?<!\d)(?<!\d\.)(\d{1,3}(?:\.\d{1,3}){3})(?!\d)(?!\.\d)")
_IPV6_LOCAL = re.compile(r"(?i)\b(fe80|fc[0-9a-f]{2}|fd[0-9a-f]{2}):[0-9a-f:]+")
_PATHS = re.compile(r"(?<![\w.])(/home/[\w.-]+|/Users/[\w.-]+|/root/|/mnt/[\w.-]+|/media/[\w.-]+|[A-Za-z]:\\Users\\)")
_EMAIL = re.compile(r"\b[\w.+-]+@([\w-]+\.)+[A-Za-z]{2,}\b")
_EMAIL_OK = re.compile(r"(?i)@(example\.(com|org|net)|[\w.-]+\.invalid|users\.noreply\.github\.com)$")
_LAN_HOST = re.compile(r"(?i)\b[a-z0-9-]+\.(lan|local|internal|home\.arpa|localdomain)\b")
_MERMAID = re.compile(r"^```mermaid\n.*?^```\n?", re.M | re.S)


@dataclass
class Refusal:
    repo: str
    page: str
    reason: str
    match: str


@dataclass
class ExportReport:
    exported: dict[str, list[str]] = field(default_factory=dict)
    refused: list[Refusal] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)
    out_dir: str = ""
    bundle_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"exported": self.exported, "skipped": self.skipped, "out_dir": self.out_dir,
                "bundle_sha256": self.bundle_sha256,
                "refused": [r.__dict__ for r in self.refused]}


# ── the gate ─────────────────────────────────────────────────────────────────

def load_denylist(path: str | Path | None = None) -> list[str]:
    """Private terms (machine names, personal names, …), one per line, # comments allowed."""
    p = Path(path or os.getenv("AI_AUDIT_OPSEC_DENYLIST") or DEFAULT_DENYLIST)
    if not p.is_file():
        raise FileNotFoundError(
            f"opsec deny-list not found at {p}: the public export won't run without it. "
            "Create it (one private term per line) or set AI_AUDIT_OPSEC_DENYLIST.")
    terms = [t for t in (ln.split("#", 1)[0].strip() for ln in p.read_text(encoding="utf-8").splitlines()) if t]
    if not terms:  # an empty or comment-only file filters nothing: fail closed as for a missing one
        raise ValueError(f"opsec deny-list at {p} contains no terms: the public export won't run without them.")
    return terms


def _bad_ip(text: str) -> str | None:
    for m in _IPV4.finditer(text):
        try:
            ip = ipaddress.IPv4Address(m.group(1))
        except ValueError:
            continue
        if (ip.is_private or ip.is_link_local) and not ip.is_loopback and not ip.is_unspecified:
            return m.group(1)
    m = _IPV6_LOCAL.search(text)
    return m.group(0) if m else None


def gate(text: str, denylist: list[str], private_names: list[str]) -> tuple[str, str] | None:
    """(reason, matched text) for the first thing that must not go public, else None.

    Names and terms match unless they are part of a longer alphanumeric word, so
    ``VOLUPTAS_URL`` and ``argus-voluptas`` name voluptas but ``dragonhound`` doesn't name Dragon.
    """
    if ip := _bad_ip(text):
        return "private or link-local IP", ip
    if m := _PATHS.search(text):
        return "home or mount path", m.group(0)
    for m in _EMAIL.finditer(text):
        if not _EMAIL_OK.search(m.group(0)):
            return "email address", m.group(0)
    if m := _LAN_HOST.search(text):
        return "LAN hostname", m.group(0)
    # a blank entry escapes to a zero-width pattern that matches at every non-alphanumeric
    # boundary, so it would refuse nearly all text and report an empty match; a term is matched without the
    # spaces around it, which would otherwise keep it from matching at the start or end of a sentence
    for name in (n.strip() for n in private_names):
        if not name:
            continue
        if re.search(rf"(?i)(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", text):
            return "private repo named", name
    for term in (t.strip() for t in denylist):
        if not term:
            continue
        if re.search(rf"(?i)(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", text):
            return "deny-listed term", term
    return None


# ── scrubbing the inputs of the public variant ("placeholders at the source") ──

def _ascii_ci_term(term: str) -> str:
    """Escape ``term`` so only ASCII letters fold case.

    ``(?i)`` folds extra Unicode letters onto ASCII (ſ matches s, İ matches i).
    The matched span's ``.lower()`` is then not a lookup key, and ``re.sub`` raises
    KeyError. Keys are the lowercased names, so ASCII case classes are enough.
    """
    parts: list[str] = []
    for ch in term:
        if "a" <= ch <= "z":
            parts.append(f"[{ch}{ch.upper()}]")
        else:
            parts.append(re.escape(ch))
    return "".join(parts)


@dataclass
class Scrubber:
    """Replaces private names and deny-listed terms in model inputs with neutral wording.

    Private ecosystem repos are described by their area in the ecosystem doc ("an external
    ComfyUI service"); deny-listed terms become "an internal host". The gate still checks the
    output: scrubbing lowers the refusal rate, it isn't the safety net.
    """
    denylist: list[str]
    private: dict[str, str]  # private repo name → neutral description

    def __call__(self, text: str) -> str:
        # one pass, longest first: replacing "foo" before "foo-bar" would leave "<desc>-bar", leaking
        # the rest of the longer name (and a replacement is never rescanned for another term)
        lookup = {t.lower(): "an internal host" for t in self.denylist if t}
        lookup |= {n.lower(): desc for n, desc in self.private.items() if n}
        if lookup:
            # ASCII case only, and never index a span that is not a key: (?i) can match
            # a Unicode fold (ſ, İ) whose .lower() is not the lowercased name
            alt = "|".join(_ascii_ci_term(t) for t in sorted(lookup, key=len, reverse=True))
            text = re.sub(rf"(?<![A-Za-z0-9])(?:{alt})(?![A-Za-z0-9])",
                          lambda m: lookup.get(m.group(0).lower(), m.group(0)), text)
        text = _PATHS.sub("<path>", text)
        text = _LAN_HOST.sub("<host>", text)
        # replace exactly the matched spans: str.replace would also hit "10.0.0.1" inside "110.0.0.12"
        return _IPV4.sub(lambda m: "<host>" if _bad_ip(m.group(1)) else m.group(0), text)


# the ops sections end the public doc: at the start of the text too, whatever the case or spacing
_OPS_HEADING = re.compile(r"(?im)^[ \t]*##[ \t]+(?:deployment[ \t]+notes|night[ \t]+conductor)\b")
_ROW_OR_ITEM = re.compile(r"^\s*(?:\||[-*+][ \t]|\d+[.)][ \t])")


def public_ecosystem_doc(text: str, private_names: list[str]) -> str:
    """The ecosystem doc for public pages: no deployment or ops sections, no rows or list items
    describing a private repo (prose mentions are left to the scrubber, and the gate checks the output)."""
    if m := _OPS_HEADING.search(text):
        text = text[:m.start()]
    names = [re.compile(rf"(?i)(?<![A-Za-z0-9]){re.escape(n)}(?![A-Za-z0-9])") for n in private_names if n]
    keep = []
    for line in text.splitlines():
        if "not scanned (integration only)" in line.lower():
            continue
        if _ROW_OR_ITEM.match(line) and any(n.search(line) for n in names):
            continue  # a table row or list item describing a private repo
        keep.append(line)
    return "\n".join(keep).rstrip() + "\n"


def scrubber_for(denylist: list[str], private_names: list[str], ecosystem_text: str) -> Scrubber:
    areas = {m.group(2): m.group(1) for m in re.finditer(
        r"^\|\s*([^|]+?)\s*\|\s*\[([\w.-]+)\]\([^)]+\)\s*\|", ecosystem_text, re.M)}
    return Scrubber(denylist, {n: (f"an external {areas[n]} service" if n in areas else "an external service")
                               for n in private_names})


def public_inputs(denylist_path: str | Path | None = None,
                  visibility: Callable[[str], str | None] | None = None) -> tuple[Scrubber, str, dict[str, str | None]]:
    """(scrubber, public ecosystem doc, visibility per configured repo) for a public build."""
    from auditor.config import load_ecosystem_config
    from auditor.merge_poll import github_token
    from wiki.pages import ECOSYSTEM_DOC

    denylist = load_denylist(denylist_path)
    token = github_token()
    lookup = visibility or (lambda r: github_visibility(r, token))
    # every configured repo, enabled or not: a disabled private repo is still private
    vis = {r.name: lookup(r.name) for r in load_ecosystem_config().repos}
    private_names = private_repo_names(vis)
    raw = ECOSYSTEM_DOC.read_text(encoding="utf-8") if ECOSYSTEM_DOC.is_file() else ""
    scrub = scrubber_for(denylist, private_names, raw)
    return scrub, scrub(public_ecosystem_doc(raw, private_names)), vis


# ── scope ────────────────────────────────────────────────────────────────────

def private_repo_names(vis: dict[str, str | None]) -> list[str]:
    """Every repo the gate must not let a public page name: anything not reported public by GitHub,
    argus-* included (a private argus repo, or one whose lookup failed, is still private)."""
    return sorted(n for n, v in vis.items() if v != "public")


def github_visibility(repo: str, token: str = "") -> str | None:
    """'public' / 'private' from the GitHub API; None if the lookup fails (treated as private)."""
    import urllib.error
    import urllib.request

    from auditor import http_open

    req = urllib.request.Request(f"https://api.github.com/repos/{OWNER}/{repo}",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "ai-code-auditor",
                                          **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with http_open.urlopen(req, timeout=15) as resp:
            raw = resp.read(1 * 1024 * 1024 + 1)
        if len(raw) > 1 * 1024 * 1024:
            return None
        return json.loads(raw.decode("utf-8")).get("visibility")
    except (urllib.error.URLError, OSError, ValueError):
        return None


# ── export ───────────────────────────────────────────────────────────────────

# Covers content only (not the top-level manifest.json, whose timestamp changes on every export), so an
# export that changes nothing keeps the same bundle hash and needs no new commit or pin bump.
# The string is unchanged from when the rule matched any file named manifest.json: the export never
# writes a nested one, so every bundle it produces hashes the same under both rules.
BUNDLE_HASH_ALGORITHM = "sha256 of the sorted lines '<sha256 of file>  <path>\\n' over every file except manifest.json"


def bundle_sha256(file_hashes: dict[str, str]) -> str:
    return hashlib.sha256("".join(f"{file_hashes[k]}  {k}\n" for k in sorted(file_hashes)).encode()).hexdigest()


def bundle_hash_of(directory: str | Path) -> str:
    """Recompute a bundle's hash from its files (what a consumer does to verify a pin)."""
    d = Path(directory)
    files = {f.relative_to(d).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
             for f in d.rglob("*")
             # only the root manifest is exempt: a nested manifest.json is content like any other file
             if f.is_file() and f.relative_to(d).as_posix() != "manifest.json" and ".git" not in f.relative_to(d).parts}
    return bundle_sha256(files)


def _pypi_name(repo_path: str | None) -> str | None:
    import tomllib

    if not repo_path:  # Path("") would read the process CWD's pyproject.toml
        return None
    p = Path(repo_path) / "pyproject.toml"
    try:
        return (tomllib.loads(p.read_text(encoding="utf-8")).get("project") or {}).get("name")
    except (OSError, ValueError):
        return None


GENERATOR = "ai-code-auditor wiki export"


def _check_replaceable(dest: Path) -> None:
    """Refuse to replace anything but nothing, an empty dir or a previous bundle (never a caller's tree)."""
    if not dest.exists():
        return
    if not dest.is_dir():
        raise RuntimeError(f"refusing to replace {dest}: not a directory")
    if not any(dest.iterdir()):
        return
    try:
        generator = json.loads((dest / "manifest.json").read_text(encoding="utf-8")).get("generator")
    except (OSError, ValueError, AttributeError):
        generator = None
    if generator != GENERATOR:
        raise RuntimeError(f"refusing to replace {dest}: it is not a previous wiki export bundle")


def export(output_dir: str | Path, out: str | Path | None = None, *, denylist_path: str | Path | None = None,
           visibility: Callable[[str], str | None] | None = None) -> ExportReport:
    from auditor.profile import refuse

    refuse("the public wiki export")  # public or suite-only (auditor/profile.py)
    from auditor.config import load_ecosystem_config
    from auditor.ui import render_markdown
    from auditor.ui_wiki import link_citations

    src = Path(output_dir) / "wiki"
    dest = Path(out or Path(output_dir) / "wiki_public")
    denylist = load_denylist(denylist_path)  # fail closed before touching anything
    _check_replaceable(dest)
    from auditor.merge_poll import github_token

    token = github_token()
    lookup = visibility or (lambda r: github_visibility(r, token))
    configured = load_ecosystem_config().repos
    repos = {r.name: r for r in configured if r.enabled}
    # the gate knows every configured repo, enabled or not: a disabled private repo is still private
    vis = {name: lookup(name) for name in sorted({r.name for r in configured})}
    private_names = private_repo_names(vis)

    report = ExportReport(out_dir=str(dest))
    staged: dict[str, dict[str, Any]] = {}
    for name in sorted(repos):
        if not name.startswith("argus-"):
            report.skipped[name] = "not an argus repo (internal only)"
            continue
        if vis[name] != "public":
            report.skipped[name] = (f"GitHub visibility: {vis[name]}" if vis[name] else
                                    "GitHub visibility lookup failed: check the GitHub token and network, then re-run "
                                    "the export")
            continue
        # the public variant (built from scrubbed inputs) wins over the internal pages
        try:
            public_base = safe_join(src, f"_public/{name}", label="wiki repo")
            internal_base = safe_join(src, name, label="wiki repo")
        except PathRefused:
            report.skipped[name] = "repo name is not a safe wiki path"
            continue
        base = public_base if (public_base / "INDEX.json").is_file() else internal_base
        # every reason below ends with what to do; a full build rewrites each page's INDEX entry
        rebuild = f"`ai-audit wiki build --public --repos {name}` (--dry-run first; it is paid)"
        try:
            idx = json.loads((base / "INDEX.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            report.skipped[name] = f"no wiki built (no readable INDEX.json): build it with {rebuild}"
            continue
        pages, refused, missing = [], False, ""
        for entry in idx.get("pages", []):
            if entry.get("slug") not in PUBLIC_PAGES or entry.get("stale"):
                continue
            title = entry.get("title")
            # a page that can't be listed or read leaves the repo out, never the export, and never half-shipped.
            # Each reason names the page (a public slug) and what to do, never a host path.
            if not isinstance(title, str) or not title.strip():
                missing = f"the INDEX entry for page '{entry['slug']}' has no title"
                break
            try:
                # the page file must stay inside the repo's wiki dir (links followed), or the repo is left out
                md = safe_join(base, entry["file"], label="page file").read_text(encoding="utf-8")
            except PathRefused:
                missing = f"the INDEX entry for page '{entry['slug']}' points outside the repo's wiki folder"
                break
            except (OSError, KeyError, TypeError, UnicodeDecodeError):
                missing = f"a listed page could not be read (page '{entry['slug']}')"
                break
            md = _MERMAID.sub("", md)  # diagrams are omitted until they are rendered to SVG at build time
            # screened as markdown, before rendering can split a value (emphasis, autolinks, escaping), and so the
            # placeholder is escaped into visible text rather than read as an HTML tag (#759 task 3)
            md = secret_screen.redact(md, where=f"public wiki {name}/{entry['slug']}")
            # ``<secret:kind>`` reads as a CommonMark autolink: escaped, it renders as the text it is
            md = secret_screen.PLACEHOLDER_RE.sub(lambda m: "\\" + m.group(0), md)
            hit = gate(md, denylist, private_names) or gate(title, denylist, private_names)
            if hit:
                report.refused.append(Refusal(name, entry["slug"], *hit))
                refused = True
                continue
            sha = entry.get("source_sha") or idx.get("source_sha")
            html = render_markdown(link_citations(md, f"{OWNER}/{name}", sha, getattr(repos[name], "subpath", "") or ""))
            pages.append({"slug": entry["slug"], "title": title, "md": md, "html": html,
                          "source_sha": sha, "generated_at": entry.get("generated_at")})
        if missing:
            report.skipped[name] = f"{missing} (repo left out whole): rebuild the wiki index for this repo with {rebuild}"
            continue
        if refused:
            report.skipped[name] = ("a page was refused by the opsec gate (repo left out whole): see this report's "
                                    "`refused` entries for the page and match, then fix its source and rebuild with "
                                    f"{rebuild}")
            continue
        if not pages:
            report.skipped[name] = (f"no exportable pages (none of {', '.join(PUBLIC_PAGES)} is built and not stale): "
                                    f"rebuild with {rebuild}")
            continue
        staged[name] = {"sha": idx.get("source_sha"), "branch": idx.get("branch"), "built_at": idx.get("built_at"),
                        "github": f"https://github.com/{OWNER}/{name}", "pypi": _pypi_name(repos[name].path),
                        "pages": pages}

    # write the bundle from scratch so removed repos and pages disappear (--delete semantics), in a
    # staging sibling that replaces ``dest`` only once it has passed the final gate
    final = dest
    _remove_stale_staging(final)
    dest = dest.parent / f".{final.name}.staging-{os.getpid()}"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    try:
        _write_bundle(dest, final, staged, report, denylist, private_names)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)  # never leave a half-built (or gate-failed) staging dir
        raise
    report_path = Path(output_dir) / "wiki_public_report.json"  # outside the bundle: it quotes what leaked
    report_path.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")
    return report


def _remove_stale_staging(final: Path) -> None:
    """Remove staging dirs left by earlier exports to *final* whose process is gone (a crash or
    kill mid-build); a live process's staging dir is left alone."""
    if not final.parent.is_dir():
        return
    for p in final.parent.glob(f".{final.name}.staging-*"):
        pid = p.name.rsplit("-", 1)[-1]
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            os.kill(int(pid), 0)
            continue  # still running
        except ProcessLookupError:
            pass
        except OSError:
            continue  # exists, just not ours to signal
        shutil.rmtree(p, ignore_errors=True)


def _write_bundle(dest: Path, final: Path, staged: dict[str, dict[str, Any]], report: ExportReport,
                  denylist: list[str], private_names: list[str]) -> None:
    """Write the bundle into the staging dir *dest*, gate it, and swap it in for *final*."""
    manifest: dict[str, Any] = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                "generator": GENERATOR, "repos": {}}
    hashes: dict[str, str] = {}
    for name, r in staged.items():
        repo_name = safe_name(name, label="repo")
        repo_dir = safe_join(dest, repo_name, label="repo")
        repo_dir.mkdir()
        files = []
        for p in r["pages"]:
            slug = safe_name(p["slug"], label="page slug")
            rel = f"{repo_name}/{slug}.html"
            # leaves the host (the public docs site): pages built before the build screened them too (#759 task 3)
            p["html"] = secret_screen.PLACEHOLDER_RE.sub(  # escaped, so a browser shows it rather than hiding a tag
                lambda m: m.group(0).replace("<", "&lt;").replace(">", "&gt;"),
                secret_screen.redact(p["html"], where=f"public wiki {rel}"))
            safe_join(repo_dir, f"{slug}.html", label="page").write_text(p["html"], encoding="utf-8")
            hashes[rel] = sha256_hex(p["html"].encode())
            files.append({"slug": p["slug"], "title": p["title"], "html": rel, "sha256": hashes[rel],
                          "source_sha": p["source_sha"], "generated_at": p["generated_at"]})
        manifest["repos"][name] = {k: r[k] for k in ("sha", "branch", "built_at", "github", "pypi")} | {"pages": files}
        report.exported[name] = [p["slug"] for p in r["pages"]]
    readme = ("# Argus suite docs (generated)\n\nGenerated by ai-code-auditor from each repo's `dev` branch and "
              "published at https://dragonhound.dev. Do not edit: every export replaces this content. "
              "`manifest.json` records the source SHA of each repo and the sha256 of every file.\n")
    (dest / "README.md").write_text(readme, encoding="utf-8")
    hashes["README.md"] = sha256_hex(readme.encode())
    manifest["bundle_sha256"] = bundle_sha256(hashes)
    manifest["bundle_sha256_algorithm"] = BUNDLE_HASH_ALGORITHM
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    report.bundle_sha256 = manifest["bundle_sha256"]
    # final belt-and-braces pass over everything written (the bundle must never ship a gate failure)
    for f in dest.rglob("*"):
        if f.is_file() and (hit := gate(f.read_text(encoding="utf-8"), denylist, private_names)):
            raise RuntimeError(f"opsec gate failed on the written bundle ({f.name}: {hit[0]}); bundle removed")
    _check_replaceable(final)  # still only a previous bundle (or nothing) after the build
    old = final.parent / f".{final.name}.old-{os.getpid()}"
    if final.exists():
        os.replace(final, old)
    try:
        os.replace(dest, final)
    except BaseException:
        if old.exists() and not final.exists():
            os.replace(old, final)  # put the previous bundle back rather than leave none
        raise
    if old.exists():
        shutil.rmtree(old)
