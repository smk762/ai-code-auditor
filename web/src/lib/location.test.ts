import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { back, write } from "./location";

/** A browser's history, as far as the address goes: `back()` lands later, as it does in a browser. */
function fakeWindow(start: string) {
  const entries = [start];
  let at = 0;
  const listeners = new Set<() => void>();
  const location = { pathname: "/ui/kit", hash: "", get search() { const q = entries[at]?.split("?")[1]; return q ? `?${q}` : ""; } };
  return {
    entries, location, now: () => entries[at],
    addEventListener: (_: string, f: () => void) => listeners.add(f),
    removeEventListener: (_: string, f: () => void) => listeners.delete(f),
    history: {
      pushState: (_: unknown, __: string, url: string) => { entries.splice(at + 1, entries.length, url); at += 1; },
      replaceState: (_: unknown, __: string, url: string) => { entries[at] = url; },
      back: () => { setTimeout(() => { if (at > 0) { at -= 1; for (const f of [...listeners]) f(); } }, 10); },
    },
  };
}

describe("write() keeps the fragment", () => {
  it("keeps window.location.hash when it changes the query", () => {
    const urls: string[] = [];
    const set = (_: unknown, __: string, url: string) => { urls.push(url); };
    vi.stubGlobal("window", {
      location: { pathname: "/ui/kit", search: "?sort=name", hash: "#row-3" },
      history: { pushState: set, replaceState: set },
    });
    write({ sort: "cost" }, false);
    write({ data: "repos" }, true);
    vi.unstubAllGlobals();
    expect(urls).toEqual(["/ui/kit?sort=cost#row-3", "/ui/kit?sort=name&data=repos#row-3"]);
  });
});

describe("going back, then changing the address at once", () => {
  let win: ReturnType<typeof fakeWindow>;
  beforeEach(() => { vi.useFakeTimers(); win = fakeWindow("/ui/kit?sort=name"); vi.stubGlobal("window", win); });
  afterEach(() => { vi.runAllTimers(); vi.useRealTimers(); vi.unstubAllGlobals(); });

  it("keeps the change: it is written to the entry the browser lands on, not the one it is leaving", () => {
    write({ data: "repos" }, true);
    expect(win.now()).toBe("/ui/kit?sort=name&data=repos");
    back(); // the data window closes
    write({ sort: "cost" }, false); // and a filter changes before the browser has gone back
    vi.advanceTimersByTime(10);
    expect(win.now()).toBe("/ui/kit?sort=cost");
    expect(win.entries).toEqual(["/ui/kit?sort=cost", "/ui/kit?sort=name&data=repos"]);
  });

  it("writes at once when nothing is going back, and leaves out a default", () => {
    write({ sort: "cost", page: 1 }, false, { page: "1" });
    expect(win.now()).toBe("/ui/kit?sort=cost");
  });

  it("goes back once for two closes, and stops holding changes when there was nothing to go back to", () => {
    const goBack = vi.spyOn(win.history, "back");
    back(); back();
    expect(goBack).toHaveBeenCalledTimes(1); // the second close does not go back again
    write({ sort: "cost" }, false);
    expect(win.now()).toBe("/ui/kit?sort=name"); // held
    vi.advanceTimersByTime(1000);
    expect(win.now()).toBe("/ui/kit?sort=cost");
  });
});
