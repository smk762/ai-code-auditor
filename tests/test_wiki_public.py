from __future__ import annotations

import http.client
import json
from pathlib import Path

import pytest

from auditor.config import RepoConfig
from wiki import public


DENY = ["Jarrah", "holly"]


@pytest.mark.parametrize("text,reason", [
    ("db at 192.168.200.109:5432", "private or link-local IP"),
    ("Postgres lives at 192.168.200.109.", "private or link-local IP"),  # end of a sentence
    ("talks to 10.0.0.4", "private or link-local IP"),
    ("link-local 169.254.1.1", "private or link-local IP"),
    ("ipv6 fe80::1ff:fe23", "private or link-local IP"),
    ("cloned under /home/alice/mirrors/x", "home or mount path"),
    ("data in /mnt/nas", "home or mount path"),
    ("mail ops@company.com", "email address"),
    ("reach nas.lan or box.local", "LAN hostname"),
    ("renders through voluptas", "private repo named"),
    ("runs on JARRAH overnight", "deny-listed term"),
    ("persona alias holly", "deny-listed term"),
    ("reads VOLUPTAS_URL from the env", "private repo named"),  # inside an identifier
    ("the argus-voluptas bridge", "private repo named"),
])
def test_gate_refuses(text: str, reason: str) -> None:
    assert public.gate(text, DENY, ["voluptas"])[0] == reason


@pytest.mark.parametrize("text", [
    "binds 127.0.0.1:8188 and 0.0.0.0", "public 8.8.8.8", "see https://github.com/o/r/blob/x/a.py#L3",
    "user@example.com", "bot@users.noreply.github.com", "the dragonhound site",
    "version 1.2.3.4 of the schema", "release 10.0.0.4.1 notes", "a hollyhock (longer word: not the term)",
])
def test_gate_allows(text: str) -> None:
    assert public.gate(text, DENY, ["voluptas"]) is None


def test_blank_denylist_or_private_name_does_not_block_text() -> None:
    # an empty pattern matches between non-alphanumerics, so a blank config entry must not
    # refuse ordinary pages (and a whitespace-only entry must not either)
    text = "Built by `make`. See the docs.\n\nFine."
    assert public.gate(text, [""], []) is None
    assert public.gate(text, [], [""]) is None
    assert public.gate(text, [" ", "\t", "\n"], []) is None
    assert public.gate(text, [], [" ", "\t", "\n"]) is None
    assert public.gate("runs on JARRAH overnight", ["", " ", "Jarrah"], ["", "\n"]) == (
        "deny-listed term", "Jarrah")
    assert public.gate("the argus-voluptas bridge", ["", " "], ["", "voluptas"]) == (
        "private repo named", "voluptas")


def test_a_term_with_spaces_around_it_still_matches_at_a_sentence_edge() -> None:
    assert public.gate("deployed on Jarrah.", ["Jarrah "], []) == ("deny-listed term", "Jarrah")
    assert public.gate("voluptas calls it", [], [" voluptas"]) == ("private repo named", "voluptas")


def test_denylist_is_required(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AI_AUDIT_OPSEC_DENYLIST", raising=False)
    with pytest.raises(FileNotFoundError):
        public.load_denylist(tmp_path / "missing.txt")
    f = tmp_path / "deny.txt"
    f.write_text("# comment\nJarrah  # machine\n\nholly\n")
    assert public.load_denylist(f) == ["Jarrah", "holly"]


@pytest.fixture
def wiki(tmp_path: Path, monkeypatch) -> Path:
    out = tmp_path / "reports"

    def page(repo: str, slug: str, md: str, title: str = "") -> dict:
        d = out / "wiki" / repo
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{slug}.md").write_text(md)
        return {"slug": slug, "title": title or slug.title(), "file": f"{slug}.md", "source_sha": "abc123"}

    def index(repo: str, pages: list[dict]) -> None:
        (out / "wiki" / repo / "INDEX.json").write_text(json.dumps(
            {"repo": repo, "source_sha": "abc123", "branch": "dev", "built_at": "t", "pages": pages}))

    index("argus-good", [page("argus-good", "overview", "# Good\n\nBuilt by `make` [src/a.py:L1-L2].\n\n```mermaid\ngraph TD; A-->B\n```\n"),
                         page("argus-good", "interfaces", "# Interfaces\n\nCLI.\n"),
                         page("argus-good", "findings", "# Notable findings\n\nsecret stuff\n")])
    index("argus-leaky", [page("argus-leaky", "overview", "# Fine\n"),
                          page("argus-leaky", "integration", "# Integration\n\nPostgres at 192.168.200.109.\n")])
    index("argus-private", [page("argus-private", "overview", "# Hidden\n")])
    index("agent-composer", [page("agent-composer", "overview", "# Not argus\n")])

    pp = tmp_path / "m" / "argus-good"
    pp.mkdir(parents=True)
    (pp / "pyproject.toml").write_text('[project]\nname = "argus-good"\n')

    class _Cfg:
        repos = [RepoConfig("argus-good", str(pp)), RepoConfig("argus-leaky", "/x"), RepoConfig("argus-private", "/x"),
                 RepoConfig("argus-unbuilt", "/x"), RepoConfig("agent-composer", "/x"), RepoConfig("voluptas", "/x")]

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    (tmp_path / "deny.txt").write_text("Jarrah\n")
    return out


VIS = {"argus-good": "public", "argus-leaky": "public", "argus-private": "private", "argus-unbuilt": "public",
       "agent-composer": "public", "voluptas": "private"}


def test_export_bundle(wiki: Path) -> None:
    rep = public.export(wiki, denylist_path=wiki.parent / "deny.txt", visibility=VIS.get)
    b = wiki / "wiki_public"
    assert rep.exported == {"argus-good": ["overview", "interfaces"]}  # never "findings"
    assert rep.skipped["argus-leaky"].startswith("a page was refused")  # left out whole, incl. its clean page
    assert rep.skipped["argus-private"] == "GitHub visibility: private"
    assert rep.skipped["argus-unbuilt"].startswith("no wiki built") and rep.skipped["agent-composer"].startswith("not an argus")
    assert [(r.repo, r.page, r.reason) for r in rep.refused] == [("argus-leaky", "integration", "private or link-local IP")]
    assert sorted(p.name for p in b.iterdir()) == ["README.md", "argus-good", "manifest.json"]
    assert sorted(f.name for f in (b / "argus-good").iterdir()) == ["interfaces.html", "overview.html"]  # built output only
    html = (b / "argus-good" / "overview.html").read_text()
    assert "mermaid" not in html
    assert 'href="https://github.com/smk762/argus-good/blob/abc123/src/a.py#L1-L2"' in html
    m = json.loads((b / "manifest.json").read_text())["repos"]["argus-good"]
    assert m["sha"] == "abc123" and m["pypi"] == "argus-good" and len(m["pages"][0]["sha256"]) == 64
    manifest = json.loads((b / "manifest.json").read_text())
    assert manifest["bundle_sha256"] == public.bundle_hash_of(b) == rep.bundle_sha256
    report = json.loads((wiki / "wiki_public_report.json").read_text())  # outside the bundle
    assert report["refused"][0]["match"] == "192.168.200.109"
    assert "192.168" not in "".join(f.read_text() for f in b.rglob("*") if f.is_file())


def test_export_rewrites_bundle_and_treats_failed_lookups_as_private(wiki: Path) -> None:
    public.export(wiki, denylist_path=wiki.parent / "deny.txt", visibility=VIS.get)
    rep = public.export(wiki, denylist_path=wiki.parent / "deny.txt", visibility=lambda r: None)
    assert rep.exported == {} and rep.skipped["argus-good"].startswith("GitHub visibility lookup failed: check the GitHub token")
    assert not (wiki / "wiki_public" / "argus-good").exists()  # a repo that's no longer public disappears


def test_export_refuses_to_run_without_denylist(wiki: Path, monkeypatch) -> None:
    monkeypatch.delenv("AI_AUDIT_OPSEC_DENYLIST", raising=False)
    with pytest.raises(FileNotFoundError):
        public.export(wiki, denylist_path=wiki.parent / "nope.txt", visibility=VIS.get)
    assert not (wiki / "wiki_public").exists()


# ── public variant: scrubbed inputs ("placeholders at the source") ───────────

ECO = """| Area | Repo | Role |
|------|------|------|
| Captioning | [argus-good](https://github.com/o/argus-good) | Captions |
| ComfyUI | [voluptas](https://github.com/o/voluptas) | ComfyUI node |

**Not scanned (integration only):** mithrandir receives status.

## Ecosystem flow

```
  good ──► voluptas (ComfyUI :8188)
```

## Deployment notes (current)

| Jarrah `<STATEFUL_HOST>` | Postgres |
"""


def test_public_ecosystem_doc_and_scrubber() -> None:
    doc = public.public_ecosystem_doc(ECO, ["voluptas", "mithrandir"])
    assert "Deployment notes" not in doc and "Jarrah" not in doc and "Not scanned" not in doc
    assert "[voluptas]" not in doc and "argus-good" in doc  # private table row dropped
    scrub = public.scrubber_for(["Jarrah", "holly"], ["voluptas", "mithrandir"], ECO)
    out = scrub(doc + "\nuses VOLUPTAS and mithrandir on jarrah via holly, at 192.168.200.9:9000 or /home/u/x or nas.lan.")
    assert "an external ComfyUI service (ComfyUI :8188)" in out and "an external service" in out
    for leak in ("voluptas", "mithrandir", "jarrah", "holly", "192.168", "/home/", "nas.lan"):
        assert leak not in out.lower()
    assert public.gate(out, ["Jarrah", "holly"], ["voluptas", "mithrandir"]) is None


def test_public_build_scrubs_every_model_input(tmp_path: Path, monkeypatch, memdb) -> None:
    from tests.test_wiki import APP, FakeClient
    from wiki import pages as pages_mod
    from wiki.batch import Runner
    from wiki.build import build

    good = tmp_path / "m" / "argus-good"
    good.mkdir(parents=True)
    (good / "app.py").write_text(APP + "\nVOLUPTAS_URL = 'http://192.168.200.198:8188'  # on Jarrah\n")
    (good / "README.md").write_text("# good\nRenders via voluptas.\n")

    class _Cfg:
        repos = [RepoConfig("argus-good", str(good)), RepoConfig("argus-private", str(good)),
                 RepoConfig("voluptas", str(good))]
        output_dir = str(tmp_path / "reports")

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    eco = tmp_path / "ecosystem.md"
    eco.write_text(ECO)
    monkeypatch.setattr(pages_mod, "ECOSYSTEM_DOC", eco)
    (tmp_path / "deny.txt").write_text("Jarrah\n")
    vis = {"argus-good": "public", "argus-private": "private", "voluptas": "private"}.get
    out = tmp_path / "reports"
    fake = FakeClient()
    rep = build(None, out, runner=Runner(out, client=fake, poll_s=0), public=True,
                denylist_path=tmp_path / "deny.txt", visibility=vis)

    assert rep.repos["argus-private"].skipped == "not a public argus repo"
    assert rep.repos["voluptas"].skipped == "not a public argus repo"
    page_reqs = [r for batch in fake.batches_created for r in batch if r["params"]["model"].startswith("claude-opus")]
    # the publication rules come last, after the cached context both variants share (wiki/pages.py CACHE_1H)
    assert page_reqs and all(pages_mod.PUBLIC_RULES in r["params"]["system"][-1]["text"] for r in page_reqs)
    # every request of the public build, whatever its model; only the file notes are exempt, being the same
    # internal notes the internal wiki uses (their text is scrubbed where it enters a page's context)
    public_reqs = [r for batch in fake.batches_created for r in batch if not r["custom_id"].startswith("n-")]
    sent = json.dumps(public_reqs)
    for leak in ("voluptas", "Jarrah", "192.168.200.198"):
        assert leak.lower() not in sent.lower(), leak
    d = out / "wiki" / "_public" / "argus-good"
    idx = json.loads((d / "INDEX.json").read_text())
    assert idx["variant"] == "public" and [p["slug"] for p in idx["pages"]] == list(pages_mod.PAGES)
    assert not (d / "findings.md").exists() and not (out / "wiki" / "argus-good").exists()  # internal wiki untouched

    # the export picks the public variant
    rep2 = public.export(out, denylist_path=tmp_path / "deny.txt", visibility=vis)
    assert rep2.exported == {"argus-good": list(pages_mod.PAGES)}



def test_bundle_hash_ignores_manifest_timestamp(wiki: Path, monkeypatch) -> None:
    from datetime import datetime, timezone

    deny = wiki.parent / "deny.txt"
    clock = iter([datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 6, 1, 12, 30, tzinfo=timezone.utc)])

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(clock)

    monkeypatch.setattr(public, "datetime", _Clock)  # two exports, two different manifest timestamps
    first = public.export(wiki, denylist_path=deny, visibility=VIS.get).bundle_sha256
    stamp1 = json.loads((wiki / "wiki_public" / "manifest.json").read_text())["generated_at"]
    second = public.export(wiki, denylist_path=deny, visibility=VIS.get).bundle_sha256
    stamp2 = json.loads((wiki / "wiki_public" / "manifest.json").read_text())["generated_at"]
    assert stamp1 != stamp2
    assert first == second  # nothing changed, so no new commit or pin bump


# ── publish to the docs repo ─────────────────────────────────────────────────

def _bare(tmp_path: Path) -> str:
    import subprocess

    remote = tmp_path / "argus-docs.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    return str(remote)


def test_publish_commits_as_bot_only_on_change(wiki: Path, tmp_path: Path) -> None:
    import subprocess

    from wiki import publish as pub

    deny = wiki.parent / "deny.txt"
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    remote, co = _bare(tmp_path), tmp_path / "co"
    first = pub.publish(wiki / "wiki_public", repo=remote, checkout=co, push=True, denylist_path=deny, visibility=VIS.get)
    assert first["changed"] and first["pushed"] and first["pin"]["commit"] == first["commit"]
    log = subprocess.run(["git", "-C", remote, "log", "-1", "--format=%an <%ae>%n%B"], capture_output=True, text=True).stdout
    assert log.startswith("argus-docs-bot <noreply@dragonhound.dev>") and first["bundle_sha256"] in log
    assert (co / "argus-good" / "overview.html").exists() and not (co / "argus-leaky").exists()

    public.export(wiki, denylist_path=deny, visibility=VIS.get)  # same content, new timestamp
    again = pub.publish(wiki / "wiki_public", repo=remote, checkout=co, push=True, denylist_path=deny, visibility=VIS.get)
    assert not again["changed"] and not again["pushed"] and again["commit"] == first["commit"]

    (wiki / "wiki" / "argus-good" / "interfaces.md").write_text("# Interfaces\n\nCLI and API.\n")
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    third = pub.publish(wiki / "wiki_public", repo=remote, checkout=co, push=False, denylist_path=deny, visibility=VIS.get)
    assert third["changed"] and not third["pushed"] and third["commit"] != first["commit"]
    remote_head = subprocess.run(["git", "-C", remote, "rev-parse", "main"], capture_output=True, text=True).stdout.strip()
    assert remote_head == first["commit"]  # not pushed without --push


def test_a_write_that_fails_partway_leaves_no_file_to_block_the_next_one(wiki: Path, tmp_path: Path, monkeypatch) -> None:
    import errno
    import os

    from wiki import publish as pub

    deny = wiki.parent / "deny.txt"
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    co = tmp_path / "co"
    real_write, failed = os.write, []

    def short_then_full(fd: int, data) -> int:  # the checkout's first real write comes back after one byte, then ENOSPC
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            target = ""
        if target.startswith(str(co.resolve())) and len(data) > 1 and not failed:
            failed.append(target)
            real_write(fd, bytes(data[:1]))
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", short_then_full)
    with pytest.raises(OSError, match="No space"):
        pub.publish(wiki / "wiki_public", repo=_bare(tmp_path), checkout=co, denylist_path=deny, visibility=VIS.get)
    assert failed and not Path(failed[0]).exists()  # the part-written file is gone, not left at its path


def test_publish_refuses_a_symlink_before_touching_the_checkout(wiki: Path, tmp_path: Path) -> None:
    from wiki import publish as pub

    deny = wiki.parent / "deny.txt"
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    secret = tmp_path / "secret.txt"
    secret.write_text("super-secret-key-material\n")
    (wiki / "wiki_public" / "stolen.txt").symlink_to(secret)
    co = tmp_path / "co"
    with pytest.raises(RuntimeError, match="symlink"):
        pub.publish(wiki / "wiki_public", repo=_bare(tmp_path), checkout=co, denylist_path=deny, visibility=VIS.get)
    assert not co.exists()
    assert not (tmp_path / "co").joinpath("stolen.txt").exists()


@pytest.mark.parametrize("entry", [".git/info/planted", ".git/hooks/pre-commit", "argus-good/.git/config",
                                   "argus-good/.GIT/planted"])
def test_publish_refuses_git_metadata_in_a_bundle_before_touching_the_checkout(
        wiki: Path, tmp_path: Path, entry: str) -> None:
    from wiki import publish as pub

    deny = wiki.parent / "deny.txt"
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    planted = wiki / "wiki_public" / entry
    planted.parent.mkdir(parents=True)
    planted.write_text("planted\n")
    co = tmp_path / "co"
    with pytest.raises(RuntimeError, match="git metadata"):
        pub.publish(wiki / "wiki_public", repo=_bare(tmp_path), checkout=co, denylist_path=deny, visibility=VIS.get)
    assert not co.exists()


def test_publish_stops_when_the_remote_branch_cannot_be_read(wiki: Path, tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-9e35ff6791: a failed ls-remote read as "no such branch", so publish went on from the
    local HEAD and answered with a pin the remote may not have."""
    import subprocess

    from wiki import publish as pub

    deny, remote, co = wiki.parent / "deny.txt", _bare(tmp_path), tmp_path / "co"
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    pub.publish(wiki / "wiki_public", repo=remote, checkout=co, push=True, denylist_path=deny, visibility=VIS.get)
    real = subprocess.run

    def run(cmd, *a, **k):
        if "ls-remote" in cmd:
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: unable to access")
        return real(cmd, *a, **k)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError, match="ls-remote.*unable to access"):
        pub.publish(wiki / "wiki_public", repo=remote, checkout=co, push=True, denylist_path=deny, visibility=VIS.get)


def test_publish_publishes_validated_bytes_when_a_file_is_swapped_for_a_symlink(
        wiki: Path, tmp_path: Path, monkeypatch) -> None:
    """Replacing a checked file with a symlink before the copy must not publish the link target.

    publish() verifies a private snapshot of the bundle and copies from that same snapshot. The swap is made in that
    snapshot after verification, so the checks that run before the copy must refuse it. (A swap in the caller's tree
    never reaches the copy, so it proved nothing.) The copy's own O_NOFOLLOW open is not reached from here.
    """
    from wiki import publish as pub

    deny = wiki.parent / "deny.txt"
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    bundle = wiki / "wiki_public"
    secret = tmp_path / "host-secret.txt"
    secret.write_bytes(b"super-secret-key-material\n")

    swapped = False
    real_verify = pub.verify_bundle

    def swap_after_validation(staged, **kwargs):
        nonlocal swapped
        manifest = real_verify(staged, **kwargs)
        staged_file = Path(staged) / "argus-good" / "overview.html"
        if staged_file.exists() and not staged_file.is_symlink():
            staged_file.unlink()
            staged_file.symlink_to(secret)
            swapped = True
        return manifest

    monkeypatch.setattr(pub, "verify_bundle", swap_after_validation)

    co = tmp_path / "co"
    with pytest.raises(RuntimeError, match="symlink"):  # the pre-copy symlink refusal raises; the copy's O_NOFOLLOW open is not reached
        pub.publish(bundle, repo=_bare(tmp_path), checkout=co, push=False, denylist_path=deny, visibility=VIS.get)
    assert swapped
    assert not any(b"super-secret-key-material" in p.read_bytes() for p in co.rglob("*") if p.is_file())


def test_publish_refuses_tampered_or_leaky_bundles(wiki: Path, tmp_path: Path) -> None:
    from wiki import publish as pub

    deny = wiki.parent / "deny.txt"
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    b = wiki / "wiki_public"
    (b / "argus-good" / "overview.html").write_text("<p>edited after export</p>")
    with pytest.raises(RuntimeError, match="bundle hash mismatch"):
        pub.publish(b, repo=_bare(tmp_path), checkout=tmp_path / "co", denylist_path=deny, visibility=VIS.get)
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    (deny).write_text("Jarrah\nCLI\n")  # a term that now appears in the bundle
    with pytest.raises(RuntimeError, match="opsec gate failed"):
        pub.publish(b, repo=_bare(tmp_path), checkout=tmp_path / "co2", denylist_path=deny, visibility=VIS.get)


# ── pack regressions ─────────────────────────────────────────────────────────

def test_scrubber_replaces_longest_names_first() -> None:
    # "foo" listed before "foo-bar": replacing it first left "<desc>-bar", leaking the longer name's tail
    scrub = public.Scrubber(["nas", "nas-box"], {"foo": "an external service", "foo-bar": "an external Bar service"})
    out = scrub("calls foo-bar and foo, stored on nas-box and nas")
    assert out == "calls an external Bar service and an external service, stored on an internal host and an internal host"


def test_scrubber_replaces_only_the_matched_ip_spans() -> None:
    # str.replace("10.0.0.1") also rewrote "110.0.0.1" and "10.0.0.12" into "1<host>" / "<host>2"
    out = public.Scrubber([], {})("a 10.0.0.1 b 110.0.0.1 c 10.0.0.12 d 8.8.8.8")
    assert out == "a <host> b 110.0.0.1 c <host> d 8.8.8.8"


def test_scrubber_keeps_backslashes_in_neutral_descriptions() -> None:
    scrub = public.Scrubber([], {"secretsvc": r"an external C:\\svc \\d service"})
    assert scrub("calls secretsvc") == r"calls an external C:\\svc \\d service"


def test_scrubber_unicode_casefold_does_not_raise() -> None:
    # (?i) folds U+017F (ſ) onto "s" and U+0130 (İ) onto "i", but the span's .lower()
    # is not the ASCII lookup key, so indexing it raised KeyError and aborted a scrub.
    scrub = public.Scrubber(["argus-quarry"], {"filehost": "an external service"})
    out = scrub("see argu\u017f-quarry, f\u0130lehost, Argus-Quarry and FILEHOST")
    assert out == "see argu\u017f-quarry, f\u0130lehost, an internal host and an external service"


def test_pypi_name_without_repo_path_is_none(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "cwd-project"\n')
    monkeypatch.chdir(tmp_path)
    assert public._pypi_name(None) is None and public._pypi_name("") is None
    assert public._pypi_name(str(tmp_path)) == "cwd-project"


def test_gate_refuses_a_private_argus_repo_named_on_a_public_page(wiki: Path) -> None:
    (wiki / "wiki" / "argus-good" / "interfaces.md").write_text("# Interfaces\n\nTalks to argus-private.\n")
    rep = public.export(wiki, denylist_path=wiki.parent / "deny.txt", visibility=VIS.get)
    assert "argus-good" not in rep.exported
    assert [(r.repo, r.reason, r.match) for r in rep.refused if r.repo == "argus-good"] == \
        [("argus-good", "private repo named", "argus-private")]


def test_export_refuses_to_replace_a_dir_that_is_not_a_bundle(wiki: Path) -> None:
    precious = wiki / "precious"
    precious.mkdir()
    (precious / "keep.txt").write_text("not a bundle")
    with pytest.raises(RuntimeError, match="not a previous wiki export bundle"):
        public.export(wiki, precious, denylist_path=wiki.parent / "deny.txt", visibility=VIS.get)
    assert (precious / "keep.txt").read_text() == "not a bundle"
    public.export(wiki, denylist_path=wiki.parent / "deny.txt", visibility=VIS.get)
    rep = public.export(wiki, denylist_path=wiki.parent / "deny.txt", visibility=VIS.get)  # a previous bundle is replaced
    assert rep.exported == {"argus-good": ["overview", "interfaces"]}
    assert [p.name for p in wiki.iterdir() if p.name.startswith(".wiki_public")] == []  # no staging left behind


def test_publish_pushes_a_bundle_committed_locally_before_the_remote_branch_existed(wiki: Path, tmp_path: Path) -> None:
    import subprocess

    from wiki import publish as pub

    deny = wiki.parent / "deny.txt"
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    remote, co = _bare(tmp_path), tmp_path / "co"
    first = pub.publish(wiki / "wiki_public", repo=remote, checkout=co, push=False, denylist_path=deny, visibility=VIS.get)
    assert first["changed"] and not first["pushed"]
    again = pub.publish(wiki / "wiki_public", repo=remote, checkout=co, push=True, denylist_path=deny, visibility=VIS.get)
    assert again["pushed"]
    remote_head = subprocess.run(["git", "-C", remote, "rev-parse", "main"], capture_output=True, text=True).stdout.strip()
    assert remote_head == first["commit"]


def test_publish_ignores_a_branch_that_only_ends_in_the_branch_name(wiki: Path, tmp_path: Path) -> None:
    # pack-ai-code-auditor-c266015110: `ls-remote --heads origin main` also matched refs/heads/docs/main, so
    # publish took origin/main to exist and its checkout failed
    import subprocess

    from wiki import publish as pub

    remote = _bare(tmp_path)
    seed = tmp_path / "seed"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(seed)]
    subprocess.run(["git", "init", "-q", "-b", "docs/main", str(seed)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "lookalike"], check=True)
    subprocess.run([*git, "push", "-q", remote, "docs/main"], check=True)

    deny = wiki.parent / "deny.txt"
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    res = pub.publish(wiki / "wiki_public", repo=remote, checkout=tmp_path / "co", push=False, denylist_path=deny,
                      visibility=VIS.get)
    assert res["changed"] and not res["pushed"]


def _rehash(b: Path) -> None:
    m = json.loads((b / "manifest.json").read_text())
    m["bundle_sha256"] = public.bundle_hash_of(b)
    (b / "manifest.json").write_text(json.dumps(m))


def test_publish_gate_refuses_a_binary_file_with_a_runtime_error(wiki: Path, tmp_path: Path) -> None:
    from wiki import publish as pub

    deny = wiki.parent / "deny.txt"
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    b = wiki / "wiki_public"
    (b / "argus-good" / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\x00Jarrah")
    _rehash(b)  # hash matches, so only the gate stands between it and the docs repo
    with pytest.raises(RuntimeError, match="opsec gate failed on argus-good/logo.png: not UTF-8"):
        pub.publish(b, repo=_bare(tmp_path), checkout=tmp_path / "co", denylist_path=deny, visibility=VIS.get)
    assert not (tmp_path / "co").exists()


@pytest.mark.parametrize("repos", ["missing", None, ["argus-good"]])
def test_publish_refuses_a_manifest_without_repos_before_touching_the_checkout(
        wiki: Path, tmp_path: Path, repos) -> None:
    from wiki import publish as pub

    deny = wiki.parent / "deny.txt"
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    b = wiki / "wiki_public"
    m = json.loads((b / "manifest.json").read_text())
    if repos == "missing":
        del m["repos"]
    else:
        m["repos"] = repos
    (b / "manifest.json").write_text(json.dumps(m))  # manifest.json is outside the bundle hash
    with pytest.raises(RuntimeError, match="no 'repos' mapping"):
        pub.publish(b, repo=_bare(tmp_path), checkout=tmp_path / "co", denylist_path=deny, visibility=VIS.get)
    assert not (tmp_path / "co").exists()


def test_publish_tolerates_a_null_generated_at(wiki: Path, tmp_path: Path) -> None:
    from wiki import publish as pub

    deny = wiki.parent / "deny.txt"
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    b = wiki / "wiki_public"
    m = json.loads((b / "manifest.json").read_text())
    m["generated_at"] = None
    (b / "manifest.json").write_text(json.dumps(m))
    res = pub.publish(b, repo=_bare(tmp_path), checkout=tmp_path / "co", denylist_path=deny, visibility=VIS.get)
    assert res["changed"] and res["commit"] and res["repos"] == ["argus-good"]


def test_a_denylist_saved_with_a_byte_order_mark_keeps_its_first_term(tmp_path: Path) -> None:
    path = tmp_path / "deny.txt"
    path.write_text("secretbox\nsecond\n", encoding="utf-8-sig")
    terms = public.load_denylist(path)
    assert terms == ["secretbox", "second"] and public.gate("runs on secretbox", terms, []) == ("deny-listed term", "secretbox")


@pytest.mark.parametrize("content", ["", "\n\n", "# only comments\n   # and blanks\n"])
def test_an_empty_denylist_fails_closed(wiki: Path, content: str) -> None:
    # an empty or comment-only deny-list filters nothing, so it must stop the export like a missing one
    deny = wiki.parent / "deny.txt"
    deny.write_text(content)
    with pytest.raises(ValueError, match="contains no terms"):
        public.load_denylist(deny)
    with pytest.raises(ValueError, match="contains no terms"):
        public.export(wiki, denylist_path=deny, visibility=VIS.get)
    assert not (wiki / "wiki_public").exists()


def test_a_nested_manifest_json_is_covered_by_the_bundle_hash(wiki: Path, tmp_path: Path) -> None:
    from wiki import publish as pub

    deny = wiki.parent / "deny.txt"
    rep = public.export(wiki, denylist_path=deny, visibility=VIS.get)
    b = wiki / "wiki_public"
    assert public.bundle_hash_of(b) == rep.bundle_sha256  # what the export produces hashes as before
    (b / "argus-good" / "manifest.json").write_text('{"planted": true}\n')  # only the root manifest is exempt
    assert public.bundle_hash_of(b) != rep.bundle_sha256
    with pytest.raises(RuntimeError, match="bundle hash mismatch"):
        pub.publish(b, repo=_bare(tmp_path), checkout=tmp_path / "co", denylist_path=deny, visibility=VIS.get)


def test_github_visibility_opens_through_the_http_only_helper(monkeypatch):
    """The lookup goes through auditor.http_open (http(s) only), never urllib's bare urlopen."""
    import io
    import urllib.request

    from auditor import http_open

    def bare_urlopen(*_a, **_k):
        raise AssertionError("github_visibility called urllib.request.urlopen directly")

    seen = []

    def checked_urlopen(req, *, timeout):
        seen.append(req.full_url)
        return io.BytesIO(b'{"visibility": "public"}')

    monkeypatch.setattr(urllib.request, "urlopen", bare_urlopen)
    monkeypatch.setattr(http_open, "urlopen", checked_urlopen)
    assert public.github_visibility("some-repo") == "public"
    assert seen == [f"https://api.github.com/repos/{public.OWNER}/some-repo"]


def test_both_variants_share_the_cached_repo_context(tmp_path: Path, monkeypatch, memdb) -> None:
    """The public variant's prefix, up to the last block scrubbing leaves alone, is byte-identical to the internal
    variant's, cache breakpoints included, so a public page reads the internal build's cached repo context; the
    publication rules come after it (and the cut-down ecosystem doc, which always differs, after that)."""
    from tests.test_wiki import APP, FakeClient
    from wiki import pages as pages_mod
    from wiki.batch import Runner
    from wiki.build import build

    good = tmp_path / "m" / "argus-good"
    good.mkdir(parents=True)
    (good / "app.py").write_text(APP)
    (good / "README.md").write_text("# good\nA public package.\n")

    class _Cfg:
        repos = [RepoConfig("argus-good", str(good)), RepoConfig("voluptas", str(good))]
        output_dir = str(tmp_path / "reports")

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    eco = tmp_path / "ecosystem.md"
    eco.write_text(ECO)
    monkeypatch.setattr(pages_mod, "ECOSYSTEM_DOC", eco)
    (tmp_path / "deny.txt").write_text("Jarrah\n")
    out, fake = tmp_path / "reports", FakeClient()
    runner = Runner(out, client=fake, poll_s=0)
    build(["argus-good"], out, runner=runner)
    build(["argus-good"], out, runner=runner, public=True, denylist_path=tmp_path / "deny.txt",
          visibility={"argus-good": "public", "voluptas": "private"}.get)
    sent = {r["custom_id"].split("-", 1)[0] + "/" + r["custom_id"].rsplit("-", 2)[-2]: r["params"]
            for batch in fake.batches_created for r in batch}

    def cached_prefix(system: list[dict]) -> list[dict]:
        last = max(i for i, b in enumerate(system) if "cache_control" in b)
        return system[:last + 1]

    for page in pages_mod.PAGES:
        internal, public_ = sent[f"d/{page}"]["system"], sent[f"pd/{page}"]["system"]
        # PAGE_SYSTEM, the structure facts and the README + notes: the same bytes, the same breakpoints
        assert json.dumps(public_[:3], sort_keys=True) == json.dumps(internal[:3], sort_keys=True)
        assert all(b.get("cache_control") == pages_mod.CACHE_1H for b in internal[1:3])
        assert internal[3] != public_[3]  # the ecosystem doc: cut down for the public pages
        assert public_[-1]["text"] == pages_mod.PUBLIC_RULES and "cache_control" not in public_[-1]
        assert not any(pages_mod.PUBLIC_RULES in b["text"] for b in cached_prefix(public_))
        assert len(json.dumps(public_[:3])) > 0.8 * len(json.dumps(cached_prefix(public_)))  # most of what is cached
        # check-and-fix: the instructions and the structure facts, shared; the publication rules after them
        v_int, v_pub = sent[f"v/{page}"]["system"], sent[f"pv/{page}"]["system"]
        assert json.dumps(v_pub[:2], sort_keys=True) == json.dumps(v_int[:2], sort_keys=True)
        assert pages_mod.PUBLIC_RULES in v_pub[-1]["text"] and "cache_control" not in v_pub[-1]


@pytest.mark.parametrize("planted", ["../../../outside.md", "ABS", "link.md"])
def test_export_leaves_out_a_repo_whose_index_names_a_page_outside_its_wiki(wiki: Path, planted: str) -> None:
    # #771 (data-path-join): INDEX.json's "file" is joined under the repo's wiki dir before it is read
    secret = wiki.parent / "outside.md"
    secret.write_text("# Outside the wiki\n")
    d = wiki / "wiki" / "argus-good"
    if planted == "link.md":
        (d / "link.md").symlink_to(secret)
    idx = json.loads((d / "INDEX.json").read_text())
    idx["pages"][0]["file"] = str(secret) if planted == "ABS" else planted
    (d / "INDEX.json").write_text(json.dumps(idx))
    rep = public.export(wiki, denylist_path=wiki.parent / "deny.txt", visibility=VIS.get)
    assert "argus-good" not in rep.exported
    # its own reason: names the INDEX entry and what to do, and echoes no host path into the report
    why = rep.skipped["argus-good"]
    assert why.startswith("the INDEX entry for page 'overview' points outside the repo's wiki folder"), why
    assert "rebuild the wiki index for this repo with `ai-audit wiki build --public --repos argus-good`" in why
    assert str(wiki) not in why and str(secret) not in why and "outside.md" not in why
    assert not any("Outside the wiki" in f.read_text() for f in (wiki / "wiki_public").rglob("*") if f.is_file())


def test_export_never_reads_a_wiki_outside_the_wiki_dir(wiki: Path, monkeypatch) -> None:
    # pack-ai-code-auditor-7d4bbcc52f
    (wiki / "wiki" / "argus-").mkdir(parents=True, exist_ok=True)
    outside = wiki / "outside"
    outside.mkdir()
    (outside / "overview.md").write_text("# Outside\n\nBuilt by `make`.\n")
    (outside / "INDEX.json").write_text(json.dumps({
        "repo": "argus-/../../outside", "pages": [
            {"slug": "overview", "title": "Overview", "file": "overview.md", "source_sha": "abc123"}]}))

    class _Cfg:
        repos = [RepoConfig("argus-/../../outside", "/x")]

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    vis = {"argus-/../../outside": "public"}
    before = {p: p.read_bytes() for p in outside.rglob("*") if p.is_file()}
    rep = public.export(wiki, denylist_path=wiki.parent / "deny.txt", visibility=vis.get)
    assert "argus-/../../outside" not in rep.exported
    # where the name leads from either folder: wiki/<name> and wiki_public/<name> are both wiki/outside
    assert {p: p.read_bytes() for p in outside.rglob("*") if p.is_file()} == before
    assert not any("Built by `make`" in f.read_text() for f in (wiki / "wiki_public").rglob("*") if f.is_file())


@pytest.mark.parametrize("reply", [http.client.IncompleteRead(b'{"vis'), http.client.BadStatusLine("garbage"), b"[]"])
def test_a_github_reply_cut_short_or_misshapen_is_a_failed_lookup(monkeypatch, reply) -> None:
    """The pack loop asks this while it routes a pack (model_scope.public): a raise there would end the night."""
    import io

    from auditor import http_open

    def answer(_req, *, timeout):
        if isinstance(reply, Exception):
            raise reply
        return io.BytesIO(reply)

    monkeypatch.setattr(http_open, "urlopen", answer)
    assert public.github_visibility("some-repo") is None


def test_github_visibility_caps_the_response(monkeypatch) -> None:
    # pack-ai-code-auditor-39937e082b
    from auditor import http_open

    huge = b'{"visibility": "public", "pad": "' + b"a" * (1024 * 1024 + 64) + b'"}'
    seen: list[int | None] = []

    class _Huge:
        def read(self, n: int | None = None) -> bytes:
            seen.append(n)
            return huge if n is None or n < 0 else huge[:n]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(http_open, "urlopen", lambda req, timeout=15: _Huge())
    assert public.github_visibility("some-repo") is None
    assert seen and seen[0] is not None and seen[0] > 0


def test_write_bundle_refuses_repo_or_slug_outside_staging(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-8b000f7180: export/_write_bundle must validate repo names with safe_name/safe_join."""
    for repo in ("argus-a", "argus-b"):
        d = tmp_path / "wiki" / repo
        d.mkdir(parents=True)
        (d / "overview.md").write_text("# Overview\n\nClean text.\n")
        (d / "INDEX.json").write_text(json.dumps({
            "repo": repo, "source_sha": "abc123", "branch": "dev", "built_at": "2026-12-01T00:00:00Z",
            "pages": [{"slug": "overview", "title": "Overview", "file": "overview.md", "source_sha": "abc123"}],
        }))

    class _Cfg:
        repos = [RepoConfig("argus-a", "/x"), RepoConfig("argus-a/../argus-b", "/x")]

    from argus_cortex.fs import PathRefused

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    (tmp_path / "deny.txt").write_text("forbidden-host\n", encoding="utf-8")
    vis = {"argus-a": "public", "argus-a/../argus-b": "public"}
    with pytest.raises(PathRefused):
        public.export(tmp_path, denylist_path=tmp_path / "deny.txt", visibility=vis.get)


def test_publish_discards_dirty_checkout_when_remote_branch_does_not_exist(wiki: Path, tmp_path: Path) -> None:
    """pack-ai-code-auditor-08ce9a9a99: uncommitted manifest.json on a no-remote-branch checkout must not
    make publish skip the commit and push an older HEAD lacking the bundle."""
    import subprocess

    from wiki import publish as pub

    deny = wiki.parent / "deny.txt"
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    remote, co = _bare(tmp_path), tmp_path / "co"
    first = pub.publish(wiki / "wiki_public", repo=remote, checkout=co, push=False, denylist_path=deny,
                        visibility=VIS.get)
    assert first["changed"] and not first["pushed"]

    # Export a second distinct bundle and simulate an interrupted run that left only its manifest uncommitted.
    (wiki / "wiki" / "argus-good" / "overview.md").write_text("# Updated good\n\nNew content.\n")
    public.export(wiki, denylist_path=deny, visibility=VIS.get)
    new_manifest = (wiki / "wiki_public" / "manifest.json").read_text(encoding="utf-8")
    assert json.loads(new_manifest)["bundle_sha256"] != first["bundle_sha256"]
    (co / "manifest.json").write_text(new_manifest, encoding="utf-8")

    res = pub.publish(wiki / "wiki_public", repo=remote, checkout=co, push=True, denylist_path=deny,
                      visibility=VIS.get)
    assert res["changed"] and res["pushed"]
    pushed_manifest = json.loads(subprocess.run(
        ["git", "-C", remote, "show", "main:manifest.json"], check=True, capture_output=True, text=True
    ).stdout)
    assert pushed_manifest["bundle_sha256"] == res["bundle_sha256"]


def test_export_refuses_nested_repo_name_with_slash(wiki: Path, monkeypatch) -> None:
    from argus_cortex.fs import PathRefused

    nested_dir = wiki / "wiki" / "argus-good" / "nested"
    nested_dir.mkdir(parents=True)
    (nested_dir / "overview.md").write_text("# Nested\n\nFine.\n", encoding="utf-8")
    (nested_dir / "INDEX.json").write_text(json.dumps({
        "repo": "argus-good/nested", "source_sha": "abc123", "branch": "dev", "built_at": "t",
        "pages": [{"slug": "overview", "title": "Overview", "file": "overview.md", "source_sha": "abc123"}],
    }), encoding="utf-8")

    class _Cfg:
        repos = [RepoConfig("argus-good", "/x"), RepoConfig("argus-good/nested", "/x")]

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    vis = {"argus-good": "public", "argus-good/nested": "public"}
    with pytest.raises(PathRefused):
        public.export(wiki, denylist_path=wiki.parent / "deny.txt", visibility=vis.get)
