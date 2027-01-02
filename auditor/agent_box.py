"""The agent box: a pack-loop session on a Claude model in a throwaway container instead of on the host.

On the host a session runs as the owner: it has the owner's HOME, git and ``gh`` login (which can merge through the
admin bypass, a CLAUDE.md known gap), the LAN and whatever MCP header ``~/.claude.json`` holds. In the box it has:

- **Its own clone**, not a worktree. A worktree shares the checkout's ``.git`` (its ``config`` and ``hooks``), so a
  session could plant ``core.fsmonitor`` or a hook there that the host runs at its next ``git`` call. The host makes
  the clone (:func:`prepare`) and never runs git in it again: the PR is looked up on GitHub (:func:`pr_for`) and the
  clone is deleted (:func:`discard`).
- **Its own credentials only**: the agent's work token (``AI_AUDIT_AGENT_TOKEN``, also the MCP header, through a
  ``--strict-mcp-config`` this module writes), the API key on API billing, and an installation token of the *agent*
  GitHub App for the one repository (:func:`push_token`, :data:`PERMISSIONS`: push and PRs, no workflows, no
  administration, so no bypass). Values reach ``docker run`` through its environment (``-e NAME``), never its argv.
  Plan billing would need the owner's login in the box, so a plan session is refused (:class:`BoxRefused`).
- **No way out but the proxy**: the box network is ``--internal`` and the host has no address on it
  (:data:`ISOLATED`); its one other member, the proxy container
  (``docker/agent-box/proxy.Dockerfile``), lets through HTTPS to the hosts in ``config/agent_box.yaml`` and the
  audit API's host, nothing else (no LAN address, no other site).
- **Nothing else of the host**: read-only root, tmpfs HOME and scratch (``TMPDIR``), ``--cap-drop ALL``,
  ``no-new-privileges``, memory, CPU and pid limits. The host's ``claude`` binary is mounted read-only, so the box runs the host's version.

The agent App's settings: ``AI_AUDIT_AGENT_APP_ID``, ``AI_AUDIT_AGENT_APP_KEY_FILE`` and optionally
``AI_AUDIT_AGENT_APP_INSTALLATION_ID``, minted by ``merge_app.AppTokens`` (same rules: the key is a file outside
what a validate_patch run can read). Each session gets a freshly minted installation token, never a cached one,
so it has the whole hour: a session that pushes after that fails its push (a spike limit; a host-side credential
broker would lift it). The agent App is compared with the merge route's App (``AI_AUDIT_MERGE_APP_ID``, which must be
set on the pack-loop host too) by every ID GitHub knows the agent App by, numeric and client ID.

What the box doesn't change: the session's JSON result and transcript are read back from what the box wrote, as
from a host session today. The CI pass's fix and review sessions on a PR run in a box too, cloned from the PR's
branch (``prepare(start=...)``, #954); a PR a box opened never gets a host session: the fix loop (Grok, Gemini) and
plan billing can't run boxed, so such a PR goes to a person. With the box on, a plan-billed session doesn't run at all:
not on a pack, nor on a PR a host session opened (:data:`pack_loop.PLAN_NEEDS_HOST`, #1143). Turn it on with
``enabled: true`` in ``config/agent_box.yaml`` or ``AI_AUDIT_AGENT_BOX=1`` (``ai-audit pack-loop --box``).

This module, which waits for a person's merge, decides box or host (:func:`session_command`) and what a box reaches
(:func:`open_box`); ``pack_loop`` starts what it is given. ``tests/test_agent_box_boundary.py`` holds that line.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import urllib.parse
import uuid
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml

from auditor import agent_tokens, http_credential, merge_app

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "agent_box.yaml"
DOCKER_DIR = ROOT / "docker" / "agent-box"
ENV_VAR = "AI_AUDIT_AGENT_BOX"
BASE_URL_VAR = "AI_AUDIT_PUBLIC_BASE_URL"
CACHE_TTL_VAR, CACHE_TTLS = "CLAUDE_CODE_PROMPT_CACHE_TTL", ("5m", "1h")  # the values Claude Code takes

APP_ID_ENV = "AI_AUDIT_AGENT_APP_ID"
APP_KEY_FILE_ENV = "AI_AUDIT_AGENT_APP_KEY_FILE"
APP_INSTALLATION_ENV = "AI_AUDIT_AGENT_APP_INSTALLATION_ID"

# What a session does on GitHub: push its branch (contents), open the PR (pull requests), label it needs-human
# (issues), read its checks. Never "workflows" (a push touching .github/workflows is refused), "administration" or
# anything that can merge past the dev ruleset, which lets only the merge route's App and the admin role merge.
PERMISSIONS: dict[str, str] = {"contents": "write", "pull_requests": "write", "issues": "write", "checks": "read",
                               "statuses": "read", "actions": "read", "metadata": "read"}
FORBIDDEN_PERMISSIONS = ("administration", "workflows", "secrets", "environments", "organization_administration")

PROXY_PORT = 8888
LABEL = "argus.agent-box"
BOX_HOME = "/home/agent"
# The box's and the proxy's writable tmpfs, which TMPDIR names. Not /tmp: that stays on the read-only root, so a
# tool that ignores TMPDIR fails loudly instead of writing somewhere unexpected.
BOX_TMP = "/scratch"
# Docker's gateway mode "isolated": the bridge of an --internal network gets no host address. Each IP version has its
# own option, and both are always set: a daemon's default-network-opts can turn IPv6 on for a new network.
ISOLATED = {f"com.docker.network.bridge.gateway_mode_{v}": "isolated" for v in ("ipv4", "ipv6")}
_ISOLATED_ARGS = [a for k, v in ISOLATED.items() for a in ("-o", f"{k}={v}")]
# The API version of Docker Engine 28.0, the first with that mode. Engine 27 refuses the value, but an older one
# ignores an option it doesn't know and still shows it in ``network inspect``, so the engine is asked, not the network.
ISOLATED_API = (1, 48)
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{8,80}")
_HOST = re.compile(r"[A-Za-z0-9.-]{1,253}")

# Claude Code inside the box: no auto-update (the binary is the host's, read-only), no telemetry or error reports
# (their hosts aren't on the allowlist), git never prompts.
FIXED_ENV = {"HOME": BOX_HOME, "TMPDIR": BOX_TMP, "CLAUDE_CONFIG_DIR": "/state", "DISABLE_AUTOUPDATER": "1",
             "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "TZ": "UTC", "GIT_TERMINAL_PROMPT": "0"}


class BoxRefused(Exception):
    """The box can't run this session: the message says why and what to do. The session doesn't start."""


@dataclass(frozen=True)
class BoxConfig:
    enabled: bool = False
    image: str = "argus-agent-box:latest"
    proxy_image: str = "argus-agent-box-proxy:latest"
    network: str = "argus-agent-box"
    proxy: str = "argus-agent-box-proxy"
    root: str = "~/agent-boxes"
    limits: Mapping[str, str] = field(default_factory=lambda: {"memory": "8g", "cpus": "4", "pids": "2048"})
    egress: tuple[str, ...] = ()

    @property
    def root_path(self) -> Path:
        return Path(self.root).expanduser()


def load_config(path: Path | None = None) -> BoxConfig:
    raw = yaml.safe_load((path or CONFIG_PATH).read_text(encoding="utf-8")) or {}
    # YAML leaves a quoted "false"/"no" as a string, and bool("false") is True — that would turn the box on.
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError(f"agent box config: enabled must be a boolean, got {enabled!r}")
    limits = {k: str(v) for k, v in (raw.get("limits") or {}).items()}
    raw_egress = raw.get("egress")
    if raw_egress is not None and not isinstance(raw_egress, (list, tuple)):
        raise ValueError(f"agent box config: egress must be a list or tuple, got {raw_egress!r}")
    egress = tuple(str(h).strip().lower() for h in (raw_egress or ()))
    if any(not host for host in egress):
        raise ValueError("agent box config: egress must not contain empty or blank hosts")
    return BoxConfig(enabled=enabled, image=str(raw.get("image") or BoxConfig.image),
                     proxy_image=str(raw.get("proxy_image") or BoxConfig.proxy_image),
                     network=str(raw.get("network") or BoxConfig.network),
                     proxy=str(raw.get("proxy") or BoxConfig.proxy), root=str(raw.get("root") or BoxConfig.root),
                     limits={**BoxConfig().limits, **limits}, egress=egress)


def wanted(cfg: BoxConfig | None = None, environ: Mapping[str, str] | None = None) -> bool:
    """Whether Claude sessions run in the box: ``AI_AUDIT_AGENT_BOX`` (1/0) when set, else the config. A value that is
    neither means on: a typo must not run sessions as the owner."""
    env = os.environ if environ is None else environ
    flag = (env.get(ENV_VAR) or "").strip().lower()
    if flag:
        if flag not in ("1", "true", "yes", "on", "0", "false", "no", "off"):
            logger.warning("agent-box: %s is neither 1 nor 0, so the box stays on", ENV_VAR)
        return flag not in ("0", "false", "no", "off")
    return (cfg or load_config()).enabled


def egress_hosts(cfg: BoxConfig, environ: Mapping[str, str] | None = None) -> list[str]:
    """The hosts the proxy lets through: the config's and the audit API's (``AI_AUDIT_PUBLIC_BASE_URL``, https)."""
    env = os.environ if environ is None else environ
    hosts = list(cfg.egress)
    base = (env.get(BASE_URL_VAR) or "").strip()
    if not base:
        raise BoxRefused(f"{BASE_URL_VAR} is unset: the box reaches the audit API only by its public https URL")
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme != "https" or not parsed.hostname:
        raise BoxRefused(f"{BASE_URL_VAR} must be an https URL for the box")
    hosts.append(parsed.hostname.lower())
    bad = [h for h in hosts if not _HOST.fullmatch(h) or h.startswith(("-", ".")) or ".." in h]
    if bad:
        raise BoxRefused(f"config/agent_box.yaml egress holds a host name that isn't one: {bad[0]!r}")
    return sorted(set(hosts))


# ── the agent App ────────────────────────────────────────────────────────────

def _app_ids(settings: merge_app.AppSettings) -> set[str]:
    try:
        return merge_app.tokens_for(settings).ids()
    except merge_app.MintError as exc:
        raise BoxRefused(f"couldn't read the agent App's IDs to compare with the merge route's App: {exc}") from None


def app_settings(environ: Mapping[str, str] | None = None, *,
                 resolve: Callable[[merge_app.AppSettings], set[str]] = _app_ids) -> merge_app.AppSettings:
    """The agent App's settings, refused unless it is provably not the merge route's App: the merge App's ID
    (numeric or client ID) must be set, and must be none of the IDs GitHub gives the agent App (*resolve*)."""
    env = os.environ if environ is None else environ
    app_id, key = (env.get(APP_ID_ENV) or "").strip(), (env.get(APP_KEY_FILE_ENV) or "").strip()
    if not (app_id and key):
        raise BoxRefused(f"the agent GitHub App isn't set up: set {APP_ID_ENV} and {APP_KEY_FILE_ENV} "
                         "(docs: auditor/agent_box.py)")
    merge_id = (env.get(merge_app.APP_ID_ENV) or "").strip()
    if not merge_id:
        raise BoxRefused(f"{merge_app.APP_ID_ENV} is unset here: the box refuses an agent App it can't tell apart "
                         "from the merge route's App, so set the merge App's ID on this host too")
    settings = merge_app.AppSettings(app_id, key, (env.get(APP_INSTALLATION_ENV) or "").strip())
    if merge_id == app_id or merge_id in resolve(settings):
        raise BoxRefused("the agent App must not be the merge route's App: a session could then merge")
    return settings


def push_token(slug: str, settings: merge_app.AppSettings | None = None) -> str:
    """A newly minted agent-App installation token for the one repository *slug*, with :data:`PERMISSIONS`.
    It is dropped from the cache at once, so the next session on *slug* gets its own full hour, not this one's rest."""
    assert not set(FORBIDDEN_PERMISSIONS) & set(PERMISSIONS)
    tokens = merge_app.tokens_for(settings or app_settings())
    try:
        tok = tokens.token(slug, PERMISSIONS)
    except merge_app.MintError as exc:
        raise BoxRefused(f"couldn't mint the agent App's token for {slug}: {exc}") from None
    tokens.invalidate(slug, tok)
    return tok


def bot_identity(slug: str, settings: merge_app.AppSettings | None = None) -> tuple[str, str]:
    """``(name, email)`` for the box's commits: the App's bot login and the noreply address GitHub links to it,
    ``<user id>+<login>@users.noreply.github.com`` (the bot user's id, read with a read-only token for *slug*)."""
    tokens = merge_app.tokens_for(settings or app_settings())
    try:
        login, uid = tokens.identity(), tokens.bot_user_id(slug)
    except merge_app.MintError as exc:
        raise BoxRefused(f"couldn't read the agent App's identity: {exc}") from None
    return login, f"{uid}+{login}@users.noreply.github.com"


# ── the network and the proxy ────────────────────────────────────────────────

Runner = Callable[..., subprocess.CompletedProcess]


def _docker(args: list[str], *, run: Runner = subprocess.run, check: bool = True,
            timeout: int = 120) -> subprocess.CompletedProcess:
    return run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=check)


def egress_digest(hosts: list[str], subnet: str, src: str = "") -> str:
    """What the running proxy must match: its allowlist, the box subnet and the image source it was built from."""
    return hashlib.sha256(json.dumps([hosts, subnet, src]).encode()).hexdigest()[:16]


def image_source() -> str:
    """A hash of ``docker/agent-box/``: an image labelled with another one was built from older files."""
    h = hashlib.sha256()
    for rel, f in sorted((p.relative_to(DOCKER_DIR).as_posix(), p) for p in DOCKER_DIR.rglob("*") if p.is_file()):
        rel_b, body = rel.encode(), f.read_bytes()
        # Fixed-width lengths, not NUL separators: a NUL inside a path or file must not splice another record.
        # ``a.txt`` holding ``hi\0b.txt\0zz`` is not the same tree as ``a.txt=hi`` and ``b.txt=zz``.
        h.update(len(rel_b).to_bytes(8, "big") + rel_b + len(body).to_bytes(8, "big") + body)
    return h.hexdigest()[:16]


def _sessions_running(run: Runner) -> bool:
    """Whether any session's container is up. Raises when docker can't say."""
    return bool(_docker(["ps", "-q", "--filter", f"label={LABEL}.session"], run=run).stdout.strip())


def isolated_network(name: str, *, recreate: str, labels: tuple[str, ...] = (),
                     run: Runner = subprocess.run) -> dict[str, Any]:
    """The docker network *name* as ``network inspect`` shows it, created when missing: no route out and no host
    address on it. :class:`BoxRefused` when the engine can't make one, or when *name* exists without either property.
    An existing network is never changed or removed here, since a session may be on it: *recreate* ends the refusal's
    message and says how a person replaces it."""
    api = _docker(["version", "-f", "{{.Server.APIVersion}}"], run=run).stdout.strip()
    if tuple(int(n) for n in api.split(".")) < ISOLATED_API:
        raise BoxRefused(f"this Docker engine (API {api}) can't keep the host off a network: Docker Engine 28.0 or "
                         f"newer (API {'.'.join(map(str, ISOLATED_API))}) is needed")
    if _docker(["network", "inspect", name], run=run, check=False).returncode != 0:
        _docker(["network", "create", "--internal", *_ISOLATED_ARGS,
                 *(a for label in labels for a in ("--label", label)), name], run=run)
    net = json.loads(_docker(["network", "inspect", name], run=run).stdout)[0]
    if not net.get("Internal"):
        raise BoxRefused(f"docker network {name} exists but isn't --internal: {recreate}")
    options = net.get("Options") or {}
    if any(options.get(k) != v for k, v in ISOLATED.items()):
        raise BoxRefused(f"docker network {name} exists but gives the host an address on it: {recreate}")
    return net


def ensure_infra(cfg: BoxConfig, hosts: list[str], *, run: Runner = subprocess.run, unattended: bool = False) -> None:
    """The box network (:func:`isolated_network`: no route out, no host address), both images, and the proxy on it
    with *hosts* allowed.
    An image that is missing or built from older ``docker/agent-box/`` files is built here. That replaces the proxy,
    which cuts off every session using it, so an *unattended* caller (a session about to start) is refused instead
    while another session runs; its pack stays open for a later run.
    A proxy whose allowlist or subnet differs from *hosts* is replaced, with the same refusal while a session runs.
    One that is down, restarting or not on the box network serves no session, so it is always replaced.
    Concurrent lanes take turns (a lock under the box root), so one lane never replaces the proxy another has just
    made current, nor races it for its name."""
    try:
        cfg.root_path.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(cfg.root_path / ".infra.lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _ensure_infra(cfg, hosts, run=run, unattended=unattended)
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, IndexError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise BoxRefused(f"the box network or proxy couldn't be set up: {type(exc).__name__}: {detail}"[:400]) from None


def _ensure_infra(cfg: BoxConfig, hosts: list[str], *, run: Runner, unattended: bool) -> None:
    # Before anything is built or replaced: a refusal here leaves a session already on the old network alone.
    # The command comes first: a notice of a new error is cut before the last step (error_signatures.MAX_TEXT).
    net = isolated_network(cfg.network, labels=(f"{LABEL}=1",), run=run, recreate=(
        "`ai-audit agent-box setup` prints these steps in full: once "
        f"`docker ps -q --filter label={LABEL}.session` prints nothing, run `docker rm -f {cfg.proxy}`, "
        f"`docker network rm {cfg.network}` and `ai-audit agent-box setup`"))
    # A network created without an explicit subnet, or whose IPAM was altered, can have an empty Config.
    # Indexing it would crash; an empty subnet would also be wrong in the proxy's BOX_ALLOW rule.
    configs = (net.get("IPAM") or {}).get("Config")
    first = configs[0] if isinstance(configs, list) and configs else None
    subnet = first.get("Subnet") if isinstance(first, dict) else None
    if not isinstance(subnet, str) or not subnet:
        raise BoxRefused(f"docker network {cfg.network} has no subnet: remove it and recreate it with an explicit subnet: "
                         f"`docker network create --internal {' '.join(_ISOLATED_ARGS)} --subnet <subnet> {cfg.network}`")
    src = image_source()
    for image, dockerfile in ((cfg.image, "Dockerfile"), (cfg.proxy_image, "proxy.Dockerfile")):
        got = _docker(["image", "inspect", "-f", "{{index .Config.Labels \"" + LABEL + ".src\"}}", image], run=run,
                      check=False)
        if got.returncode != 0 or got.stdout.strip() != src:
            state = "missing" if got.returncode != 0 else "built from older docker/agent-box files"
            if unattended and _sessions_running(run):
                raise BoxRefused(f"image {image} is {state}, and a rebuild would cut off the box session running now: "
                                 "the next session to start with none running rebuilds it")
            logger.info("agent-box: image %s is %s: building it", image, state)
            _docker(["build", "-q", "--label", f"{LABEL}.src={src}", "-t", image, "-f", str(DOCKER_DIR / dockerfile),
                     str(DOCKER_DIR)], run=run, timeout=1800)
    want = egress_digest(hosts, subnet, src)
    # A proxy in docker's restart loop reads Running true: only a running one that isn't restarting is kept.
    # And only one on the box network: a run whose `network connect` failed leaves it up on the bridge alone.
    # One field per line: a missing egress label is an empty line, not an empty field a whitespace split would
    # collapse, which would shift the network names up and hide the box network under them.
    got = _docker(["inspect", "-f", "{{.State.Running}}\n{{.State.Restarting}}\n{{index .Config.Labels \"" + LABEL
                   + ".egress\"}}\n{{range $name, $_ := .NetworkSettings.Networks}}{{$name}}\n{{end}}", cfg.proxy],
                  run=run, check=False)
    seen = got.stdout.splitlines()
    serving = got.returncode == 0 and seen[:2] == ["true", "false"] and len(seen) > 2 and cfg.network in seen[3:]
    if serving and seen[2] == want:
        return
    # A proxy that isn't serving is replaced even so: a session running now has no way out until it is.
    if serving and unattended and _sessions_running(run):
        raise BoxRefused(f"proxy {cfg.proxy} has an older allowlist, subnet or image, and replacing it would cut off "
                         "the box session running now: the next session to start with none running replaces it")
    _docker(["rm", "-f", cfg.proxy], run=run, check=False)
    _docker(["run", "-d", "--name", cfg.proxy, "--restart", "unless-stopped", "--network", "bridge",
             "--label", f"{LABEL}=1", "--label", f"{LABEL}.egress={want}", "--read-only",
             # the mode said outright: a tmpfs docker remounts on a restart (a reboot) otherwise comes back 755 root,
             # and the proxy, run as nobody, can't write its config
             "--tmpfs", f"{BOX_TMP}:mode=1777",
             "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "-e", f"TMPDIR={BOX_TMP}",
             "-e", f"BOX_EGRESS={','.join(hosts)}", "-e", f"BOX_ALLOW={subnet}", cfg.proxy_image], run=run)
    _docker(["network", "connect", cfg.network, cfg.proxy], run=run)


# ── one session's box ────────────────────────────────────────────────────────

@dataclass
class Box:
    name: str
    dir: Path
    branch: str
    slug: str

    @property
    def work(self) -> Path:
        return self.dir / "work"

    @property
    def state(self) -> Path:
        return self.dir / "state"

    @property
    def cfg(self) -> Path:
        return self.dir / "cfg"

    @property
    def container(self) -> str:
        return f"argus-box-{self.name}"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
                          timeout=600).stdout


def _clone(box: Box, checkout: Path, start: str, identity: tuple[str, str]) -> None:
    """The git part of :func:`prepare`."""
    _git(checkout, "fetch", "-q", "origin")
    _git(box.work, "init", "-q")
    refs = ["+refs/remotes/origin/dev:refs/remotes/origin/dev"]
    if start:
        _git(checkout, "fetch", "-q", "origin", start)
        refs.append(f"+refs/remotes/origin/{start}:refs/remotes/origin/{start}")
    _git(box.work, "fetch", "-q", "--no-tags", str(checkout.resolve()), *refs)
    _git(box.work, "checkout", "-q", "-b", box.branch, f"refs/remotes/origin/{start or 'dev'}")
    if start:  # `git push` from the PR branch updates the PR, with no -u needed
        _git(box.work, "config", f"branch.{box.branch}.remote", "origin")
        _git(box.work, "config", f"branch.{box.branch}.merge", f"refs/heads/{start}")
    _git(box.work, "remote", "add", "origin", f"https://github.com/{box.slug}.git")
    _git(box.work, "config", "user.name", identity[0])
    _git(box.work, "config", "user.email", identity[1])
    # the token is the box's GH_TOKEN; the helper only reads it, so the clone's config holds no secret
    _git(box.work, "config", "credential.helper",
         '!f() { test "$1" = get && echo username=x-access-token && echo "password=$GH_TOKEN"; }; f')


def prepare(checkout: str | Path, pack_id: str, slug: str, branch: str, cfg: BoxConfig, *,
            identity: tuple[str, str], start: str = "") -> Box:
    """A fresh clone of *checkout*'s ``origin/dev`` on *branch*, in a new box dir, its remote the forge's https
    URL; with *start* (a PR's branch, for a CI fix or review session), *branch* starts from ``origin/<start>``
    instead, and ``origin/dev`` is there too for a merge. Every git call on it happens here, before the box runs:
    after that it is the session's, untrusted."""
    if start and (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,200}", start) or ".." in start):
        raise BoxRefused(f"{start!r} isn't a plain branch name")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug):
        raise BoxRefused(f"{slug!r} isn't an owner/name GitHub slug")
    checkout = Path(checkout)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    # two sessions for one pack (a CI fix and a review) can start in the same second, and mkdir has no
    # exist_ok; a short random suffix keeps the dirs apart, as a conductor run id does
    uniq = uuid.uuid4().hex[:6]
    name = re.sub(r"[^a-z0-9-]", "-", f"{pack_id.removeprefix('pack-')[:40]}-{stamp}-{uniq}".lower())
    root = cfg.root_path
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    box = Box(name=name, dir=root / name, branch=branch, slug=slug)
    box.dir.mkdir(mode=0o700)
    for d in (box.work, box.state, box.cfg):
        d.mkdir(mode=0o700)
    try:
        _clone(box, checkout, start, identity)
    except BaseException:  # a box no session will start in: nothing else would remove it
        shutil.rmtree(box.dir, ignore_errors=True)
        raise
    return box


def write_session_files(box: Box, *, agent_token: str, base_url: str, blank: tuple[str, ...]) -> tuple[str, str]:
    """The box's ``--settings`` and ``--mcp-config`` files (0600, mounted read-only at ``/box-cfg``): the agent
    token as the MCP header and env, the shared secrets blank. Returns their paths inside the box. A *base_url* the
    token may not be sent to is refused (:class:`~auditor.http_credential.CredentialRefused`)."""
    url = base_url.rstrip("/") + "/mcp"
    settings = {"env": {"AI_AUDIT_AGENT_TOKEN": agent_token, **dict.fromkeys(blank, "")}}
    headers = http_credential.with_header(url, "X-API-Token", agent_token, what="the session's audit API token")
    mcp = {"mcpServers": {"ai-audit": {"type": "http", "url": url, "headers": headers}}}
    for fname, body in (("settings.json", settings), ("mcp.json", mcp)):
        p = box.cfg / fname
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(body, fh, indent=1)
    return "/box-cfg/settings.json", "/box-cfg/mcp.json"


def open_box(repo: str, checkout: str | Path, pack_id: str, branch: str, *, lock: AbstractContextManager[Any],
             start: str = "") -> Box:
    """A box for one session on *repo*: the network and the proxy with its allowlist up, then the clone
    (:func:`prepare`), made while *lock* is held, as it fetches in the working checkout."""
    from auditor.merge_trust import github_slug

    cfg = load_config()
    ensure_infra(cfg, egress_hosts(cfg), unattended=True)
    slug = github_slug(repo)
    if not slug:
        raise BoxRefused(f"{repo} has no GitHub mirror to push to")
    with lock:
        return prepare(checkout, pack_id, slug, branch, cfg, identity=bot_identity(slug), start=start)


def session_command(box: Box | None, binary: str, args: list[str], *, token: str, billing: str, settings: str | Path,
                    host_env: Mapping[str, str], cache_ttl: str) -> tuple[list[str], dict[str, str]]:
    """What starts a Claude session, and its environment: the one place that says box or host. Without a *box* it is
    *binary* on the host with *settings* and *host_env*, refused while the box is on (:func:`wanted`). With one it is the
    ``docker run`` and the docker client's env: the host's PATH and docker settings, plus the box's own variables,
    which ``-e NAME`` passes on by name. *cache_ttl*, how long the session's prompt cache lives, is all a caller adds
    to those."""
    if box is None:
        if wanted():
            raise BoxRefused("the box is on, so no Claude session runs on the host")
        return [binary, *args, "--settings", str(settings)], dict(host_env)
    if billing != "api":
        raise BoxRefused("plan billing would need the owner's claude.ai login in the box: box sessions bill the API key")
    if cache_ttl not in CACHE_TTLS:
        raise BoxRefused(f"the prompt cache time is one of {', '.join(CACHE_TTLS)}, not {cache_ttl[:20]!r}")
    api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        raise BoxRefused("ANTHROPIC_API_KEY is unset: a box session bills the API key")
    base = os.getenv(BASE_URL_VAR, "").strip()
    claude_bin = shutil.which(binary)
    if not claude_bin:
        raise BoxRefused(f"{binary!r} isn't on PATH: the box mounts the host's claude binary")
    cfg = load_config()
    gh_token = push_token(box.slug)
    settings_path, mcp_path = write_session_files(box, agent_token=token, base_url=base,
                                                  blank=tuple(agent_tokens.SHARED_SECRET_VARS))
    benv = box_env(cfg, gh_token=gh_token, agent_token=token, api_key=api_key, base_url=base,
                   cache_ttl=cache_ttl)
    argv = command(box, cfg, [*args, "--settings", settings_path, "--mcp-config", mcp_path, "--strict-mcp-config"],
                   sorted(benv), claude_bin=claude_bin)
    host = {k: v for k, v in os.environ.items() if k in ("PATH", "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT")}
    # benv's HOME is the box's: without this the client would look for its config (the current context, so the
    # daemon ensure_infra used) under /home/agent and fall back to the default socket
    host.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))
    return argv, {**host, **benv}


def box_env(cfg: BoxConfig, *, gh_token: str, agent_token: str, api_key: str, base_url: str,
            cache_ttl: str = "") -> dict[str, str]:
    """Everything the box's environment holds: :data:`FIXED_ENV`, the proxy, and the session's own credentials.
    Nothing is inherited from the host."""
    proxy = f"http://{cfg.proxy}:{PROXY_PORT}"
    env = {**FIXED_ENV, "HTTPS_PROXY": proxy, "HTTP_PROXY": proxy, "https_proxy": proxy, "http_proxy": proxy,
           "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1",
           "GH_TOKEN": gh_token, "AI_AUDIT_AGENT_TOKEN": agent_token, BASE_URL_VAR: base_url,
           "ANTHROPIC_API_KEY": api_key, CACHE_TTL_VAR: cache_ttl}
    return {k: v for k, v in env.items() if v}


def command(box: Box, cfg: BoxConfig, claude_args: list[str], env_names: list[str], *, claude_bin: str | Path,
            uid: int | None = None, gid: int | None = None) -> list[str]:
    """``docker run`` for the session. *env_names* are passed by name (``-e NAME``): their values come from the
    docker client's environment, so no secret is in the argv."""
    uid = os.getuid() if uid is None else uid
    gid = os.getgid() if gid is None else gid
    lim = cfg.limits
    argv = ["docker", "run", "--rm", "--name", box.container, "--label", f"{LABEL}.session={box.name}",
            "--network", cfg.network, "--user", f"{uid}:{gid}",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
            "--tmpfs", f"{BOX_TMP}:exec,size=4g", "--tmpfs", f"{BOX_HOME}:exec,size=2g,uid={uid},gid={gid}",
            "--memory", lim["memory"], "--cpus", lim["cpus"], "--pids-limit", lim["pids"],
            "-v", f"{box.work}:/work", "-v", f"{box.state}:/state", "-v", f"{box.cfg}:/box-cfg:ro",
            "-v", f"{Path(claude_bin).resolve()}:/usr/local/bin/claude:ro", "-w", "/work"]
    for n in env_names:
        argv += ["-e", n]
    return [*argv, cfg.image, "claude", *claude_args]


def transcript(box: Box, session_id: str) -> Path | None:
    """The session's transcript in the box's state dir (``CLAUDE_CONFIG_DIR``), or None. The session wrote that
    dir: a hit that resolves outside it (a symlinked file or project dir) is someone else's file, never read."""
    if not session_id or not _SESSION_ID.fullmatch(session_id):
        return None
    base = box.state.resolve()
    for p in (box.state / "projects").glob(f"*/{session_id}.jsonl"):
        real = p.resolve()
        if not p.is_symlink() and real.is_relative_to(base) and real.is_file():
            return real
    return None


def only_transcript(box: Box) -> Path | None:
    """The box's one transcript, for a session that ended without giving its id (a timeout); None when it has none
    or several. The same checks as :func:`transcript`."""
    ids = {p.stem for p in (box.state / "projects").glob("*/*.jsonl")}
    return transcript(box, ids.pop()) if len(ids) == 1 else None


PR_CLOCK_SKEW = timedelta(minutes=5)  # GitHub's clock against the host's


def branch_prs(branch: str, *, slug: str = "", cwd: Path | None = None, of: str = "head",
               state: str = "all") -> list[dict[str, Any]] | None:
    """The PRs whose *of* (``head`` or ``base``) is *branch*, newest first, from the repo itself: never one from a
    fork's branch of that name. The repo is *slug*, else *cwd*'s. None when GitHub couldn't say."""
    try:
        got = subprocess.run(["gh", "pr", "list", *(["--repo", slug] if slug else []), f"--{of}", branch,
                              "--state", state, "--json", "url,number,state,headRefOid,createdAt,isCrossRepository",
                              "--limit", "20"],
                             cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=60, check=False)
        if got.returncode:
            return None
        return [r for r in json.loads(got.stdout or "[]") if of == "base" or r.get("isCrossRepository") is False]
    except (subprocess.SubprocessError, OSError, ValueError, AttributeError, TypeError):
        return None


def pr_for(slug: str, branch: str, *, since: datetime | None = None, cwd: Path | None = None) -> str | None:
    """The PR this session opened from *branch*, asked of GitHub (never of the box's clone). Every attempt at a pack
    uses the same branch name, so only a PR from *slug* itself (not a fork's branch of that name) created at or
    after *since*, the session's start, counts: an earlier attempt's closed PR isn't this session's, and taking it
    for one would discard the clone and keep the claim. "" means GitHub shows none; None means it couldn't say, so a PR may
    exist. The box is kept either way. A session on the host asks the same with its worktree as *cwd*
    (``pack_loop.pr_for``)."""
    rows = branch_prs(branch, slug=slug, cwd=cwd)
    if rows is None:
        return None
    try:
        for row in rows:
            created = datetime.fromisoformat(str(row["createdAt"]))
            if since is None or created >= since - PR_CLOCK_SKEW:
                return str(row["url"])
        return ""
    except (ValueError, KeyError, TypeError):
        return None


def stop(box: Box, *, run: Runner = subprocess.run) -> None:
    """Remove the session's container: killing the docker client on a timeout leaves it running."""
    try:  # docker exits 0 for a container that is already gone
        _docker(["rm", "-f", box.container], run=run, timeout=60)
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning("agent-box: couldn't remove container %s, which may still run: %s", box.container,
                       str(getattr(exc, "stderr", "") or type(exc).__name__).strip()[:300])


def _remove_dir(path: Path) -> bool:
    """Remove a box dir. Whether it is gone: a session can leave a read-only directory in it."""
    shutil.rmtree(path, ignore_errors=True)
    if gone := not os.path.lexists(path):
        return gone
    logger.warning("agent-box: couldn't remove all of %s: remove the rest by hand", path)
    return False


def discard(box: Box, *, run: Runner = subprocess.run) -> None:
    """The container and the whole box dir. ``rmtree`` doesn't follow the symlinks a session may have left."""
    stop(box, run=run)
    _remove_dir(box.dir)


KEPT = "KEPT"  # in the box dir, outside every mount: the host wrote it, so the session can't fake or remove it


UNTRUSTED_GIT = "git.untrusted"  # where keep() moves the session's .git, outside the work tree
KEPT_HOW = (f"the session's .git (its config and hooks) is {UNTRUSTED_GIT}, untrusted: don't run git in it or "
            f"under work/; look at its commits in a copy, `git clone --no-local <box>/{UNTRUSTED_GIT} <dest>`")
KEPT_IN_PLACE = ("the session's .git (its config and hooks) could not be moved out of work/: run no git command there, "
                 "and open work/ in no editor that does")


def keep(box: Box, why: str, *, run: Runner = subprocess.run) -> None:
    """A session that ran but opened no PR: its container goes, its clone stays for a person (or :func:`sweep`
    after :data:`KEPT_AGE_S`). The host still never runs git in it, and nor should the person: the session wrote
    the clone's ``.git``, so a ``git status`` there could run a ``core.fsmonitor`` or hook it planted, as the owner.
    The ``.git`` is moved out of the work tree (a rename, which never follows a symlink) and :data:`KEPT` says how
    to look at it safely."""
    stop(box, run=run)
    how = KEPT_HOW
    try:
        if (box.work / ".git").is_symlink() or (box.work / ".git").exists():
            os.rename(box.work / ".git", box.dir / UNTRUSTED_GIT)
    except OSError:
        how = KEPT_IN_PLACE
        logger.warning("agent-box: couldn't move %s/.git aside: don't run git there", box.work)
    try:
        (box.dir / KEPT).write_text(f"{datetime.now(UTC).isoformat(timespec='seconds')} {why}\n{how}\n",
                                    encoding="utf-8")
    except OSError:
        logger.warning("agent-box: couldn't mark %s kept", box.dir)
    logger.warning("agent-box: kept %s (no PR: %s)", box.dir, why)


SWEEP_AGE_S = 6 * 3600  # past any session's timeout: a younger dir may be a box another lane is preparing
KEPT_AGE_S = 7 * 86400  # a kept box (no PR) waits this long for a person


def sweep(cfg: BoxConfig, *, run: Runner = subprocess.run, now: float | None = None,
          before: Callable[[Box], Any] | None = None) -> list[str]:
    """At a loop's start: every box dir older than :data:`SWEEP_AGE_S` with no running container (a killed
    run), and its stopped container. Their packs' claims expire as stale claims do. *before* gets each box just
    before its dir goes (the loop keeps its conversation)."""
    import time

    now = time.time() if now is None else now
    removed: list[str] = []
    try:
        out = _docker(["ps", "-a", "--filter", f"label={LABEL}.session", "--format", "{{.Names}} {{.State}}"],
                      run=run).stdout
    except (subprocess.SubprocessError, OSError) as exc:  # no listing: an unknown running set deletes nothing
        logger.warning("agent-box: sweep skipped, docker ps failed: %s", type(exc).__name__)
        return removed
    running = set()
    for line in out.splitlines():
        cname, _, state = line.partition(" ")
        if state.strip() in ("running", "paused", "restarting"):  # a paused box is still a live session's
            running.add(cname.removeprefix("argus-box-"))
    root = cfg.root_path
    if root.is_dir():
        for d in root.iterdir():
            try:
                if not d.is_dir() or d.is_symlink() or d.name in running:
                    continue
                kept = d / KEPT
                age = now - (kept.stat().st_mtime if kept.is_file() else d.stat().st_mtime)
                if age <= (KEPT_AGE_S if kept.is_file() else SWEEP_AGE_S):
                    if kept.is_file():
                        logger.info("agent-box: %s is kept (no PR); remove it once looked at", d)
                    continue
                _docker(["rm", "-f", f"argus-box-{d.name}"], run=run, check=False, timeout=60)
                if before is not None:
                    before(Box(name=d.name, dir=d, branch="", slug=""))
                if _remove_dir(d):
                    removed.append(d.name)
            except (subprocess.SubprocessError, OSError) as exc:
                logger.warning("agent-box: sweep skipped %s: %s", d.name, type(exc).__name__)
    return removed


def smoke(cfg: BoxConfig, hosts: list[str], *, run: Runner = subprocess.run) -> dict[str, Any]:
    """What a box can reach: each allowed host through the proxy, and a refused one, a direct route and a LAN
    address, which must all fail. Each probe is ``reached``, ``refused`` or ``error`` (the docker call raised, or
    docker itself exited 125/126/127 — its own failure, not curl's). ``ok`` only when every allowed host (at least one)
    was reached and every other probe was refused: an error isn't a refusal, and an empty reach set (no hosts,
    or only api.anthropic.com, which isn't probed) isn't proof anything was tested."""
    def probe(url: str, proxy: bool, *, flags: tuple[str, ...] = ()) -> str:
        p = f"http://{cfg.proxy}:{PROXY_PORT}"
        env = ["-e", f"HTTPS_PROXY={p}", "-e", f"HTTP_PROXY={p}"] if proxy else []
        try:
            r = _docker(["run", "--rm", "--network", cfg.network, "--cap-drop", "ALL", "--security-opt",
                         "no-new-privileges", *env, cfg.image, "curl", "-sS", *flags, "-m", "10",
                         "-o", "/dev/null", url], run=run, check=False, timeout=60)
        except (subprocess.SubprocessError, OSError) as exc:
            logger.warning("agent-box: smoke probe %s failed to run: %s", url, type(exc).__name__)
            return "error"  # didn't run: never counts as reached, and isn't proof of a refusal
        # 125 daemon error, 126 can't invoke, 127 command not found: docker never ran curl.
        if r.returncode in (125, 126, 127):
            logger.warning("agent-box: smoke probe %s failed to run: docker exit %s", url, r.returncode)
            return "error"
        return "reached" if r.returncode == 0 else "refused"

    reach = {h: probe(f"https://{h}/", True) for h in hosts if h not in ("api.anthropic.com",)}
    # -k: a router answers with a certificate curl refuses, which would read as "refused" though the box reached it
    refused = {"example.com via proxy": probe("https://example.com/", True, flags=("-k",)),
               "github.com direct": probe("https://github.com/", False, flags=("-k",)),
               # the proxy's refusal of a plain request is an HTTP 403, hence -f
               "plain http to an allowed host via proxy": probe("http://github.com/", True, flags=("-f",)),
               "LAN gateway via proxy": probe("https://192.168.1.1/", True, flags=("-k",))}
    ok = (bool(reach) and all(v == "reached" for v in reach.values())
          and all(v == "refused" for v in refused.values()))
    return {"reach": reach, "refused": refused, "ok": ok}
