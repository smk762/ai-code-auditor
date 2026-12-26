"""The merge route's GitHub App credential: short-lived installation tokens minted from the App's private key.

The merge route (``auditor/server_merge.py``) merges with its own identity (``github_auth.merge_credential``). That
is either a static token (``AI_AUDIT_MERGE_TOKEN``) or, here, a GitHub App:

- ``AI_AUDIT_MERGE_APP_ID``: the App's ID or client ID, the JWT's ``iss``.
- ``AI_AUDIT_MERGE_APP_KEY_FILE``: the path to the App's private key (PEM). A file, never the key in an env var. It
  must not sit where a confined validate_patch run can read it (:func:`exposed_reason`: the system directories
  ``netns.SYSTEM_RO`` and this interpreter's prefix), or untrusted test code could print it.
- ``AI_AUDIT_MERGE_APP_INSTALLATION_ID``, optional: unset, the installation is looked up for the repo
  (``GET /repos/{owner}/{repo}/installation``, which answers 404 for a repo the App wasn't given) and cached per
  repo.

An installation token lasts an hour, so the route mints its own (:class:`AppTokens`): an RS256 JWT backdated
:data:`JWT_BACKDATE_S` and valid :data:`JWT_LIFETIME_S` (GitHub allows 10 minutes) → ``POST
/app/installations/{id}/access_tokens`` scoped to the one repository being merged and to :data:`PERMISSIONS`, the
least the route's calls need. A token is reused until :data:`REFRESH_MARGIN_S` before its ``expires_at``, behind one
lock. A 401 on a cached token mints once more (:meth:`AppTokenSource.invalidate`), never twice.

A mint that fails raises :class:`MintError`, whose ``reason`` names what to fix (bad key, App not installed on the
repo, permissions not granted, clock skew, GitHub down) and whose message never holds the key or a token. The route
refuses on it; it never falls back to the read token. No token or key is ever logged. :func:`live_tokens` lists every
token minted in this process, so the route scrubs them from any text it keeps. This file is merge policy
(``autonomy.POLICY_PATHS``).
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)

APP_ID_ENV = "AI_AUDIT_MERGE_APP_ID"
APP_KEY_FILE_ENV = "AI_AUDIT_MERGE_APP_KEY_FILE"
APP_INSTALLATION_ENV = "AI_AUDIT_MERGE_APP_INSTALLATION_ID"
APP_ENVS = (APP_ID_ENV, APP_KEY_FILE_ENV, APP_INSTALLATION_ENV)

API = "https://api.github.com"
JWT_BACKDATE_S = 60  # GitHub's advice: iat a minute in the past, for clock drift
JWT_LIFETIME_S = 300  # from now; GitHub refuses exp more than 10 minutes after iat
REFRESH_MARGIN_S = 300  # a cached installation token is replaced this long before it expires
CLOCK_SKEW_S = 30  # past this, a refused JWT is put down to this host's clock
KEPT_TOKENS = 64  # minted tokens remembered for scrubbing

# What the route does with the token (server_merge.GitHubMergeHub), per GitHub's "Permissions required for GitHub
# Apps": GET pulls/{n} (pull requests read), GraphQL statusCheckRollup on the head (checks read, commit statuses
# read), GET compare (contents read), PUT pulls/{n}/merge (contents write). Metadata read comes with every App.
PERMISSIONS: dict[str, str] = {"contents": "write", "pull_requests": "read", "checks": "read", "statuses": "read",
                               "metadata": "read"}

# MintError reasons, each with what a person does about it.
REASONS: dict[str, str] = {
    "key_unreadable": f"the key file ({APP_KEY_FILE_ENV}) can't be read: check the path and its mount into the "
                      "audit-api container",
    "key_exposed": "the key file sits where a validate_patch run can read it: move it out of the system "
                   "directories (under the owner's home, mounted read-only at the same path), and leave "
                   "AI_AUDIT_VALIDATE_FS unset (isolate), since `allow` lets every run read any file",
    "key_invalid": "the key file isn't an RSA private key GitHub's JWT can be signed with: download a new one from "
                   "the App's settings",
    "app_id_invalid": f"{APP_ID_ENV} must be the App's numeric ID or its client ID",
    "jwt_refused": "GitHub refused the App's JWT: the App ID and the key don't belong together, or the key was "
                   "revoked",
    "clock_skew": "GitHub refused the App's JWT and this host's clock is off from GitHub's: fix the clock (NTP)",
    "not_installed": "the App isn't installed on this repository: install it there (Settings > GitHub Apps)",
    "permissions": "GitHub refused the token's scope: the repo isn't among the installation's repositories, or the "
                   "App lacks a permission the route needs (contents write, pull requests read, checks read, "
                   "commit statuses read): add the repo to the installation, grant the permissions and accept "
                   "them on the installation",
    "github_error": "GitHub answered the mint with an error: try again, and see githubstatus.com",
    "unreachable": "GitHub couldn't be reached to mint a token",
}


class MintError(Exception):
    """A token couldn't be minted. ``reason`` is a key of :data:`REASONS`; the message never holds a secret."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(REASONS.get(reason, reason) + (f" ({detail})" if detail else ""))


@dataclass(frozen=True)
class AppSettings:
    app_id: str
    key_file: str
    installation_id: str = ""


def settings_from_env() -> AppSettings | None:
    """The App settings, or None when neither the ID nor the key file is set."""
    app_id = os.getenv(APP_ID_ENV, "").strip()
    key = os.getenv(APP_KEY_FILE_ENV, "").strip()
    inst = os.getenv(APP_INSTALLATION_ENV, "").strip()
    if not (app_id or key or inst):
        return None
    return AppSettings(app_id, key, inst)


def set_envs() -> list[str]:
    """The App settings that are set, by name."""
    return [n for n in APP_ENVS if os.getenv(n, "").strip()]


def exposed_reason(path: str | Path) -> str:
    """Why *path* is readable by a validate_patch run (``netns.fs_paths``), or "". A confined run may read the
    system directories and the install prefix of the interpreter it runs; the key must be in neither. Under
    ``AI_AUDIT_VALIDATE_FS=allow`` no run is confined, so no path is safe."""
    from auditor import netns

    if netns.fs_mode() == netns.ALLOW:
        return f"{netns.FS_MODE_ENV}={netns.ALLOW} runs validate_patch tests unconfined, so they can read any file"

    p = Path(path).expanduser().resolve()
    # Landlock opens each SYSTEM_RO entry and follows symlinks (/lib -> /usr/lib on merged-/usr), so a key
    # under the target is readable even when the literal root is not a parent of the resolved path. Keep the
    # unresolved form too: a root that does not resolve must still match.
    raw = [Path(r) for r in netns.SYSTEM_RO] + [Path(sys.prefix), Path(sys.base_prefix)]
    roots = list(dict.fromkeys(form for root in raw for form in (root, root.resolve())))
    for root in roots:
        if p == root or root in p.parents:
            return f"it is under {root}"
    return ""


class AppHub(Protocol):
    """GitHub's App endpoints: ``(status, body, server date or None)``; status 0 when GitHub couldn't be reached."""

    def request(self, method: str, path: str, *, bearer: str, body: Any = None) -> tuple[int, Any, datetime | None]:
        ...


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _api_origin(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if (
        scheme not in _DEFAULT_PORTS
        or not host
        or "%" in host
        or parts.username is not None
        or parts.password is not None
    ):
        return None
    return scheme, host, _DEFAULT_PORTS[scheme] if port is None else port


def _in_api_scope(url: str, base_origin: tuple[str, str, int], base_prefix: str) -> bool:
    if _api_origin(url) != base_origin:
        return False
    parts = urllib.parse.urlsplit(url)
    decoded = urllib.parse.unquote(parts.path)
    decoded_prefix = urllib.parse.unquote(base_prefix)
    if (
        "\\" in parts.path
        or "\\" in decoded
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in decoded)
        or any(seg in (".", "..") for seg in parts.path.split("/"))
        or any(seg in (".", "..") for seg in decoded.split("/"))
    ):
        return False
    return parts.path.startswith(base_prefix) and decoded.startswith(decoded_prefix)


class GitHubAppHub:
    def __init__(self, api: str = API) -> None:
        self.api = api

    def request(self, method: str, path: str, *, bearer: str, body: Any = None) -> tuple[int, Any, datetime | None]:
        from urllib.parse import unquote, urljoin, urlsplit

        from auditor import http_credential, http_open

        if not isinstance(self.api, str) or any(ord(c) <= 0x20 or ord(c) == 0x7F or c == "\\" for c in self.api):
            raise ValueError("the GitHub API base must be http(s) with a host and no credentials")
        maybe_origin = _api_origin(self.api)
        if maybe_origin is None:
            raise ValueError("the GitHub API base must be http(s) with a host and no credentials")
        base_origin: tuple[str, str, int] = maybe_origin
        base = urlsplit(self.api)
        decoded_base = unquote(base.path)
        if (
            base.query
            or base.fragment
            or "\\" in decoded_base
            or any(ord(c) < 0x20 or ord(c) == 0x7F for c in decoded_base)
            or any(seg in (".", "..") for seg in decoded_base.split("/"))
        ):
            raise ValueError("the GitHub API base must be http(s) with a host and no credentials")
        norm_base_segs = [seg for seg in base.path.split("/") if seg]
        base_prefix = ("/" + "/".join(norm_base_segs) + "/") if norm_base_segs else "/"
        base_url = f"{base.scheme}://{base.netloc}{base_prefix}"

        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or path.startswith("//")
            or "#" in path
            or any(ord(c) <= 0x20 or ord(c) == 0x7F or c == "\\" for c in path)
        ):
            raise ValueError("the GitHub API path must be a single absolute path")
        try:
            rel = urlsplit(path)
        except ValueError:
            raise ValueError("the GitHub API path must be a single absolute path") from None
        decoded_rel = unquote(rel.path)
        if (
            rel.scheme
            or rel.netloc
            or rel.fragment
            or rel.username is not None
            or rel.password is not None
            or "@" in rel.path
            or "@" in decoded_rel
            or "\\" in decoded_rel
            or any(ord(c) < 0x20 or ord(c) == 0x7F for c in decoded_rel)
            or any(seg in (".", "..") for seg in rel.path.split("/"))
            or any(seg in (".", "..") for seg in decoded_rel.split("/"))
        ):
            raise ValueError("the GitHub API path must be a single absolute path")
        url = urljoin(base_url, "./" + path.lstrip("/"))
        if not _in_api_scope(url, base_origin, base_prefix):
            raise ValueError("the GitHub API request URL left the configured host")
        req = http_credential.request(url, bearer=bearer, method=method,
                                      data=None if body is None else json.dumps(body).encode(),
                                      headers={"Accept": "application/vnd.github+json",
                                               "X-GitHub-Api-Version": "2022-11-28",
                                               "Content-Type": "application/json",
                                               "User-Agent": "ai-code-auditor-merge-route"})
        class _ScopedRedirect(http_open.SameOriginRedirect):
            def redirect_request(self, r: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any,
                                 newurl: str) -> urllib.request.Request | None:
                new = super().redirect_request(r, fp, code, msg, headers, newurl)
                if new is not None and not _in_api_scope(new.full_url, base_origin, base_prefix):
                    new.unredirected_hdrs.clear()
                    setattr(new, "same_origin_headers", None)
                return new

        use_scoped = (
            getattr(http_open.urlopen, "__module__", None) == "auditor.http_open"
            and getattr(http_open.urlopen, "__qualname__", None) == "urlopen"
            and getattr(urllib.request.urlopen, "__module__", None) == "urllib.request"
            and getattr(urllib.request.urlopen, "__qualname__", None) == "urlopen"
        )
        open_req = urllib.request.build_opener(_ScopedRedirect).open if use_scoped else http_open.urlopen
        try:
            with open_req(req, timeout=30) as resp:
                final_url = resp.geturl() if hasattr(resp, "geturl") else getattr(resp, "url", None)
                if isinstance(final_url, str) and final_url and not _in_api_scope(final_url, base_origin, base_prefix):
                    raise urllib.error.URLError("redirect left the configured GitHub API base")
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, _json(raw), _date(resp.headers.get("Date"))
        except urllib.error.HTTPError as exc:
            try:
                exc_url = exc.geturl() if hasattr(exc, "geturl") else getattr(exc, "url", None)
                if isinstance(exc_url, str) and exc_url and not _in_api_scope(exc_url, base_origin, base_prefix):
                    logger.info("merge app: %s %s failed: out-of-scope HTTPError", method, path)
                    return 0, {}, None
                try:
                    raw = exc.read().decode("utf-8", errors="replace")
                except OSError:
                    raw = ""
                return exc.code, _json(raw), _date(exc.headers.get("Date") if exc.headers else None)
            finally:
                try:
                    exc.close()
                except OSError:
                    pass
        except (urllib.error.URLError, OSError) as exc:
            logger.info("merge app: %s %s failed: %s", method, path, type(exc).__name__)
            return 0, {}, None


def _json(raw: str) -> Any:
    try:
        return json.loads(raw) if raw.strip() else {}
    except (ValueError, RecursionError):
        return {}


def _date(value: str | None) -> datetime | None:
    try:
        return parsedate_to_datetime(value) if value else None
    except (TypeError, ValueError):
        return None


def _message(body: Any) -> str:
    """GitHub's own error message (never a secret: it echoes no credential), cut short."""
    return str(body.get("message") or "")[:200] if isinstance(body, dict) else ""


_minted: deque[str] = deque(maxlen=KEPT_TOKENS)
_minted_lock = threading.Lock()


def live_tokens() -> list[str]:
    """Every installation token minted in this process (the last :data:`KEPT_TOKENS`), for scrubbing text."""
    with _minted_lock:
        return list(_minted)


class AppTokens:
    """Installation tokens for one App, cached per (installation, repository, permissions) until near expiry."""

    def __init__(self, settings: AppSettings, *, hub: AppHub | None = None,
                 clock: Any = time.time) -> None:
        self.settings = settings
        self.hub = hub or GitHubAppHub()
        self.clock = clock
        self._lock = threading.RLock()
        self._tokens: dict[tuple[str, str, str], tuple[str, float]] = {}
        self._installations: dict[str, str] = {}
        self._identity = ""
        self._app_id: int | None = None
        self._bot_user_id: int | None = None

    # ── the App's JWT ──
    def _jwt(self) -> str:
        import jwt

        app_id = self.settings.app_id
        if not app_id or not all(c.isalnum() or c in "._-" for c in app_id):
            raise MintError("app_id_invalid")
        path = self.settings.key_file
        if not path:
            raise MintError("key_unreadable", f"{APP_KEY_FILE_ENV} is unset")
        if why := exposed_reason(path):
            raise MintError("key_exposed", why)
        try:
            key = Path(path).expanduser().read_bytes()
        except OSError as exc:
            raise MintError("key_unreadable", type(exc).__name__) from None
        now = int(self.clock())
        claims = {"iat": now - JWT_BACKDATE_S, "exp": now + JWT_LIFETIME_S,
                  "iss": app_id}  # GitHub takes the App ID or client ID, as a string
        try:
            return jwt.encode(claims, key, algorithm="RS256")
        except Exception as exc:  # noqa: BLE001 — any key problem; the exception's text could quote the key: type only
            raise MintError("key_invalid", type(exc).__name__) from None

    def _app_call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        code, got, server_now = self.hub.request(method, path, bearer=self._jwt(), body=body)
        if code == 0:
            raise MintError("unreachable")
        if code == 401:
            skew = abs(server_now.timestamp() - self.clock()) if server_now else 0.0
            if skew > CLOCK_SKEW_S:
                raise MintError("clock_skew", f"off by {int(skew)} s; GitHub: {_message(got)}")
            raise MintError("jwt_refused", f"GitHub: {_message(got)}")
        return code, got

    # ── lookups ──
    def installation_for(self, slug: str) -> str:
        """The installation id that covers *slug*: the setting, else ``GET /repos/{slug}/installation`` (cached per
        repo: an installation on the owner can still leave this repo out)."""
        if self.settings.installation_id:
            return self.settings.installation_id
        repo = slug.lower()
        with self._lock:
            if repo in self._installations:
                return self._installations[repo]
            code, got = self._app_call("GET", f"/repos/{slug}/installation")
            if code == 404:
                raise MintError("not_installed", slug)
            if code != 200 or not isinstance(got, dict) or not got.get("id"):
                raise MintError("github_error", f"installation lookup for {slug}: HTTP {code}: {_message(got)}")
            self._installations[repo] = str(got["id"])
            return self._installations[repo]

    def installed_on(self, slug: str) -> bool | None:
        """Whether the App is installed on *slug* itself (not just its owner), or None when that couldn't be read."""
        try:
            code, _ = self._app_call("GET", f"/repos/{slug}/installation")
        except MintError:
            return None
        return True if code == 200 else False if code == 404 else None

    def identity(self) -> str:
        """``<app-slug>[bot]``, the login the App's merges show as, from ``GET /app``; cached."""
        with self._lock:
            if not self._identity:
                code, got = self._app_call("GET", "/app")
                slug = got.get("slug") if code == 200 and isinstance(got, dict) else None
                if not slug:
                    raise MintError("github_error", f"GET /app: HTTP {code}: {_message(got)}")
                self._identity = f"{slug}[bot]"
            return self._identity

    def app_id_number(self) -> int | None:
        """The App's numeric id, the one a ruleset's bypass list names it by (an ``Integration`` actor's
        ``actor_id``): ``GET /app``'s ``id`` (read once), else the setting where it is that number rather than the
        client ID; None when neither says."""
        with self._lock:
            if self._app_id is None:
                try:
                    code, got = self._app_call("GET", "/app")
                except MintError:
                    code, got = 0, None
                if code == 200 and isinstance(got, dict) and str(got.get("id", "")).isdigit():
                    self._app_id = int(got["id"])
            if self._app_id is not None:
                return self._app_id
        return int(self.settings.app_id) if self.settings.app_id.isdigit() else None

    def bot_user_id(self, slug: str) -> int:
        """The numeric id of the App's bot user (``GET /users/<slug>[bot]``, which an App JWT can't call: asked with a
        read-only installation token for *slug*); cached. Its noreply address ``<id>+<login>@…`` is the one GitHub
        links commits to."""
        with self._lock:
            if self._bot_user_id is None:
                login = self.identity()
                code, got, _ = self.hub.request("GET", f"/users/{urllib.parse.quote(login)}",
                                                bearer=self.token(slug, {"metadata": "read"}))
                uid = str(got.get("id") or "") if code == 200 and isinstance(got, dict) else ""
                if not uid.isdigit():
                    raise MintError("github_error", f"GET /users/{login}: HTTP {code}: {_message(got)}")
                self._bot_user_id = int(uid)
            return self._bot_user_id

    def ids(self) -> set[str]:
        """Every ID GitHub knows the App by: its numeric id and client ID from ``GET /app``, and the setting. Raises
        :class:`MintError` when ``GET /app`` doesn't answer them, so a comparison never passes on a guess."""
        code, got = self._app_call("GET", "/app")
        if code != 200 or not isinstance(got, dict) or not str(got.get("id", "")).isdigit():
            raise MintError("github_error", f"GET /app: HTTP {code}: {_message(got)}")
        return {self.settings.app_id, str(got["id"]), *([str(got["client_id"])] if got.get("client_id") else [])}

    # ── tokens ──
    def token(self, slug: str, permissions: dict[str, str] | None = None) -> str:
        """An installation token for the one repository *slug*, with *permissions* (default :data:`PERMISSIONS`),
        reused until :data:`REFRESH_MARGIN_S` before it expires."""
        perms = dict(permissions or PERMISSIONS)
        with self._lock:
            for attempt in (1, 2):
                cached = slug.lower() in self._installations
                inst = self.installation_for(slug)
                key = (inst, slug.lower(), json.dumps(perms, sort_keys=True))
                hit = self._tokens.get(key)
                if hit and hit[1] - REFRESH_MARGIN_S > self.clock():
                    return hit[0]
                try:
                    tok, expires = self._mint(inst, slug, perms)
                except MintError as exc:
                    # A looked-up installation that is gone (the App reinstalled, or moved to another installation)
                    # is looked up again once, not reused until the process restarts.
                    if exc.reason == "not_installed" and cached and attempt == 1:
                        self._installations.pop(slug.lower(), None)
                        continue
                    raise
                self._tokens[key] = (tok, expires)
                return tok
            raise AssertionError("unreachable")  # pragma: no cover

    def invalidate(self, slug: str, stale: str) -> None:
        """Drop *stale* (GitHub answered 401 to it) so the next :meth:`token` mints a new one."""
        with self._lock:
            for key, (tok, _) in list(self._tokens.items()):
                if tok == stale and key[1] == slug.lower():
                    del self._tokens[key]

    def _mint(self, inst: str, slug: str, perms: dict[str, str]) -> tuple[str, float]:
        if not inst.isdigit():
            raise MintError("github_error", f"installation id {inst!r} isn't a number")
        name = slug.split("/", 1)[1] if "/" in slug else slug
        code, got = self._app_call("POST", f"/app/installations/{inst}/access_tokens",
                                   {"repositories": [name], "permissions": perms})
        if code == 404:
            raise MintError("not_installed", f"installation {inst}")
        if code == 422:
            raise MintError("permissions", f"{slug}: GitHub: {_message(got)}")
        if code != 201 or not isinstance(got, dict) or not got.get("token"):
            raise MintError("github_error", f"HTTP {code}: {_message(got)}")
        tok = str(got["token"])
        with _minted_lock:
            _minted.append(tok)
        try:
            expires = datetime.fromisoformat(str(got.get("expires_at")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            expires = self.clock() + REFRESH_MARGIN_S + 60  # unknown: assume short, re-mint soon
        logger.info("merge app: minted a token for %s (installation %s), expires %s", slug, inst,
                    got.get("expires_at"))
        return tok, expires


class AppTokenSource:
    """The merge hub's credential for one repository: :meth:`get` a token, :meth:`invalidate` one GitHub refused."""
    refreshable = True

    def __init__(self, tokens: AppTokens, slug: str) -> None:
        self.tokens, self.slug = tokens, slug

    def get(self) -> str:
        return self.tokens.token(self.slug)

    def invalidate(self, stale: str) -> None:
        self.tokens.invalidate(self.slug, stale)


_shared: dict[AppSettings, AppTokens] = {}
_shared_lock = threading.Lock()


def tokens_for(settings: AppSettings) -> AppTokens:
    """The process's one :class:`AppTokens` for *settings* (a changed setting gets its own, with an empty cache)."""
    with _shared_lock:
        if settings not in _shared:
            _shared[settings] = AppTokens(settings)
        return _shared[settings]


def reset() -> None:
    """Forget every cached token, installation and identity (tests)."""
    with _shared_lock:
        _shared.clear()
    with _minted_lock:
        _minted.clear()
