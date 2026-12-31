"""Which repos' code or findings a non-Anthropic model may see.

Anthropic and local models always may: an Anthropic call is the deployment's trusted provider, and a local
model (Ollama, unless aimed at its hosted API or a public IP address; the local-hash embedder; or an
OpenAI-compatible server on a loopback or private-network address) doesn't leave the operator's network. Any other model (OpenAI, xAI, Gemini, a name this module
doesn't recognise, or any model behind a hosting prefix: ``vertex_ai/claude-…`` is Google's call, not Anthropic's,
``providers.provider_of``) is an outside model. It is refused unless every repo the call involves sets
``allow_outside_models: true`` in ``config/ecosystem.yaml`` (or the active profile's copy).

- A repo that isn't an enabled entry in that file counts as not opted in, and so does an empty repo name.
- A call that names no repo (a suite-level call, such as a conductor completion or an equivalence check
  with no repo given) counts as involving every enabled repo. It is allowed only when all of them opted in.
  A suite call can carry any repo's text, so this is the smallest rule that never lets a non-opted repo's
  code through.

``check`` raises ``OutsideModelRefused``, and every place that sends a repo's code or findings to a model
calls it: the scan client (``LLMClient.generate``), the conductor (``conductor.llm.completion``), the
outside-model judge (``public_scope.PublicScope.refusal``, on top of its public-repo and opsec checks) and
the remote code embedder (``semantic.embedding_index.EmbeddingIndex.rebuild`` and ``search``).

A provider in :data:`PUBLIC_ONLY` also needs every repo public on GitHub, opted in or not: OpenRouter passes the
call to a host it picks, which may keep what it is sent (owner's call, 2026-12-24). An ``openai-compatible``
endpoint on its host counts as it. A lookup that fails counts as
private, and only a definite answer is remembered for the process.
"""
from __future__ import annotations

import ipaddress
import logging
import socket
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlparse

from auditor.providers import LOCAL, provider_of

logger = logging.getLogger(__name__)

ANTHROPIC = "anthropic"
OUTSIDE = "outside"
OPT_IN_KEY = "allow_outside_models"


# Providers that see public repos only, whatever a repo's opt-in says.
PUBLIC_ONLY = frozenset({"openrouter"})
# Their API hosts: an ``openai-compatible`` provider aimed at one is that provider's call.
_PUBLIC_ONLY_HOSTS = ("openrouter.ai",)
_VISIBILITY: dict[str, str] = {}


def _github_visibility(repo: str) -> str | None:
    """'public' / 'private' from GitHub, or None when the lookup fails."""
    from auditor.github_auth import github_token
    from auditor.repo_visibility import github_visibility

    return github_visibility(repo, github_token())


def _public_only(provider_or_model: str, endpoint: str) -> bool:
    """Whether the call goes to a :data:`PUBLIC_ONLY` provider, by its name, its model id or the *endpoint*'s host."""
    name = (provider_or_model or "").strip().lower()
    host = (urlparse(endpoint if "//" in endpoint else f"//{endpoint}").hostname or "").rstrip(".")
    return (name in PUBLIC_ONLY or provider_of(name) in PUBLIC_ONLY
            or any(host == h or host.endswith("." + h) for h in _PUBLIC_ONLY_HOSTS))


def public(repo: str) -> bool:
    """Whether GitHub says *repo* is public. A failed lookup is not remembered, and counts as not public. In an audit
    profile, never: the lookup asks about the suite owner's repo of that name, which may be another repo."""
    from auditor import profile

    if profile.active() is not None:
        return False
    if repo not in _VISIBILITY:
        seen = _github_visibility(repo) if repo else None
        if seen is None:
            return False
        _VISIBILITY[repo] = seen
    return _VISIBILITY[repo] == "public"


def wider(target: str, source: str) -> bool:
    """Whether text from *source* would reach more readers as *target*'s: outside models *source* hasn't opted in to,
    or the public. A visibility GitHub doesn't tell counts against it. An audit profile's repos are never looked up."""
    from auditor import profile

    if opted_in(target) and not opted_in(source):
        return True
    return profile.active() is None and _github_visibility(source) != "public" and _github_visibility(target) != "private"


class OutsideModelRefused(PermissionError):
    """A non-Anthropic, non-local model was asked to see a repo that hasn't opted in."""


def _host(endpoint: str) -> str:
    """The host *endpoint* is sent to, without the final dot of a full DNS name. "" when it names none, or holds a
    backslash: ``urlparse`` reads that as part of the user name, and ``requests`` as the end of the host."""
    if "\\" in endpoint:
        return ""
    return (urlparse(endpoint if "//" in endpoint else f"//{endpoint}").hostname or "").removesuffix(".")


def _local_endpoint(endpoint: str) -> bool:
    """Whether *endpoint* is on this host or a private network: the unspecified bind address, loopback,
    RFC 1918, link-local."""
    raw = endpoint.strip()
    if raw:
        for candidate in (raw, raw.lstrip("[").rstrip("]")):
            try:
                ip = ipaddress.ip_address(candidate)
            except ValueError:
                continue
            if ip.version == 6 and ip.ipv4_mapped is not None:  # ::ffff:a.b.c.d is a.b.c.d
                ip = ip.ipv4_mapped
            if ip.is_unspecified:
                return True
            return any(ip in net for net in _LOCAL_NETS)

    host = _host(endpoint)
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False  # a hostname could resolve anywhere: fail closed
    if ip.version == 6 and ip.ipv4_mapped is not None:  # ::ffff:a.b.c.d is a.b.c.d
        ip = ip.ipv4_mapped
    # 0.0.0.0 and :: are this host's bind address (``is_private`` counted them). Never use ``is_private``
    # itself: it also covers Teredo, 6to4 and documentation ranges, and before Python 3.12.4 every
    # IPv4-mapped address, which reach public hosts. The rest of 0.0.0.0/8 is not this bind address.
    if ip.is_unspecified:
        return True
    return any(ip in net for net in _LOCAL_NETS)


def private_endpoint(endpoint: str) -> bool:
    """Whether *endpoint* is on this host or a private network, a hostname included when every address it resolves to
    is. One that doesn't resolve is not."""
    if _local_endpoint(endpoint):
        return True
    host = _host(endpoint)
    try:
        found = {str(info[4][0]).split("%", 1)[0] for info in socket.getaddrinfo(host, None)} if host else set()
    except (OSError, UnicodeError):
        return False
    return bool(found) and all(_local_endpoint(f"[{ip}]" if ":" in ip else ip) for ip in found)


_OLLAMA_CLOUD = "ollama.com"


def _public_ollama_endpoint(endpoint: str) -> bool:
    """Whether an Ollama *endpoint* is off the operator's network: Ollama's hosted API, a public IP address in any
    spelling the resolver takes (``134744072`` is 8.8.8.8), or one whose host is unclear (:func:`_host`). A bare
    hostname stays local: GPU lease nodes are addressed by name."""
    host = _host(endpoint)
    if "\\" in endpoint or host == _OLLAMA_CLOUD or host.endswith("." + _OLLAMA_CLOUD):
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        try:
            return not _local_endpoint(socket.inet_ntoa(socket.inet_aton(host)))
        except (OSError, ValueError):
            return False
    return not _local_endpoint(endpoint)


_LOCAL_NETS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "::1/128",                                # loopback
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",          # RFC 1918
    "fc00::/7",                                               # IPv6 unique local
    "169.254.0.0/16", "fe80::/10",                            # link-local
))


def provider_class(provider_or_model: str, endpoint: str = "") -> str:
    """``anthropic``, ``local`` or ``outside`` for a scan provider name (``anthropic``, ``ollama``,
    ``openai-compatible``, ``xai``…) or a model id (``anthropic/claude-…``, ``ollama/…``, ``xai/grok-…``).
    The host decides, not the model's maker (``vertex_ai/claude-…`` is ``outside``); an unrecognised name or
    ``<prefix>/`` is ``outside``."""
    name = (provider_or_model or "").strip().lower()
    if name == ANTHROPIC or provider_of(name) == ANTHROPIC:
        return ANTHROPIC
    if name in (LOCAL, "local-hash", "ollama", "ollama_chat") or provider_of(name) == LOCAL:
        return OUTSIDE if endpoint and _public_ollama_endpoint(endpoint) else LOCAL
    if name == "openai-compatible" and endpoint and _local_endpoint(endpoint):
        return LOCAL
    return OUTSIDE


def _enabled_repos(config: str | Path | None) -> dict[str, bool]:
    """``{repo: allow_outside_models}`` for every enabled repo; empty when the config can't be read."""
    from auditor.config import load_ecosystem_config

    try:
        return {r.name: r.allow_outside_models for r in load_ecosystem_config(config).repos}
    except (OSError, ValueError, KeyError) as exc:  # no config: nobody has opted in
        logger.warning("repo config unreadable, so no repo counts as opted in to outside models: %s", exc)
        return {}


def opted_in(repo: str, *, config: str | Path | None = None) -> bool:
    """Whether *repo* set ``allow_outside_models: true``. An unknown or empty name hasn't."""
    return bool(repo) and _enabled_repos(config).get(repo, False)


def refusal(repos: Iterable[str] | str | None, provider_or_model: str, *, endpoint: str = "",
            config: str | Path | None = None) -> str | None:
    """Why *provider_or_model* may not see *repos*, or None. ``repos`` None (or empty) is a suite call."""
    if provider_class(provider_or_model, endpoint) != OUTSIDE:
        return None
    flags = _enabled_repos(config)
    names = [n for n in ([repos] if isinstance(repos, str) else list(repos or ())) if n]  # "" names no repo
    suite = not names
    if suite:
        names = list(flags)
        if not names:
            return f"{provider_or_model} is an outside model and no repo config could be read"
    blocked = sorted({n or "(unnamed repo)" for n in names if not flags.get(n, False)})
    if not blocked:
        if _public_only(provider_or_model, endpoint) and (hidden := sorted(n for n in names if not public(n))):
            return (f"{provider_or_model} sees public repos only, and {', '.join(hidden[:5])}"
                    f"{f' and {len(hidden) - 5} more' if len(hidden) > 5 else ''} "
                    f"{'is' if len(hidden) == 1 else 'are'} not public on GitHub")
        return None
    shown = ", ".join(blocked[:5]) + (f" and {len(blocked) - 5} more" if len(blocked) > 5 else "")
    scope = "a suite call with no single repo involves every repo, and " if suite else ""
    return (f"{provider_or_model} is not an Anthropic or local model; {scope}{shown} "
            f"{'has' if len(blocked) == 1 else 'have'} not opted in ({OPT_IN_KEY}: true in config/ecosystem.yaml)")


def check(repos: Iterable[str] | str | None, provider_or_model: str, *, endpoint: str = "",
          config: str | Path | None = None) -> None:
    """Raise ``OutsideModelRefused`` when ``refusal`` gives a reason."""
    why = refusal(repos, provider_or_model, endpoint=endpoint, config=config)
    if why:
        raise OutsideModelRefused(why)
