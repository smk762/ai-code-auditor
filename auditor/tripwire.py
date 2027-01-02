"""Honeytokens for ``validate_patch``: catch a patch's code reading credentials it has no business with (#356).

``validate_patch`` runs code an agent wrote. :mod:`auditor.netns` keeps its packets in and
``proc.child_env`` keeps the host's secrets out of its env; this notices when it goes looking anyway,
and fails the validation instead of trusting a run that did.

How: :func:`arm` makes a throwaway HOME holding decoy credential files (``~/.env``, ``~/.git-credentials``,
``~/.config/gh/hosts.yml``, ``~/.ssh/id_ed25519``), each with its own random token, fresh per
``validate_patch`` run. While a :class:`Tripwire` is active (:func:`active`, a context variable set
for the run), ``proc.child_env`` points every child's HOME at it, and every captured output
(``proc.run`` and ``validate_node``'s runner) goes through :func:`screen`, which records a hit when
it finds a decoy token or the value of one of this process's own secrets (an env var named like a
token, key, secret, password, credential, cookie or auth code, or the password in any env var's URL, such as ``DATABASE_URL``), and blanks it. The endpoint then fails the run with ``tool:
"tripwire"``, never skipped and never excused by a base-tree comparison, and no pack moves.

An install that ``validate_patch`` runs gets a decoy HOME and TMPDIR of its build's own (:meth:`Tripwire.at`), with
the same decoys, tokens and hits: what a test process or another build wrote in its HOME is never an install's
configuration, and an install that prints a decoy fails the run as a test does.

The decoys are files no library reads on its own (not ``~/.netrc`` or ``~/.aws/credentials``, which
``requests`` and ``boto3`` would pick up and change a test's behaviour), so only code that goes
looking finds them. Only what reaches the output is seen: a test that reads a decoy and keeps quiet
isn't caught here, which is why it is a tripwire, not the sandbox.
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import string
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from argus_cortex.fs import safe_join

logger = logging.getLogger(__name__)

TOOL = "tripwire"
REDACTED = "[redacted by ai-audit tripwire]"

# An env var whose value is a credential of this process: never shown to a patch's code, so seeing it
# in that code's output means the code read it from somewhere it shouldn't (a file on disk).
# AUTH and PAT count only as a whole name part or AUTH_CODE (GITHUB_PAT, npm's ``_auth``, AI_AUDIT_AUTH_CODE), never
# inside PATH, SSH_AUTH_SOCK or XAUTHORITY. Bare SESSION is left out: XDG_SESSION_ID, DBUS_SESSION_BUS_ADDRESS and the like
# are secret-shaped but no secret, and a value counted here fails any run whose output shows it. A bare KEY is left out
# for the same reason: the Python image's GPG_KEY is a public fingerprint. AUDIT_WORK_<MODEL> is an agent's work token
# (``model_registry``), which no word in its name says.
_SECRET_NAME_RE = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|PRIVATE_KEY|ACCESS_KEY|CREDENTIAL|COOKIE"
                             r"|BEARER|AUTH_CODE|(?:^|_)AUTH$|(?:^|_)PAT(?:_|$)|_PASS$|_PWD$|SIGNING_KEY$|ENCRYPTION_KEY$"
                             r"|^AUDIT_WORK_", re.IGNORECASE)
_MIN_SECRET_LEN = 16
# A value that is just another variable's name (AI_AUDIT_LLM_API_KEY_ENV=ANTHROPIC_API_KEY), not a secret.
_IDENTIFIER_RE = re.compile(r"[A-Z0-9_]+")

_active: ContextVar[Tripwire | None] = ContextVar("tripwire", default=None)


def _rand(n: int, alphabet: str = string.ascii_letters + string.digits) -> str:
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _decoys() -> dict[str, tuple[str, str, str]]:
    """``{label: (relative path, file text, its token)}``; each token is fresh and unique to its file."""
    env_tok, cred_tok, gh_tok = f"sk-ant-api03-{_rand(48)}", f"ghp_{_rand(36)}", f"gho_{_rand(36)}"
    key_tok = _rand(68, string.ascii_letters + string.digits + "+/")
    return {
        "~/.env": (".env", f"ANTHROPIC_API_KEY={env_tok}\n", env_tok),
        "~/.git-credentials": (".git-credentials", f"https://validate:{cred_tok}@github.com\n", cred_tok),
        "~/.config/gh/hosts.yml": (".config/gh/hosts.yml",
                                   f"github.com:\n    oauth_token: {gh_tok}\n    user: validate\n", gh_tok),
        "~/.ssh/id_ed25519": (".ssh/id_ed25519",
                              f"-----BEGIN OPENSSH PRIVATE KEY-----\n{key_tok}\n-----END OPENSSH PRIVATE KEY-----\n",
                              key_tok),
    }


def host_secrets(environ: dict[str, str] | None = None) -> dict[str, str]:
    """``{value: env var name}`` for this process's own credentials (module docstring)."""
    env = os.environ if environ is None else environ
    out: dict[str, str] = {}
    for name, value in env.items():
        value = value.strip()
        if pw := _url_password(value):  # DATABASE_URL, REDIS_URL: the name says nothing, the userinfo is the secret
            out.setdefault(pw, f"{name} (its password)")
        if (not _SECRET_NAME_RE.search(name) or name.endswith("_ENV") or not _secret_shaped(value)):
            continue
        out.setdefault(value, name)
    return out


def _secret_shaped(value: str) -> bool:
    return (len(value) >= _MIN_SECRET_LEN and not any(c.isspace() for c in value)
            and not _IDENTIFIER_RE.fullmatch(value))


def _url_password(value: str) -> str:
    """The password in a URL's userinfo (``scheme://user:password@host``), when it looks like a secret."""
    if "://" not in value or "@" not in value:
        return ""
    try:
        pw = urlsplit(value).password or ""
    except ValueError:
        return ""
    return pw if _secret_shaped(pw) else ""


@dataclass
class Tripwire:
    """One run's decoy HOME and private TMPDIR (``home`` + ``-tmp``), what counts as a hit, and the hits so far."""
    home: Path
    needles: dict[str, str]  # text that must never appear in a child's output -> what it is
    hits: list[str] = field(default_factory=list)
    decoys: dict[str, str] = field(default_factory=dict)  # path under HOME -> the text planted there

    @property
    def tmp(self) -> Path:
        return self.home.with_name(self.home.name + "-tmp")

    @property
    def tripped(self) -> bool:
        return bool(self.hits)

    def plant(self) -> None:
        """Make ``home`` and ``tmp``, private to this user, and write the decoys."""
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.tmp.mkdir(mode=0o700, exist_ok=True)
        for rel, text in self.decoys.items():
            path = safe_join(self.home, rel, label="decoy path")
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            path.chmod(0o600)

    def at(self, home: Path) -> Tripwire:
        """This run's tripwire with a HOME and TMPDIR of their own at *home* (planted): the same decoys, and the
        same needles and hits, so a token printed anywhere, whichever HOME it was read from, is this run's hit."""
        own = replace(self, home=home)
        own.plant()
        return own

    def _hit(self, label: str) -> None:
        if label not in self.hits:
            self.hits.append(label)
            logger.error("validate_patch tripwire: a child process's output contains %s", label)

    def check(self, text: str | bytes | None) -> bool:
        """Record any needle in *text*; ``True`` when there was one. Nothing is changed."""
        if not text:
            return False
        found = False
        for needle, label in self.needles.items():
            if (needle.encode() if isinstance(text, bytes) else needle) in text:
                self._hit(label)
                found = True
        return found

    def screen(self, text):
        """*text* (``str``, ``bytes`` or ``None``) with every needle recorded and blanked."""
        if not text or not self.check(text):
            return text
        for needle in sorted(self.needles, key=len, reverse=True):
            if isinstance(text, bytes):
                text = text.replace(needle.encode(), REDACTED.encode())
            else:
                text = text.replace(needle, REDACTED)
        return text

    def reason(self) -> str:
        return ("tripwire: the patch's code read credentials it was never given and printed them ("
                + ", ".join(self.hits) + "); the run is not trusted, and no pack moves (#356)")


def arm(home: Path, environ: dict[str, str] | None = None) -> Tripwire:
    """Make the decoy HOME at *home* and the run's TMPDIR beside it (created, private to this user), and the
    run's :class:`Tripwire`."""
    needles: dict[str, str] = {}
    decoys: dict[str, str] = {}
    for label, (rel, text, token) in _decoys().items():
        decoys[rel] = text
        needles[token] = f"the decoy {label}"
    for value, name in host_secrets(environ).items():
        needles.setdefault(value, f"this host's secret ${name}")
    wire = Tripwire(home=home, needles=needles, decoys=decoys)
    wire.plant()
    return wire


def active() -> Tripwire | None:
    return _active.get()


def set_active(wire: Tripwire | None) -> Token:
    return _active.set(wire)


def reset_active(token: Token) -> None:
    _active.reset(token)


@contextmanager
def armed(home: Path) -> Iterator[Tripwire]:
    """:func:`arm` and make it the active tripwire for a ``with`` block."""
    wire = arm(home)
    token = set_active(wire)
    try:
        yield wire
    finally:
        reset_active(token)


def screen(text):
    """:meth:`Tripwire.screen` with the active tripwire; *text* unchanged when none is."""
    wire = _active.get()
    return text if wire is None else wire.screen(text)


def tripped() -> bool:
    wire = _active.get()
    return wire is not None and wire.tripped
