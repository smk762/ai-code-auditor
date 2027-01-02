"""Outside models (OpenAI, xAI, Gemini) see a repo's code or findings only when that repo opted in with
``allow_outside_models: true``; Anthropic and local models always may. Checked at every entry point: the scan
client, the conductor, the outside-model judge and the remote embedder. Never calls a model."""
from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

import auditor.config as config_mod
import conductor.llm as cl
from auditor.config import (
    EmbedderProviderConfig,
    ModelProviderConfig,
    load_ecosystem_config,
)
from auditor.contracts import CodeUnit
from auditor.llm_client import LLMClient
from auditor.public_scope import PublicScope
from conductor import workers
from conductor.missions import WorkerTask
from semantic.embedding_index import EmbeddingIndex

# Skipped, not a collection error, on a tree without the guard: one uncollectable file stops the whole run there.
model_scope = pytest.importorskip("auditor.model_scope")
OutsideModelRefused = model_scope.OutsideModelRefused

OPEN, CLOSED = "argus-shared", "argus-private"
OUTSIDE_SCAN = [("openai", "https://api.openai.com/v1/chat/completions"),
                ("xai", "https://api.x.ai/v1/chat/completions"),
                ("openai-compatible", "https://api.openai.com/v1/chat/completions")]


def _write_config(tmp_path: Path, flags: dict[str, Any]) -> Path:
    lines = ["repos:"]
    for name, flag in flags.items():
        lines += [f"  - name: {name}", f"    path: {tmp_path / name}"]
        if flag is not None:
            lines.append(f"    allow_outside_models: {flag}")
    p = tmp_path / "ecosystem.yaml"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


@pytest.fixture
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The repo config every entry point reads: OPEN opted in, CLOSED not. Returns a setter for other sets."""
    def use(flags: dict[str, Any]) -> Path:
        p = _write_config(tmp_path, flags)
        monkeypatch.setattr(config_mod, "config_path", lambda name, *a, **kw: p)
        return p

    use({OPEN: "true", CLOSED: None})
    return use


def _unit(repo: str) -> CodeUnit:
    return CodeUnit(id=f"{repo}:u", repo=repo, file_path="a.py", symbol="f", kind="function",
                    language="python", start_line=1, end_line=2, raw_text="def f():\n    return 1\n")


def _scan_client(provider: str, endpoint: str, monkeypatch: pytest.MonkeyPatch) -> tuple[LLMClient, list]:
    c = LLMClient(provider_config=ModelProviderConfig(provider=provider, model="m", endpoint=endpoint))
    sent: list[Any] = []
    monkeypatch.setattr(c, "_do_generate", lambda payload, headers: sent.append(payload) or "[]")
    monkeypatch.setattr(c, "_anthropic_generate", lambda prompt: sent.append(prompt) or "[]")
    return c, sent


# ── the rule ──────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name,endpoint,cls", [
    ("anthropic", "", "anthropic"), ("claude-haiku-5-5", "", "anthropic"),
    ("anthropic/claude-opus-5-5", "", "anthropic"),
    ("ollama", "http://gpu-node:11434/api/generate", "local"), ("ollama/qwen2.5-coder:32b", "", "local"),
    ("local-hash", "", "local"),
    ("openai-compatible", "http://localhost:8000/v1/chat/completions", "local"),
    ("openai-compatible", "http://127.0.0.1:8000/v1", "local"),
    ("openai-compatible", "http://192.168.1.20:8000/v1", "local"),
    ("openai-compatible", "::1", "local"),
    ("openai-compatible", "fe80::1", "local"),
    ("openai-compatible", "[::1]:8000", "local"),
    ("openai-compatible", "https://api.openai.com/v1/chat/completions", "outside"),
    ("openai-compatible", "http://gpu-node:8000/v1", "outside"),  # a hostname could be anywhere
    ("openai-compatible", "", "outside"),
    ("openai", "", "outside"), ("xai", "", "outside"), ("openai/gpt-4o", "", "outside"),
    ("xai/grok-4.7", "", "outside"), ("gemini/gemini-3.8-flash", "", "outside"), ("mystery", "", "outside"),
])
def test_anthropic_and_local_are_never_outside(name: str, endpoint: str, cls: str) -> None:
    assert model_scope.provider_class(name, endpoint) == cls


def test_the_flag_is_off_by_default_and_parsed_as_a_boolean(tmp_path: Path) -> None:
    cfg = load_ecosystem_config(_write_config(tmp_path, {"a": None, "b": "true", "c": '"yes"', "d": "false"}))
    assert {r.name: r.allow_outside_models for r in cfg.repos} == {"a": False, "b": True, "c": True, "d": False}
    with pytest.raises(ValueError, match="allow_outside_models must be a boolean"):
        load_ecosystem_config(_write_config(tmp_path, {"a": "maybe"}))


def test_an_outside_model_needs_every_repo_it_sees_to_opt_in(repos) -> None:
    assert model_scope.refusal(OPEN, "xai/grok-4.7") is None
    assert model_scope.refusal([OPEN, OPEN], "openai") is None
    why = model_scope.refusal(CLOSED, "openai")
    assert why and CLOSED in why and "allow_outside_models" in why
    assert model_scope.refusal([OPEN, CLOSED], "openai")       # one closed repo is enough
    assert model_scope.refusal("argus-unknown", "openai")      # not in the config: not opted in
    assert model_scope.refusal("", "openai")                   # nor an empty name
    with pytest.raises(OutsideModelRefused):
        model_scope.check(CLOSED, "gemini/gemini-3.8-flash")


HOSTED_CLAUDE = ["vertex_ai/claude-opus-5-5", "bedrock/us.anthropic.claude-opus-5-5-v1:0",
                 "openrouter/anthropic/claude-opus-5-5", "azure_ai/claude-opus-5-5", "somehost/claude-opus-5-5"]


@pytest.mark.parametrize("model", HOSTED_CLAUDE)
def test_a_claude_model_hosted_outside_anthropic_is_an_outside_model(repos, visibility, model: str) -> None:
    """#571: who hosts the call decides, not who made the model; an unknown host is outside too."""
    visibility[0][OPEN] = "public"  # OpenRouter's public-only rule passes OPEN
    assert model_scope.provider_class(model) == "outside"
    with pytest.raises(OutsideModelRefused):
        model_scope.check(CLOSED, model)
    with pytest.raises(OutsideModelRefused):
        model_scope.check(None, model)                 # a suite call involves CLOSED too
    model_scope.check(OPEN, model)                     # a repo that opted in to outside models may send it


def test_a_suite_call_is_allowed_only_when_every_repo_opted_in(repos) -> None:
    assert "suite call" in (model_scope.refusal(None, "openai") or "")
    assert model_scope.refusal([], "openai")
    repos({OPEN: "true", "argus-other": "true"})
    assert model_scope.refusal(None, "openai") is None


def test_an_empty_repo_name_is_a_suite_call_like_none(repos) -> None:
    """An empty string names no repo: it is a suite call, not a refusal for "(unnamed repo)"."""
    assert "suite call" in (model_scope.refusal("", "openai") or "")
    assert model_scope.refusal("", "openai")
    repos({OPEN: "true", "argus-other": "true"})
    assert model_scope.refusal("", "openai") is None
    assert model_scope.refusal([""], "openai") is None


def test_anthropic_and_local_are_always_allowed(repos) -> None:
    for model in ("anthropic", "claude-opus-5-5", "ollama", "ollama/qwen"):
        for scope in (CLOSED, "argus-unknown", "", None, [OPEN, CLOSED]):
            assert model_scope.refusal(scope, model) is None


def test_no_repo_config_refuses_every_outside_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_mod, "config_path", lambda name, *a, **kw: tmp_path / "missing.yaml")
    assert model_scope.refusal(None, "openai") and model_scope.refusal(OPEN, "openai")
    assert model_scope.refusal(None, "anthropic") is None


# ── the scan client (auditor/llm_client.py) ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("provider,endpoint", OUTSIDE_SCAN)
def test_the_scan_refuses_an_outside_provider_for_a_repo_that_did_not_opt_in(
        repos, monkeypatch: pytest.MonkeyPatch, provider: str, endpoint: str) -> None:
    c, sent = _scan_client(provider, endpoint, monkeypatch)
    with pytest.raises(OutsideModelRefused, match=CLOSED):
        c.analyze_code(_unit(CLOSED))
    with pytest.raises(OutsideModelRefused):
        c.generate("a patch", repo=None)  # a suite call (equivalence with no repo): CLOSED is in the set
    assert sent == []
    assert c.analyze_code(_unit(OPEN)) == [] and len(sent) == 1  # an opted-in repo is sent


@pytest.mark.parametrize("provider,endpoint", [("anthropic", ""), ("ollama", "http://gpu-node:11434/api/generate"),
                                               ("openai-compatible", "http://127.0.0.1:8000/v1/chat/completions")])
def test_the_scan_always_sends_to_anthropic_and_local(repos, monkeypatch: pytest.MonkeyPatch,
                                                       provider: str, endpoint: str) -> None:
    c, sent = _scan_client(provider, endpoint, monkeypatch)
    c.analyze_code(_unit(CLOSED))
    c.generate("x")
    assert len(sent) == 2


def test_an_equivalence_check_carries_its_repo(repos, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import equivalence

    c, sent = _scan_client("openai", "https://api.openai.com/v1/chat/completions", monkeypatch)
    assert equivalence.classify_patch("diff --git a/a b/a\n+x\n", c, repo=OPEN)["ok"] is True
    refused = equivalence.classify_patch("diff --git a/a b/a\n+x\n", c, repo=CLOSED)
    assert refused["ok"] is False and CLOSED in refused["error"] and len(sent) == 1


# ── the conductor (conductor/llm.py) ──────────────────────────────────────────────────────────────────

def _litellm(monkeypatch: pytest.MonkeyPatch, main: str) -> list[str]:
    calls: list[str] = []

    def completion(**kw: Any) -> Any:
        calls.append(kw["model"])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="{}"))],
                               usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1))

    mod = ModuleType("litellm")
    mod.completion = completion
    monkeypatch.setitem(sys.modules, "litellm", mod)
    monkeypatch.setattr(cl, "load_conductor_models", lambda: cl.ConductorModels(
        conductor=main, workers=main, pr_review=main, fallbacks=[]))
    monkeypatch.setattr(cl, "get_ledger", lambda: SimpleNamespace(check=lambda *a: None,
                                                                record_usage_or_refuse=lambda *a, **k: 0.0))
    return calls


@pytest.mark.parametrize("main", ["openai/gpt-x", "xai/grok-x", "gemini/gemini-3.8-flash"])
def test_the_conductor_refuses_an_outside_main_model_for_a_repo_that_did_not_opt_in(
        repos, monkeypatch: pytest.MonkeyPatch, main: str) -> None:
    calls = _litellm(monkeypatch, main)
    msgs = [{"role": "user", "content": "code"}]
    for scope in (CLOSED, None):  # None: no repo named, so every repo is involved
        with pytest.raises(OutsideModelRefused):
            cl.completion(msgs, repo=scope)
    assert calls == []
    cl.completion(msgs, repo=OPEN)
    assert calls == [main]


@pytest.mark.parametrize("main", ["anthropic/claude-opus-5-5", "ollama/qwen"])
def test_the_conductor_always_sends_to_anthropic_and_local(repos, monkeypatch: pytest.MonkeyPatch, main: str) -> None:
    calls = _litellm(monkeypatch, main)
    cl.completion([{"role": "user", "content": "code"}], repo=CLOSED)
    cl.completion([{"role": "user", "content": "code"}])
    assert calls == [main, main]


def test_a_worker_names_its_repo_so_an_outside_model_is_refused_there(repos, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _litellm(monkeypatch, "xai/grok-x")
    task = WorkerTask(id="t1", mission="bughunt", title="t", repo=CLOSED, repo_path="/nowhere", prompt="p")
    res = workers.run_worker(task, model="xai/grok-x", tool_loop=False)
    assert res.status == "FAILED" and CLOSED in res.summary and calls == []


# ── the outside-model judge (auditor/outside_models.py) and the remote embedder ───────────────────────

def test_the_outside_judge_refuses_a_public_repo_that_did_not_opt_in(repos) -> None:
    scope = PublicScope(visibility=lambda r: "public", denylist=["gandalf-box"], repos=[OPEN, CLOSED])
    assert scope.refusal(OPEN, "a plain finding") is None
    assert scope.refusal(CLOSED, "a plain finding") == "repo not opted in"
    assert scope.refusal("argus-unknown", "a plain finding") == "repo not opted in"


def test_a_remote_embedder_refuses_code_from_a_repo_that_did_not_opt_in(
        repos, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def idx(endpoint: str) -> tuple[EmbeddingIndex, list[str]]:
        cfg = EmbedderProviderConfig(provider="openai-compatible", model="m", dim=4, endpoint=endpoint)
        i = EmbeddingIndex(path=str(tmp_path / f"{len(endpoint)}.faiss"), provider_config=cfg)
        sent: list[str] = []
        monkeypatch.setattr(i, "_remote_openai_embedding", lambda text: sent.append(text) or [1.0, 0, 0, 0])
        return i, sent

    remote, sent = idx("https://api.openai.com/v1/embeddings")
    with pytest.raises(OutsideModelRefused, match=CLOSED):
        remote.rebuild([_unit(OPEN), _unit(CLOSED)])
    assert sent == []
    remote.rebuild([_unit(OPEN)])
    assert len(sent) == 1
    local, sent = idx("http://127.0.0.1:8000/v1/embeddings")
    local.rebuild([_unit(CLOSED)])
    assert len(sent) == 1


def test_a_remote_embedder_refuses_a_query_once_an_indexed_repo_opts_out(
        repos, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-0bbcd898eb: search embedded the query remotely with no opt-in check, so a repo
    that opted out after the build still had queries about it (code pasted in, say) sent out."""
    cfg = EmbedderProviderConfig(provider="openai-compatible", model="m", dim=4,
                                 endpoint="https://api.openai.com/v1/embeddings")
    index = EmbeddingIndex(path=str(tmp_path / "idx.faiss"), provider_config=cfg)
    sent: list[str] = []
    monkeypatch.setattr(index, "_remote_openai_embedding", lambda text: sent.append(text) or [1.0, 0, 0, 0])
    index.rebuild([_unit(OPEN)])
    assert index.search("where is the token checked?", top_k=1)
    assert len(sent) == 2
    repos({OPEN: None, CLOSED: None})  # OPEN opts out
    with pytest.raises(OutsideModelRefused, match=OPEN):
        index.search("def check(token): ...", top_k=1)
    assert len(sent) == 2


@pytest.mark.parametrize("endpoint,cls", [
    ("http://0.0.0.0:11434", "local"),                       # unspecified bind address (counted as local before)
    ("http://[::]:11434/v1", "local"),                       # IPv6 unspecified, the same bind address
    ("http://[::ffff:0.0.0.0]:11434/v1", "local"),           # IPv4-mapped unspecified
    ("http://0.1.2.3:11434/v1", "outside"),                  # rest of 0.0.0.0/8, not the bind address
    ("http://[::ffff:8.8.8.8]:11434/v1", "outside"),          # IPv4-mapped public host
    ("http://[2001:0:4136:e378:8000:63bf:3fff:fdd2]/v1", "outside"),  # Teredo
    ("http://[2002:808:808::1]/v1", "outside"),               # 6to4
    ("http://192.0.2.1:8000/v1", "outside"),                  # documentation range, not this network
    ("http://[::ffff:127.0.0.1]:8000/v1", "local"),           # IPv4-mapped loopback
    ("http://[fd00::5]:8000/v1", "local"), ("http://[::1]:8000/v1", "local"), ("http://10.1.2.3/v1", "local"),
])
def test_only_loopback_private_and_link_local_literals_are_local(endpoint: str, cls: str) -> None:
    """pack-ai-code-auditor-680349ccde: ``is_private`` also covers addresses that reach public hosts."""
    assert model_scope.provider_class("openai-compatible", endpoint) == cls


@pytest.mark.parametrize("model", ["ollamahost/claude-opus-5-5", "ollama-cloud/qwen", "ollamax"])
def test_a_name_that_only_starts_like_ollama_is_not_local(model: str) -> None:
    assert model_scope.provider_class(model) == model_scope.OUTSIDE


@pytest.mark.parametrize("name,endpoint,cls", [
    ("ollama", "https://ollama.com/api/chat", "outside"), ("ollama_chat", "https://api.ollama.com", "outside"),
    ("ollama/qwen", "http://8.8.8.8:11434", "outside"), ("ollama", "http://[2001:4860::8888]:11434", "outside"),
    ("ollama", "http://gpu-node:11434/api/generate", "local"), ("ollama", "http://127.0.0.1:11434", "local"),
    ("ollama", "http://10.0.0.7:11434", "local"), ("ollama", "", "local"),
    # the same places, spelled another way
    ("ollama", "https://ollama.com./api/chat", "outside"), ("ollama", "https://api.ollama.com.", "outside"),
    ("ollama", "http://134744072:11434", "outside"), ("ollama", "http://0x8.8.8.8:11434", "outside"),
    ("ollama", "http://2130706433:11434", "local"), ("ollama", "http://gpu-node.:11434", "local"),
    # a backslash: the HTTP clients don't agree on the host
    ("ollama", "http://api.example\\@127.0.0.1:11434", "outside"),
    ("openai-compatible", "http://api.example\\@127.0.0.1:11434/v1", "outside"),
])
def test_ollama_on_a_public_address_or_ollamas_cloud_is_outside(name: str, endpoint: str, cls: str) -> None:
    """pack-ai-code-auditor-b30e23a497: lease-node hostnames stay local; a public IP literal or Ollama's own
    hosted API is off the operator's network."""
    assert model_scope.provider_class(name, endpoint) == cls


def test_a_private_endpoint_must_name_its_host_clearly() -> None:
    assert model_scope.private_endpoint("http://127.0.0.1:11434") and model_scope.private_endpoint("http://localhost.:1")
    assert not model_scope.private_endpoint("http://api.example\\@127.0.0.1:11434")


@pytest.fixture
def visibility(monkeypatch: pytest.MonkeyPatch):
    """GitHub's answer per repo for a public-only provider (model_scope.PUBLIC_ONLY); a repo not given fails."""
    seen: dict[str, str | None] = {}
    asked: list[str] = []

    def lookup(repo: str) -> str | None:
        asked.append(repo)
        return seen.get(repo)

    monkeypatch.setattr(model_scope, "_VISIBILITY", {})
    monkeypatch.setattr(model_scope, "_github_visibility", lookup)
    return seen, asked


def test_openrouter_sees_only_public_repos_that_opted_in(repos, visibility) -> None:
    """OpenRouter hands the call to a host it picks: an opted-in private repo, or one GitHub didn't answer for, is
    refused; the opt-in still binds a public repo, and other outside providers don't ask GitHub at all."""
    seen, asked = visibility
    repos({OPEN: "true", "argus-secret": "true", CLOSED: None})
    model = "openrouter/particle-ai/particle-1"
    seen.update({OPEN: "public", "argus-secret": "private", CLOSED: "public"})
    assert model_scope.refusal(OPEN, model) is None
    why = model_scope.refusal("argus-secret", model)
    assert why and "public repos only" in why and "argus-secret" in why
    assert "allow_outside_models" in (model_scope.refusal(CLOSED, model) or "")    # public, but not opted in
    assert model_scope.refusal(None, model)                                         # a suite call involves the private one
    assert model_scope.refusal("argus-secret", "xai/grok-4.7") is None             # Grok: the opt-in is enough
    with pytest.raises(OutsideModelRefused):
        model_scope.check([OPEN, "argus-secret"], model)
    asked.clear()
    model_scope.refusal(OPEN, model)
    assert asked == []                                                              # a definite answer is kept


@pytest.mark.parametrize(("name", "endpoint"), [
    ("openai-compatible", "https://openrouter.ai/api/v1"), ("openai-compatible", "openrouter.ai/api/v1"),
    ("openrouter", ""), ("OpenRouter/openai/gpt-5.6-luna", "")])
def test_an_openai_compatible_endpoint_on_openrouter_sees_only_public_repos(repos, visibility, name, endpoint) -> None:
    """The scan client and the embedder name a provider and an endpoint, not a model id: same host, same rule."""
    seen, asked = visibility
    repos({OPEN: "true", "argus-secret": "true"})
    seen.update({OPEN: "public", "argus-secret": "private"})
    assert model_scope.refusal(OPEN, name, endpoint=endpoint) is None
    assert "public repos only" in (model_scope.refusal("argus-secret", name, endpoint=endpoint) or "")
    asked.clear()
    assert model_scope.refusal("argus-secret", "openai-compatible", endpoint="https://api.openai.com/v1") is None
    assert asked == []


def test_a_failed_visibility_lookup_refuses_and_is_asked_again(repos, visibility) -> None:
    seen, asked = visibility
    model = "openrouter/openai/gpt-5.6-luna"
    assert model_scope.refusal(OPEN, model)                     # GitHub didn't answer: not public
    seen[OPEN] = "public"
    assert model_scope.refusal(OPEN, model) is None             # nor was the failure remembered
    assert asked == [OPEN, OPEN]


def test_a_profiles_repo_is_never_public_by_the_suite_owners_repo_of_that_name(repos, visibility, monkeypatch) -> None:
    from auditor import profile

    seen, asked = visibility
    seen[OPEN] = "public"
    monkeypatch.setattr(profile, "active", lambda: object())
    assert "public repos only" in (model_scope.refusal(OPEN, "openrouter/openai/gpt-5.6-luna") or "")
    assert asked == []


def test_a_comparison_arm_on_openrouter_is_held_on_a_private_repo(repos, visibility, set_limits) -> None:
    from auditor import pack_loop

    seen, _ = visibility
    repos({OPEN: "true", "argus-secret": "true"})
    seen.update({OPEN: "public", "argus-secret": "private"})
    set_limits({"spend.pack_loop_night_usd.openrouter": 3})
    model = "openrouter/particle-ai/particle-1"

    def pick(repo: str) -> Any:
        return pack_loop.Pick(id="p1", repo=repo, severity="LOW", score=1.0, status="open", checkout="")

    assert pack_loop.arm_hold_code(model, pick(OPEN), runtime=False) == ("", "")
    code, why = pack_loop.arm_hold_code(model, pick("argus-secret"), runtime=False)
    assert code == "public" and "argus-secret" in why


@pytest.mark.parametrize("endpoint", ["http://", "http://:11434", ":11434", "http:///v1", "/v1", "http://.", "http://a\\@b"])
@pytest.mark.parametrize("name", ["ollama", "ollama/qwen3"])
def test_an_ollama_endpoint_that_names_no_host_is_not_local(name, endpoint):
    """Nothing says such an address stays on the operator's network, so a repo that hasn't opted in isn't sent to it."""
    assert model_scope.provider_class(name, endpoint) == model_scope.OUTSIDE


def test_an_ollama_lease_node_addressed_by_name_stays_local():
    assert model_scope.provider_class("ollama", "http://gpu-node:11434") == model_scope.LOCAL
