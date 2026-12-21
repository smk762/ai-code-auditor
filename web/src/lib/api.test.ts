import { afterEach, expect, test, vi } from "vitest";
import { ApiError, send } from "@/lib/api";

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
