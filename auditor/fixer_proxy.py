"""Metering proxy for the fixer eval (#167): the only thing a fixer's container can reach.

It holds the API key (the container has none), forwards ``POST /v1/messages`` for the eval's models, and refuses
a request *before* sending it when its worst case would pass the total or the per-run cap. Server-side
tools and MCP connectors are refused: they'd reach the network, and the real fixes are public.

The caps are lifetime totals over the ledger's ``fixer_eval`` rows, not the ledger's monthly window; the
ledger's own monthly caps hold too (the ``fixer_eval`` lane's and the Anthropic total), so the eval can't
eat the month's budget for the nightly work. A response whose usage can't be read is charged its full
reservation.
"""
from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx

from auditor import secret_screen
from auditor.spend_ledger import SpendLedger, model_rates

logger = logging.getLogger(__name__)

LANE = "fixer_eval"
UPSTREAM = "https://api.anthropic.com"
MAX_OUTPUT = 16000
MAX_BODY = 32 * 1024 * 1024  # a request body larger than this is refused unread
_RUN = re.compile(r"/run/([A-Za-z0-9._-]{1,120})(/v1/messages)(?:\?.*)?")
_SKIP_HEADERS = {"host", "content-length", "authorization", "x-api-key", "connection", "accept-encoding"}


class Refused(Exception):
    """A request the proxy won't send."""


class Meter:
    def __init__(self, ledger: SpendLedger, *, total_usd: float, run_usd: float) -> None:
        self.ledger, self.total_usd, self.run_usd = ledger, total_usd, run_usd
        self._lock = threading.Lock()
        self._open: dict[int, tuple[str, float]] = {}
        self._next = 0

    def _spent(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for _ts, lane, _model, note, *_mid, usd in self.ledger.rows_since(0):
            if lane == LANE:
                out[note] = out.get(note, 0.0) + usd
        return out

    def reserve(self, run: str, usd: float) -> int:
        with self._lock:
            spent = self._spent()
            held = sum(v for _, v in self._open.values())
            held_run = sum(v for r, v in self._open.values() if r == run)
            if sum(spent.values()) + held + usd > self.total_usd:
                raise Refused("total budget reached")
            if spent.get(run, 0.0) + held_run + usd > self.run_usd:
                raise Refused("run budget reached")
            if held + usd > self.ledger.remaining(LANE):
                raise Refused("monthly budget reached (the fixer_eval lane or the total)")
            self._next += 1
            self._open[self._next] = (run, usd)
            return self._next

    def settle(self, token: int, model: str, usage: dict[str, Any] | None, *, sent: bool = True) -> None:
        """Record what the request cost, then let its reservation go. A ledger write that fails raises with the
        reservation still held, so the spend nobody recorded keeps counting against the caps."""
        with self._lock:
            run, usd = self._open[token]
            if sent and usage:
                self.ledger.record_usage(LANE, model, usage, note=run)
            elif sent:
                self.ledger.record_manual(LANE, usd, note=run)
            del self._open[token]


def check(body: dict[str, Any], models: str) -> dict[str, Any]:
    if body.get("model") not in models.split(","):
        raise Refused("only the eval's models are allowed")
    if body.get("mcp_servers") or body.get("container") or body.get("fallbacks"):
        raise Refused("connectors, containers and fallbacks are not allowed")
    if body.get("speed") not in (None, "standard"):
        raise Refused("only standard speed is priced")
    for tool in body.get("tools") or []:
        if tool.get("type", "custom") != "custom":
            raise Refused("only client tools are allowed")
    body["max_tokens"] = min(int(body.get("max_tokens") or MAX_OUTPUT), MAX_OUTPUT)
    return body


def worst_case(raw: bytes, body: dict[str, Any], model: str) -> float:
    """Every input byte pair a token, written to the 1-hour cache, and the full output."""
    rate_in, rate_out = model_rates(model)
    return (len(raw) / 2 * rate_in * 2 + body["max_tokens"] * rate_out) / 1e6


def read_usage(payload: bytes) -> dict[str, Any] | None:
    """Usage from a JSON or SSE response; ``None`` when it isn't complete."""
    text = payload.decode("utf-8", "replace")
    if text.lstrip().startswith("{"):
        with contextlib.suppress(json.JSONDecodeError):
            return json.loads(text).get("usage")
        return None
    usage: dict[str, Any] = {}
    final = False
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        with contextlib.suppress(json.JSONDecodeError):
            ev = json.loads(line[5:])
            if ev.get("type") == "message_start":
                usage.update(ev["message"].get("usage") or {})
            elif ev.get("type") == "message_delta" and ev.get("usage"):
                usage.update({k: v for k, v in ev["usage"].items() if v is not None})
                final = True
    return usage if final else None


def handler(meter: Meter, models: str, key: str, client: httpx.Client,
            access_key: str) -> type[BaseHTTPRequestHandler]:
    """A request's ``x-api-key`` must equal *access_key* (the fixers get it as their API key). An empty one is
    refused here: it would forward anyone's request with the real *key*."""
    if not access_key:
        raise ValueError("fixer proxy: an empty access key (FIXER_PROXY_KEY) would spend the real key for any caller")
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            logger.debug(fmt, *args)

        def _fail(self, code: int, msg: str) -> None:
            data = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": msg}}).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            m = _RUN.fullmatch(self.path)
            if not m:
                return self._fail(404, "not proxied")
            if not hmac.compare_digest(
                    (self.headers.get("x-api-key") or "").encode(), access_key.encode()):
                return self._fail(401, "not a fixer of this eval")
            try:
                length = int(self.headers.get("content-length") or 0)
            except ValueError:
                return self._fail(400, "bad content-length")
            if length < 0:
                return self._fail(400, "bad content-length")
            if length > MAX_BODY:
                return self._fail(413, f"body over {MAX_BODY} bytes")
            raw = self.rfile.read(length)
            try:
                body = check(json.loads(raw), models)
                model = body["model"]
                # the fixer's tool results carry the repo's files: committed credentials replaced on the way out.
                # Screened before the reservation, so a screen that can't run sends and charges nothing.
                sent_body = secret_screen.screen_request(body, where=f"fixer-eval {m[1]}")
                token = meter.reserve(m[1], worst_case(raw, body, model))
            except secret_screen.ScreenUnavailable as exc:
                logger.warning("not sent %s: %s", m[1], exc)
                return self._fail(503, f"fixer eval: {exc}")
            except (Refused, ValueError, TypeError, AttributeError) as exc:
                logger.warning("refused %s: %s", m[1], exc)
                return self._fail(400, f"fixer eval: {exc}")
            headers = {k: v for k, v in self.headers.items() if k.lower() not in _SKIP_HEADERS}
            headers["x-api-key"] = key
            got = b""
            # billed once the upstream answered 200, or may have taken a request it never answered
            sent = False
            answered = False  # once the status line is out, an error can only cut the stream short
            try:
                with client.stream("POST", UPSTREAM + m[2], headers=headers, json=sent_body) as r:
                    answered = True
                    sent = r.status_code == 200
                    with contextlib.suppress(OSError):  # a fixer that hung up is still billed: read on
                        self.send_response(r.status_code)
                        for h in ("content-type", "request-id", "retry-after"):
                            if h in r.headers:
                                self.send_header(h, r.headers[h])
                        self.end_headers()
                    for chunk in r.iter_bytes():
                        got += chunk
                        with contextlib.suppress(OSError):  # a fixer that hung up is still billed: read on
                            self.wfile.write(chunk)
                    if not sent:
                        logger.warning("upstream %s: %s", r.status_code, got[:300])
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                # no connection was made, so no request went out and nothing can be billed
                reply = f"fixer proxy: upstream unreachable: {exc}"
            except (httpx.HTTPError, OSError) as exc:
                # connected, then a read timeout or a reset before any status: upstream has the request and may
                # charge for it, so it stays charged. An error status that was read is not: nothing ran
                if isinstance(exc, httpx.TransportError) and not answered:
                    sent = True
                logger.warning("stream ended early: %s", exc)
                reply = f"fixer proxy: upstream failed: {type(exc).__name__}"
            else:
                reply = ""
            finally:
                # settled before the 502 goes out, so a fixer retrying on it finds its reservation released
                meter.settle(token, model, read_usage(got), sent=sent)
            if reply and not answered:
                with contextlib.suppress(OSError):
                    self._fail(502, reply)

    return Handler


def serve(port: int = 8080, host: str | None = None) -> None:
    """Serve on *host* (``FIXER_PROXY_BIND``, default loopback): the proxy spends the real key, so it is
    reachable from another machine only when the caller opts in. The eval's container sets ``0.0.0.0``: it
    publishes no port to the host, but the container also sits on Docker's default bridge for its route out,
    where the host and other containers reach it. On any bind (loopback is every local user's) it serves only
    with ``FIXER_PROXY_KEY``, which each request must carry as its ``x-api-key``."""
    logging.basicConfig(level=logging.WARNING)
    host = host if host is not None else (os.environ.get("FIXER_PROXY_BIND") or "127.0.0.1")
    access_key = os.environ.get("FIXER_PROXY_KEY", "").strip()
    if not access_key:
        raise SystemExit(f"fixer proxy: binding {host!r} without FIXER_PROXY_KEY spends the real key for anyone "
                         "who reaches it; set FIXER_PROXY_KEY")
    models = os.environ["FIXER_MODEL"]
    meter = Meter(SpendLedger(os.environ["AI_AUDIT_SPEND_DB"]), total_usd=float(os.environ["FIXER_TOTAL_USD"]),
                  run_usd=float(os.environ["FIXER_RUN_USD"]))
    with httpx.Client(timeout=900) as client:
        ThreadingHTTPServer((host, port), handler(meter, models, os.environ["ANTHROPIC_API_KEY"], client,
                                                  access_key)).serve_forever()


if __name__ == "__main__":
    serve()
