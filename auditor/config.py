from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
from typing import Any

import yaml

from auditor import yamlio
from auditor.env_loader import load_env_file
from auditor.fsutil import host_path
from auditor.profile import config_path

load_env_file()


@dataclass(slots=True)
class RepoConfig:
    name: str
    path: str
    branch: str = ""  # empty → auto-detect (dev → main → master)
    enabled: bool = True
    access_token_env: str = ""
    provider: str = "local"
    local_cache_path: str = ""
    # Optional directory inside the repo root to scan (local path or post-clone). Empty = whole repo.
    subpath: str = ""
    # Globs, relative to the repo root, of files that are not product code: test samples a scanner must not
    # report (argus-ci's suite-rules fixtures). No scan pass, model or static, reads or reports them.
    exclude: tuple[str, ...] = ()
    # Whether a non-Anthropic, non-local model (OpenAI, xAI, Gemini) may see this repo's code or findings.
    # Off unless the repo's owner sets it. auditor/model_scope.py refuses an outside model for every repo
    # that hasn't, and for a suite-level call unless every enabled repo has.
    allow_outside_models: bool = False


@dataclass(slots=True)
class EcosystemConfig:
    repos: list[RepoConfig]
    output_dir: str = "reports"
    embedding_index_path: str = "index/code_embeddings.faiss"
    architecture_memory_path: str = "memory/architecture_memory.md"
    auth_mode: bool = False
    auth_code_env: str = "AI_AUDIT_AUTH_CODE"
    log_level: str = "INFO"
    log_file_path: str = ""
    # Isolated Qdrant collection for audit knowledge — separate from the chat RAG.
    rag_collection: str = "audit_docs"
    rag_ingest_url: str = "http://127.0.0.1:9050/ingest"


@dataclass(slots=True)
class ModelProviderConfig:
    provider: str
    model: str
    endpoint: str
    timeout_s: int = 300      # inference timeout; large local models need time
    healthcheck_timeout_s: int = 10  # fast probe — connection refused or model-not-found, not a full generate
    api_key_env: str = ""
    temperature: float = 0.1


@dataclass(slots=True)
class EmbedderProviderConfig:
    provider: str
    model: str
    dim: int = 64
    endpoint: str = ""
    api_key_env: str = ""


# What loading a config file raises when it is unreadable (OSError), not YAML (YAMLError), wrongly shaped or without
# a usable entry (ValueError, a missing key): the errors a caller that can go without the config catches. Anything
# else is a bug.
CONFIG_ERRORS: tuple[type[Exception], ...] = (OSError, ValueError, KeyError, yaml.YAMLError)


def _read_yaml(path: str | Path) -> dict[str, Any]:
    target = Path(path)
    if not target.exists():
        return {}
    with target.open("r", encoding="utf-8") as f:
        return yamlio.safe_load(f) or {}


def _bool_env(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_or(name: str, default: Any) -> str:
    """The environment variable *name*, or *default* when it is unset or blank: a line left empty in ``.env`` means
    "not set", never the current directory, no URL or no collection."""
    return (os.getenv(name) or "").strip() or str(default)


_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def _yaml_bool(value: Any, key: str, default: bool) -> bool:
    """A YAML flag. ``bool("false")`` is True, so a quoted ``"false"`` must be parsed, not coerced;
    anything that isn't a recognisable boolean is a config error rather than a guess."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in _TRUE | _FALSE:
        return value.strip().lower() in _TRUE
    raise ValueError(f"config: {key} must be a boolean, got {value!r}")


def _opt(raw: dict[str, Any], key: str, default: Any) -> Any:
    """``raw[key]``, or *default* when it is missing or a bare ``key:`` (which YAML reads as None)."""
    v = raw.get(key)
    return default if v is None else v


def _str_list(value: Any, key: str) -> tuple[str, ...]:
    """A YAML list of strings; a bare key or a missing one is empty, anything else a config error."""
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError(f"config: {key} must be a list of non-empty strings, got {value!r}")
    return tuple(v.strip() for v in value)


def load_ecosystem_config(path: str | Path | None = None) -> EcosystemConfig:
    """The repo set: ``config/ecosystem.yaml``, or the active profile's (``auditor.profile.config_path``)."""
    path = path or config_path("ecosystem.yaml")
    raw = _read_yaml(path)
    # A wrongly shaped file is a config error (ValueError), never a TypeError or AttributeError from the reads
    # below: callers that can go without the config catch CONFIG_ERRORS, which a code bug must not match.
    if not isinstance(raw, dict):
        raise ValueError(f"{path} must be a mapping at the top level, got {type(raw).__name__}")
    items = raw.get("repos") or []  # a bare `repos:` is None
    if not isinstance(items, list):
        raise ValueError(f"{path}: repos must be a list, got {type(items).__name__}")
    for item in items:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str)
            or not item["name"].strip()
            or not isinstance(item.get("path"), str)
            or not item["path"].strip()
        ):
            raise ValueError(f"{path}: each entry in repos[] must be a mapping with a name and path, got {item!r}"[:300])
    repos = [
        RepoConfig(
            name=item["name"],
            path=host_path(item["path"]),
            branch=_opt(item, "branch", ""),
            enabled=_yaml_bool(item.get("enabled"), f"repos[{item.get('name')}].enabled", True),
            access_token_env=_opt(item, "access_token_env", ""),
            provider=_opt(item, "provider", "local"),
            local_cache_path=_opt(item, "local_cache_path", ""),
            subpath=str(item.get("subpath", "") or ""),
            exclude=_str_list(item.get("exclude"), f"repos[{item.get('name')}].exclude"),
            allow_outside_models=_yaml_bool(item.get("allow_outside_models"),
                                            f"repos[{item.get('name')}].allow_outside_models", False),
        )
        for item in items
    ]
    enabled = [r for r in repos if r.enabled]
    if not enabled:
        raise ValueError(f"{path} must define at least one enabled repository in repos[].")
    return EcosystemConfig(
        repos=enabled,
        output_dir=_env_or("AI_AUDIT_OUTPUT_DIR", _opt(raw, "output_dir", "reports")),
        embedding_index_path=_env_or("AI_AUDIT_EMBEDDING_INDEX_PATH",
                                     _opt(raw, "embedding_index_path", "index/code_embeddings.faiss")),
        architecture_memory_path=_env_or("AI_AUDIT_ARCH_MEMORY_PATH",
                                         _opt(raw, "architecture_memory_path", "memory/architecture_memory.md")),
        # Off unless configured, by design: the API's mutating endpoints are gated by
        # AI_AUDIT_API_TOKEN (``_require_mutating_auth``) and the CLI/timers run locally on the host.
        auth_mode=_bool_env("AI_AUDIT_AUTH_MODE", _yaml_bool(raw.get("auth_mode"), "auth_mode", False)),
        auth_code_env=_env_or("AI_AUDIT_AUTH_CODE_ENV", _opt(raw, "auth_code_env", "AI_AUDIT_AUTH_CODE")),
        log_level=_env_or("AI_AUDIT_LOG_LEVEL", _opt(raw, "log_level", "INFO")).upper(),
        # Blank here is a choice (no log file), so it does override the YAML.
        log_file_path=str(os.getenv("AI_AUDIT_LOG_FILE_PATH", _opt(raw, "log_file_path", ""))),
        rag_collection=_env_or("AI_AUDIT_RAG_COLLECTION", _opt(raw, "rag_collection", "audit_docs")),
        rag_ingest_url=_env_or("AI_AUDIT_RAG_INGEST_URL", _opt(raw, "rag_ingest_url", "http://127.0.0.1:9050/ingest")),
    )


def approved_rules_path() -> str:
    """Where approved rules (``use_<library>`` from extraction approvals) go: a file outside git,
    merged into the rules on load. Docker mounts ``rules/`` so the API can write it."""
    return os.getenv("AI_AUDIT_ARCH_RULES_PATH", "").strip() or "rules/architecture_rules.json"


def approved_rules(path: str | Path | None = None) -> list[dict[str, Any]]:
    """The approved rules (JSON or YAML; a missing file is none)."""
    raw = _read_yaml(path or approved_rules_path())
    rules = raw.get("rules") if isinstance(raw, dict) else None
    if rules is None:
        return []
    if not isinstance(rules, list):
        raise ValueError(f"{path or approved_rules_path()}: 'rules' must be a list")
    kept = []
    for r in rules:
        if not isinstance(r, dict):
            logging.getLogger(__name__).warning("%s: ignoring an approved rule that is not a mapping, so it checks "
                                                "nothing: %.200r", path or approved_rules_path(), r)
            continue
        if "forbid" not in r and any(k in r for k in ("required_imports", "forbidden_patterns")):
            # what the old approve-extraction wrote: never evaluated, so it checked nothing
            logging.getLogger(__name__).warning(
                "%s: ignoring %r, an old extraction approval that checks nothing; re-approve the candidate "
                "on /ui/architecture", path or approved_rules_path(), r.get("name"))
            continue
        kept.append(r)
    return kept


def load_architecture_rules(path: str | Path | None = None, *,
                            approved: str | Path | None = None,
                            repos: set[str] | None = None) -> dict[str, Any]:
    """The rules file plus the approved rules (``approved_rules_path``) it doesn't already name.

    Validated on load (``ecosystem.arch_contracts.validate``): a role or repo that doesn't resolve,
    or a rule that could match nothing, raises ValueError. *repos* is the set of known repo names,
    by default every repo in ``config/ecosystem.yaml`` and ``config/repo_mirrors.yaml``."""
    path = path or config_path("architecture_rules.yaml")
    raw = _read_yaml(path)
    if not isinstance(raw, dict):
        raise ValueError("architecture_rules.yaml must be a mapping with rules as a list")
    rules = raw.get("rules", [])
    if not isinstance(rules, list):
        raise ValueError("architecture_rules.yaml must contain rules as a list")
    extra_path = Path(approved or approved_rules_path())
    if extra_path.resolve() != Path(path).resolve():
        names = {r.get("name") for r in rules if isinstance(r, dict)}
        rules = [*rules, *(r for r in approved_rules(extra_path) if r.get("name") not in names)]
    domain_ownership = raw.get("domain_ownership", [])
    if not isinstance(domain_ownership, list):
        raise ValueError("architecture_rules.yaml domain_ownership must be a list")
    service_roles = raw.get("service_roles", [])
    call_graph_rules = raw.get("call_graph_rules", {})
    data = {
        "rules": rules,
        "domain_ownership": domain_ownership,
        "service_roles": service_roles,
        "call_graph_rules": call_graph_rules,
    }
    from ecosystem import arch_contracts

    arch_contracts.validate(data, repos if repos is not None else arch_contracts.known_repos())
    return data


def _select_provider(raw: dict[str, Any], provider: str, default_provider: str, kind: str) -> dict[str, Any]:
    """Return the ``providers`` block for ``provider``.

    Only the built-in default provider may run without a block (it gets hardcoded defaults); any
    other name with no block is a typo or a missing config, so it raises rather than pairing the
    requested provider name with another provider's model and endpoint.
    """
    providers = raw.get("providers") or {}
    if not isinstance(providers, dict):
        raise ValueError(f"{kind} config: providers must be a mapping, got {type(providers).__name__}")
    selected = providers.get(provider) or {}
    if not isinstance(selected, dict):
        raise ValueError(f"{kind} config: providers.{provider} must be a mapping")
    if not selected and provider != default_provider:
        known = ", ".join(sorted(str(k) for k in providers)) or "none"
        raise ValueError(
            f"{kind} provider {provider!r} has no block under providers (known: {known}); "
            f"fix the provider name or add its config"
        )
    return selected


_OLLAMA_ROUTES = ("/api/generate", "/api/chat")


def _endpoint_for(provider: str, selected: dict[str, Any]) -> str:
    """The provider's endpoint: ``AI_AUDIT_LLM_ENDPOINT`` when it is one this provider speaks, else the provider
    block's own. An Ollama route (``…/api/generate``) left in the override after the provider moved to a hosted
    API is ignored, loudly: the Anthropic SDK took it as its base URL and posted to
    ``…/api/generate/v1/messages``, so every Haiku call 404'd and every merge refresh in all 28 repos went
    unaudited from the provider switch (2026-12-03) until this check (2026-12-05)."""
    ollama = provider.startswith("ollama")
    default = str(selected.get("endpoint") or ("http://localhost:11434/api/generate" if ollama else ""))
    if not ollama and default.rstrip("/").endswith(_OLLAMA_ROUTES):
        # The block itself names an Ollama route for a hosted provider: "" leaves the SDK its own default.
        logging.getLogger(__name__).warning("the %s provider block's endpoint is an Ollama route (%s): ignoring it",
                                            provider, default)
        default = ""
    override = os.getenv("AI_AUDIT_LLM_ENDPOINT", "").strip()
    if not override:
        return default
    is_ollama_route = override.rstrip("/").endswith(_OLLAMA_ROUTES)
    if is_ollama_route and not ollama:
        logging.getLogger(__name__).warning("AI_AUDIT_LLM_ENDPOINT is an Ollama route (%s) but the provider is %s: ignoring it and using "
                       "%s. Unset it, or set it to this provider's endpoint.", override, provider,
                       default or "the provider's default")
        return default
    return override


def load_model_provider_config(path: str | Path | None = None) -> ModelProviderConfig:
    raw = _read_yaml(path or config_path("generator.yaml"))
    provider = str(os.getenv("AI_AUDIT_LLM_PROVIDER", raw.get("provider", "ollama"))).lower()
    selected = _select_provider(raw, provider, "ollama", "LLM")
    return ModelProviderConfig(
        provider=provider,
        model=str(os.getenv("AI_AUDIT_LLM_MODEL", selected.get("model", "deepseek-coder-33b"))),
        endpoint=_endpoint_for(provider, selected),
        timeout_s=int(os.getenv("AI_AUDIT_LLM_TIMEOUT_S", str(selected.get("timeout_s", 90)))),
        api_key_env=str(os.getenv("AI_AUDIT_LLM_API_KEY_ENV", selected.get("api_key_env", ""))),
        temperature=float(os.getenv("AI_AUDIT_LLM_TEMPERATURE", str(selected.get("temperature", 0.1)))),
    )


def load_embedder_provider_config(path: str | Path | None = None) -> EmbedderProviderConfig:
    raw = _read_yaml(path or config_path("embedder.yaml"))
    provider = str(os.getenv("AI_AUDIT_EMBEDDER_PROVIDER", raw.get("provider", "local-hash"))).lower()
    selected = _select_provider(raw, provider, "local-hash", "embedder")
    if not selected:
        selected = {"model": "local-hash"}
    return EmbedderProviderConfig(
        provider=provider,
        model=str(os.getenv("AI_AUDIT_EMBEDDER_MODEL", selected.get("model", "nomic-embed-code"))),
        dim=int(os.getenv("AI_AUDIT_EMBEDDER_DIM", str(selected.get("dim", 64)))),
        endpoint=str(os.getenv("AI_AUDIT_EMBEDDER_ENDPOINT", selected.get("endpoint", ""))),
        api_key_env=str(os.getenv("AI_AUDIT_EMBEDDER_API_KEY_ENV", selected.get("api_key_env", ""))),
    )


def get_secret_from_env(env_name: str) -> str:
    """The secret in *env_name*; a provider's shared key name reads the auditor's own key first
    (``providers.key_for_env``)."""
    if not env_name:
        return ""
    from auditor.providers import key_for_env

    return key_for_env(env_name)
