import { afterEach, describe, expect, it, vi } from "vitest";

const effects: Array<() => void> = [];

vi.mock("react", async () => {
  const actual = await vi.importActual<typeof import("react")>("react");
  return {
    ...actual,
    useRef: <T,>(init: T) => ({ current: init }),
    useLayoutEffect: (fn: () => void) => { effects.push(fn); },
    useEffect: (fn: () => void) => { effects.push(fn); },
  };
});

import { markReturn, useScrollMemory } from "./trail";

const store = new Map<string, string>();
const listeners = new Map<string, Set<() => void>>();

function installBrowser() {
  const storage = {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => { store.set(key, value); },
    removeItem: (key: string) => { store.delete(key); },
  };
  Object.assign(globalThis, {
    sessionStorage: storage,
    location: { pathname: "/ui/packs", search: "" },
    performance: { getEntriesByType: () => [], now: () => 0 },
    requestAnimationFrame: (fn: FrameRequestCallback) => { fn(0); return 1; },
    cancelAnimationFrame: () => {},
    window: {
      scrollY: 0,
      scrollTo: () => {},
      addEventListener: (type: string, fn: () => void) => {
        const set = listeners.get(type) ?? new Set();
        set.add(fn);
        listeners.set(type, set);
      },
      removeEventListener: (type: string, fn: () => void) => { listeners.get(type)?.delete(fn); },
    },
  });
}

afterEach(() => {
  effects.length = 0;
  store.clear();
  listeners.clear();
});

describe("a list's saved scroll", () => {
  it("is not overwritten while a return has not restored it yet", () => {
    installBrowser();
    store.set("ai-audit-scroll:/ui/packs", "400");
    markReturn("/ui/packs");
    useScrollMemory(false);
    for (const fn of effects) fn();
    (globalThis.window as { scrollY: number }).scrollY = 0;
    for (const fn of listeners.get("scroll") ?? []) fn();
    expect(store.get("ai-audit-scroll:/ui/packs")).toBe("400");
  });
});
