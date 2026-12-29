"""A model on our own hardware (Ollama) as the fix loop's: where it is, whether it may be used, and one chat turn.

``ollama/<model>`` sessions run in :mod:`auditor.fix_loop`, like an outside model's, but the code never leaves the
network, so they need no opt-in, no provider key and no dollar budget (``auditor/model_scope.py``). Only a pack a person
names goes to one (``pack-loop --model``, ``--assign``) and ``ai-audit model-taste``: no share of the night deals to it.

- **Off until its address is set.** ``AI_AUDIT_FIX_LOOP_OLLAMA_URL`` is the server's bare origin
  (``http://host:11434``); unset, the suite's ``ARGUS_OLLAMA_URL`` is used. It must be on this machine or a private network (:func:`model_scope.private_endpoint`), as must
  a node the GPU broker names instead, and a redirect is refused: private code is what it is sent.
  ``AI_AUDIT_FIX_LOOP_OLLAMA_TOKEN`` is a bearer token, for a gateway that serves Ollama's ``/api/chat``.
- **The context size is explicit.** Ollama's own default is small, and some versions cut a long conversation to fit
  without saying so. Each request sets ``num_ctx`` (``AI_AUDIT_FIX_LOOP_OLLAMA_CONTEXT``) and asks for an error instead
  of a cut, and one that leaves no room for a reply is not sent: :class:`ContextFull` ends the session. That is why this
  speaks Ollama's native API: its OpenAI-compatible one has no context setting.
- **One session at a time** on this host (:func:`session`'s lock), under a GPU lease when leases are on
  (:mod:`auditor.gpu_lease`): a second session would only queue behind the first and run into its timeout.

What goes wrong is said without the server's address: a session's error is kept in the run's log.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from argus_cortex import peers

from auditor import gpu_lease, http_credential, model_scope

URL_VAR = "AI_AUDIT_FIX_LOOP_OLLAMA_URL"
TOKEN_VAR = "AI_AUDIT_FIX_LOOP_OLLAMA_TOKEN"
CONTEXT_VAR = "AI_AUDIT_FIX_LOOP_OLLAMA_CONTEXT"
DEFAULT_CONTEXT = 32_768
MIN_CONTEXT = 8_192
MIN_REPLY_TOKENS = 1_500   # less room than this for a reply (its thinking included) and the turn isn't sent
TIMEOUT_S = 600            # one turn: a slow card, and the model's load on the first
NO_PROXY: dict[str, Any] = {"http": None, "https": None, "all": None}  # the environment's proxy may be off the network
LOCK_PATH = Path.home() / ".cache" / "ai-audit" / "local-model.lock"


class Unavailable(RuntimeError):
    """No session can run on a local model now: its address isn't set or isn't private, or another session has it."""


class ContextFull(RuntimeError):
    """The conversation leaves no room for a reply in the model's context."""


def _address(url: str) -> str:
    try:
        origin = gpu_lease.vet_node_url(url)
    except gpu_lease.GpuLeaseUnavailable:
        raise Unavailable("the local model server's address must be a bare http(s)://host[:port]") from None
    if not model_scope.private_endpoint(origin):
        raise Unavailable("the local model server's address is not on this machine or a private network")
    return origin


def _origin() -> str:
    """The configured server: :data:`URL_VAR`, else the suite's ``ARGUS_OLLAMA_URL``."""
    try:
        url = peers.peer_url("ollama", URL_VAR)
    except peers.PeerRefused:  # its words quote the URL
        raise Unavailable("the local model server's address must be a bare http(s)://host[:port]") from None
    if not url:
        raise Unavailable(f"{URL_VAR} is not set, so no local model can run")
    return _address(url)


def _context() -> int:
    raw = os.getenv(CONTEXT_VAR, "").strip()
    try:
        size = int(raw) if raw else DEFAULT_CONTEXT
    except ValueError:
        size = 0
    if size < MIN_CONTEXT:
        raise Unavailable(f"{CONTEXT_VAR} must be a whole number of tokens, {MIN_CONTEXT} or more")
    return size


def _token(origin: str) -> str:
    token = os.getenv(TOKEN_VAR, "").strip()
    try:
        http_credential.with_bearer(origin, token)
    except http_credential.CredentialRefused:  # its words name the host
        raise Unavailable(f"{TOKEN_VAR} is not sent over plain http: use an https address, or list its host in "
                          "ARGUS_PLAIN_HTTP_KEY_HOSTS") from None
    return token


def unavailable() -> str:
    """Why no local model can run a session, by the settings alone (nothing is asked of the server), or ""."""
    try:
        _token(_origin())
        _context()
    except Unavailable as exc:
        return str(exc)
    return ""


@dataclass(frozen=True)
class Server:
    """The Ollama server one session talks to."""
    origin: str
    context: int = DEFAULT_CONTEXT
    token: str = ""

    def chat(self, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *, prompt_tokens: int,
             max_tokens: int, think: bool = True, post: Callable[..., Any] | None = None) -> dict[str, Any]:
        """One turn, given and answered in the OpenAI shape the fix loop keeps its conversation in. *prompt_tokens* is
        the caller's count of the request: past the context less :data:`MIN_REPLY_TOKENS`, :class:`ContextFull`.
        *think* False asks for no thinking; True sends nothing, so a model that can't think is never told to."""
        room = self.context - prompt_tokens
        if room < MIN_REPLY_TOKENS:
            raise ContextFull(f"about {prompt_tokens} tokens of conversation leave no room for a reply in the "
                              f"model's {self.context}")
        url = f"{self.origin}/api/chat"
        body = {"model": model.split("/", 1)[-1], "messages": _to_ollama(messages), "tools": tools, "stream": False,
                "truncate": False, "shift": False,
                "options": {"num_ctx": self.context, "num_predict": min(max_tokens, room)},
                **({} if think else {"think": False})}
        headers = http_credential.with_bearer(url, self.token, {"Content-Type": "application/json"})
        try:
            resp = (post or requests.post)(url, json=body, headers=headers, timeout=TIMEOUT_S, allow_redirects=False,
                                          proxies=dict(NO_PROXY))
        except requests.Timeout:
            raise requests.Timeout(f"the local model server gave no answer in {TIMEOUT_S} s") from None
        except requests.ConnectionError:
            raise requests.ConnectionError("the local model server can't be reached") from None
        if resp.status_code != 200:
            if resp.status_code == 400 and "context size" in resp.text:
                raise ContextFull(f"the conversation is longer than the model's {self.context} tokens")
            raise requests.HTTPError(f"the local model server answered {resp.status_code}", response=resp)
        return _from_ollama(resp.json())


def _to_ollama(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The conversation in Ollama's shape: a call's arguments are an object, and an answer names its tool, not its id."""
    out: list[dict[str, Any]] = []
    names: dict[str, str] = {}
    unkeyed: deque[str] = deque()
    for m in messages:
        if m.get("role") == "tool":
            call_id = str(m.get("tool_call_id") or "")
            tool_name = names.get(call_id, "") if call_id else (unkeyed.popleft() if unkeyed else "")
            out.append({"role": "tool", "tool_name": tool_name, "content": m.get("content") or ""})
            continue
        unkeyed.clear()
        kept: dict[str, Any] = {"role": m.get("role"), "content": m.get("content") or ""}
        calls = []
        for c in m.get("tool_calls") or []:
            fn = c.get("function") or {}
            name = str(fn.get("name") or "")
            if call_id := str(c.get("id") or ""):
                names[call_id] = name
            else:
                unkeyed.append(name)
            calls.append({"function": {"name": name, "arguments": _object(fn.get("arguments"))}})
        if calls:
            kept["tool_calls"] = calls
        out.append(kept)
    return out


def _object(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _from_ollama(data: Any) -> dict[str, Any]:
    """Ollama's answer in the OpenAI shape. Its ``thinking`` is dropped: sent back, it would fill the context."""
    data = data if isinstance(data, dict) else {}
    said = data.get("message") if isinstance(data.get("message"), dict) else {}
    message: dict[str, Any] = {"role": "assistant", "content": said.get("content") or ""}
    calls = []
    for c in said.get("tool_calls") or []:
        fn = c.get("function") if isinstance(c, dict) else None
        if not isinstance(fn, dict):
            continue
        args = fn.get("arguments")
        calls.append({"id": str(c.get("id") or f"call_{uuid.uuid4().hex[:12]}"), "type": "function",
                      "function": {"name": str(fn.get("name") or ""),
                                   "arguments": args if isinstance(args, str) else json.dumps(args or {})}})
    if calls:
        message["tool_calls"] = calls
    return {"model": data.get("model") or "", "thought": bool(said.get("thinking")),
            "choices": [{"finish_reason": data.get("done_reason") or "", "message": message}],
            "usage": {"prompt_tokens": data.get("prompt_eval_count") or 0,
                      "completion_tokens": data.get("eval_count") or 0}}


@contextlib.contextmanager
def session(model: str, *, note: str = "") -> Iterator[Server]:
    """The server for one session on *model*, held for its length: this host's one local session, and a GPU lease when
    leases are on. Raises :class:`Unavailable`, or :class:`gpu_lease.GpuLeaseUnavailable` when the broker says no."""
    if why := unavailable():
        raise Unavailable(why)
    origin = _origin()
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Unavailable("another session is using the local model") from None
        with gpu_lease.ollama_lease(model.split("/", 1)[-1], kind=gpu_lease.KIND_FIX,
                                    caller=f"fix-loop {note}".strip(), endpoint=origin) as grant:
            node = _address(grant.endpoint)
            yield Server(node, _context(), _token(node))
