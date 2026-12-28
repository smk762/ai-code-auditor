import { afterEach, expect, test, vi } from "vitest";
import { ApiError, forgetToken, send } from "@/lib/api";
import { onAsk } from "@/lib/token-prompt";

// Pages write through send(), which calls fetchJson. A 204 (DELETE /audit/runs/{run_id}) or any empty 2xx
// has no JSON; parsing it used to reject after the server had already done the write.
const withdraw = () => send("delete", "/audit/cycles/{cycle_id}/decision", { path: { cycle_id: "c1" } });

afterEach(() => { vi.unstubAllGlobals(); });

test("a 204 from a write is success, not a parse failure", async () => {
  const fetchMock = vi.fn(async () => new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", fetchMock);
  await expect(withdraw()).resolves.toBeUndefined();
  expect(fetchMock).toHaveBeenCalledWith("/audit/cycles/c1/decision", expect.objectContaining({ method: "DELETE" }));
});

test("an empty 2xx body from a write is success, not a parse failure", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response("", { status: 200, headers: { "Content-Type": "application/json" } })));
  await expect(withdraw()).resolves.toBeUndefined();
});

test("a write still returns a JSON body", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ cycle_id: "c1" }), {
    status: 200, headers: { "Content-Type": "application/json" },
  })));
  await expect(withdraw()).resolves.toEqual({ cycle_id: "c1" });
});

test("a failed write is still an ApiError", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ detail: "missing" }), {
    status: 404, headers: { "Content-Type": "application/json" },
  })));
  await expect(withdraw()).rejects.toBeInstanceOf(ApiError);
});

test("a token no header can carry is refused and forgotten, not sent", async () => {
  const sent: Headers[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init: RequestInit) => {
    const headers = new Headers(init.headers); // throws on such a value, as fetch does
    sent.push(headers);
    return headers.get("X-API-Token") === "good" ? new Response(null, { status: 204 }) : new Response("{}", { status: 401 });
  }));
  let typed = "good\u200b";
  onAsk((ask) => ask.done(typed));
  try {
    await expect(withdraw()).rejects.toMatchObject({ status: 401 });
    expect(sent.map((h) => h.get("X-API-Token"))).toEqual([null, null]);
    typed = "good";
    await expect(withdraw()).resolves.toBeUndefined();
  } finally {
    onAsk(null);
    forgetToken();
  }
});

test("an agent's token on a person's route is forgotten and a person's asked for", async () => {
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init: RequestInit) => {
    const given = new Headers(init.headers).get("X-API-Token");
    if (given === "person") return new Response(null, { status: 204 });
    if (given === "agent") return new Response("{}", { status: 403, headers: { "X-Person-Only": "1" } });
    return new Response("{}", { status: 401 });
  }));
  let typed = "agent";
  let asked = 0;
  onAsk((ask) => { asked += 1; ask.done(typed); });
  try {
    await expect(withdraw()).rejects.toMatchObject({ status: 403 }); // asked once, given an agent's: refused
    typed = "person";
    await expect(withdraw()).resolves.toBeUndefined(); // asked again, not stuck on the agent's
    expect(asked).toBe(2);
  } finally {
    onAsk(null);
    forgetToken();
  }
});
