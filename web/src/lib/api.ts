"use client";
// Calls to the audit API. Paths, parameters and answers are typed from web/openapi.json (npm run api:types), which
// holds only the routes the API tags `ui`: a page can't read a route the contract doesn't describe.
import { useCallback, useEffect, useRef, useState } from "react";
import type { paths } from "./api-types";
import { askToken } from "./token-prompt";

type Verb = "get" | "post" | "delete";
export type PathsWith<V extends Verb> = { [P in keyof paths]: paths[P] extends { [K in V]: { responses: unknown } } ? P : never }[keyof paths];
type Op<P extends keyof paths, V extends Verb> = paths[P] extends { [K in V]: infer O } ? O : never;
type Answer<O> = O extends { responses: infer R }
  ? { [C in keyof R]: C extends 200 | 201 | 202 ? (R[C] extends { content: { "application/json": infer J } } ? J : never) : never }[keyof R]
  : never;
type Part<O, K extends "query" | "path"> = O extends { parameters: { [X in K]?: infer Q } } ? Exclude<Q, undefined> : never;
type Body<O> = O extends { requestBody?: { content: { "application/json": infer B } } } ? B : undefined;

export type Json<P extends PathsWith<"get">> = Answer<Op<P, "get">>;
export type Params<P extends keyof paths, V extends Verb = "get"> = {
  path?: Part<Op<P, V>, "path">;
  query?: Part<Op<P, V>, "query">;
};

/** The URL for a route: path parts encoded, empty and undefined query values left out. */
export function apiUrl(path: string, params: { path?: unknown; query?: unknown } = {}): string {
  const filled = path.replace(/\{([^}]+)\}/g, (_, k: string) => {
    const v = (params.path as Record<string, unknown> | undefined)?.[k];
    if (v == null || v === "") throw new Error(`${path}: no value for ${k}`);
    return encodeURIComponent(String(v));
  });
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries((params.query ?? {}) as Record<string, unknown>)) if (v != null && v !== "") qs.set(k, String(v));
  const q = qs.toString();
  return q ? `${filled}?${q}` : filled;
}

export class ApiError extends Error {
  constructor(readonly status: number, message: string, readonly personOnly = false) { super(message); }
}

/** FastAPI's `{"detail": ...}` as a sentence, else the start of the body. */
function reason(body: string): string {
  try {
    const { detail } = JSON.parse(body) as { detail?: unknown };
    if (typeof detail === "string") return detail;
    const said = (detail as { error?: unknown } | null | undefined)?.error; // a refusal with its facts beside it
    if (typeof said === "string") return said;
    if (detail) return JSON.stringify(detail).slice(0, 300);
  } catch { /* not JSON */ }
  return body.slice(0, 300);
}

async function fetchJson<T>(url: string, init: RequestInit): Promise<T> {
  const r = await fetch(url, init);
  if (!r.ok) throw new ApiError(r.status, `${r.status} ${reason(await r.text())}`.trim(), r.headers.has("X-Person-Only"));
  // 204 and any other empty 2xx (DELETE /audit/runs/{run_id}) already succeeded. Parsing them throws, so the page reports a failure and may retry.
  if (r.status === 204) return undefined as T;
  const text = await r.text();
  if (!text) return undefined as T;
  return JSON.parse(text) as T;
}

export function get<P extends PathsWith<"get">>(path: P, params?: Params<P>, init: RequestInit = {}): Promise<Json<P>> {
  return fetchJson(apiUrl(path, params), { ...init, headers: { Accept: "application/json", ...init.headers } });
}

// ── writes ──────────────────────────────────────────────────────────────────
// The token a person types is kept for this browser tab only. Nothing in the build holds one.
const TOKEN_KEY = "ai-audit-token";
let memToken: string | null = null; // when sessionStorage is blocked
const token = () => { try { return sessionStorage.getItem(TOKEN_KEY) || memToken; } catch { return memToken; } };
export function forgetToken() { memToken = null; try { sessionStorage.removeItem(TOKEN_KEY); } catch { /* blocked */ } }
function keepToken(t: string) { memToken = t; try { sessionStorage.setItem(TOKEN_KEY, t); } catch { /* blocked */ } }

/** The token goes in both headers; the server accepts whichever matches. One a header can't carry (a zero-width space
 *  pasted with it) is not sent: fetch would throw, which would fail even the reads that need no token. */
const authHeaders = (): Record<string, string> => {
  const t = token();
  return t && /^[\x20-\x7e\xa0-\xff]+$/.test(t) ? { "X-API-Token": t, "X-Auth-Code": t } : {};
};

/** The kept token can't do this: it is unknown (401), or an agent's, refused where a person's isn't (X-Person-Only). */
const wrongToken = (e: unknown): e is ApiError => e instanceof ApiError && (e.status === 401 || e.personOnly);

/** A request that needs a person's token. On a wrong one it asks once and tries again; cancelling throws. */
export async function authed<T>(url: string, init: RequestInit = {}): Promise<T> {
  const attempt = () => fetchJson<T>(url, { ...init, headers: { Accept: "application/json", ...init.headers, ...authHeaders() } });
  try {
    return await attempt();
  } catch (e) {
    if (!wrongToken(e)) throw e;
    const given = await askToken(e.personOnly
      ? "That is an agent's token, and it can't do this. Give the shared API token or auth code."
      : token() ? "That token was not accepted. Try again:" : "This action needs the API token or auth code.");
    if (!given) throw new Error("cancelled: no token given");
    keepToken(given);
    try {
      return await attempt();
    } catch (again) {
      if (wrongToken(again)) forgetToken();
      throw again;
    }
  }
}

export function send<V extends "post" | "delete", P extends PathsWith<V>>(
  verb: V, path: P, params?: Params<P, V>, body?: Body<Op<P, V>>,
): Promise<Answer<Op<P, V>>> {
  return authed(apiUrl(path, params), {
    method: verb.toUpperCase(),
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

// ── reading in a page ───────────────────────────────────────────────────────
// The last answer per URL, for this page load: going back to a list shows it at once (and at its old height, so the
// scroll position holds) while it is fetched again.
const cache = new Map<string, unknown>();

export type Loaded<T> = { data: T | undefined; error: string; loading: boolean; reload: () => Promise<void> };

/** Read a route and keep it fresh: refetched when the URL changes and every `poll` ms. An answer for a URL the page
 *  has left is dropped. A failed refetch keeps the data already shown and says so in `error`. `mine` sends the tab's
 *  token when it has one, without asking for it: for a route that answers everyone and tells a person more. */
export function useApi<P extends PathsWith<"get">>(
  path: P, params?: Params<P>, opts: { poll?: number; skip?: boolean; auth?: boolean; mine?: boolean } = {},
): Loaded<Json<P>> {
  const url = opts.skip ? "" : apiUrl(path, params);
  const [got, setGot] = useState<{ url: string; data?: Json<P>; error: string }>({ url: "", error: "" });
  const current = useRef(url);
  useEffect(() => { current.current = url; }, [url]);

  const load = useCallback(async (signal?: AbortSignal) => {
    if (!url) return;
    try {
      const data = opts.auth ? await authed<Json<P>>(url, { signal })
        : await fetchJson<Json<P>>(url, { signal, headers: { Accept: "application/json", ...(opts.mine ? authHeaders() : {}) } });
      cache.set(url, data);
      if (current.current === url) setGot({ url, data, error: "" });
    } catch (e) {
      if (signal?.aborted || current.current !== url) return;
      setGot((was) => ({ url, data: was.url === url ? was.data : undefined, error: e instanceof Error ? e.message : String(e) }));
    }
  }, [url, opts.auth, opts.mine]);

  useEffect(() => {
    const stop = new AbortController();
    void load(stop.signal);
    const timer = opts.poll ? setInterval(() => { if (!document.hidden) void load(stop.signal); }, opts.poll) : undefined;
    return () => { stop.abort(); clearInterval(timer); };
  }, [load, opts.poll]);

  const mine = got.url === url;
  const data = (mine ? got.data : undefined) ?? (url ? cache.get(url) as Json<P> | undefined : undefined);
  const error = mine ? got.error : "";
  return { data, error, loading: !!url && data === undefined && !error, reload: useCallback(() => load(), [load]) };
}
