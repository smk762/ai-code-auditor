import { afterEach, describe, expect, it, vi } from "vitest";

// window and localStorage must exist before prefs.ts registers its storage listener.
const browser = vi.hoisted(() => {
  const store = new Map<string, string>();
  const storageListeners = new Set<(event: StorageEvent) => void>();
  const flags = { failWrite: false, failRead: false };
  const localStorage = {
    getItem: (key: string) => {
      if (flags.failRead) throw new Error("blocked");
      return store.get(key) ?? null;
    },
    setItem: (key: string, value: string) => {
      if (flags.failWrite) throw new Error("QuotaExceededError");
      store.set(key, value);
    },
    removeItem: (key: string) => {
      if (flags.failWrite) throw new Error("QuotaExceededError");
      store.delete(key);
    },
  };
  const define = (name: string, value: unknown) => {
    Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
  };
  define("localStorage", localStorage);
  define("document", {
    documentElement: { setAttribute() {}, removeAttribute() {} },
    dispatchEvent() { return true; },
  });
  define("window", {
    addEventListener: (type: string, fn: (event: StorageEvent) => void) => {
      if (type === "storage") storageListeners.add(fn);
    },
    removeEventListener: (type: string, fn: (event: StorageEvent) => void) => {
      if (type === "storage") storageListeners.delete(fn);
    },
  });
  return { store, storageListeners, flags, localStorage };
});

vi.mock("react", () => ({
  useCallback: <T,>(fn: T) => fn,
  useSyncExternalStore: (_subscribe: () => () => void, getSnapshot: () => string) => getSnapshot(),
}));

import { updatePref, usePref } from "./prefs";

function readPref(key: string): string {
  // eslint-disable-next-line react-hooks/rules-of-hooks -- snapshot under test; react is mocked
  return usePref(key)[0];
}

function writePref(key: string, value: string) {
  // eslint-disable-next-line react-hooks/rules-of-hooks -- snapshot under test; react is mocked
  usePref(key)[1](value);
}

function emitStorage(key: string | null, newValue: string | null) {
  const event = { key, newValue, oldValue: null, storageArea: browser.localStorage } as StorageEvent;
  for (const fn of browser.storageListeners) fn(event);
}

afterEach(() => {
  browser.flags.failWrite = false;
  browser.flags.failRead = false;
  browser.store.clear();
});

describe("prefs when localStorage writes fail", () => {
  it("returns the value just written when setItem throws but getItem still works", () => {
    const key = "ai-audit-theme";
    browser.store.set(key, "dark");
    browser.flags.failWrite = true;
    writePref(key, "light");
    expect(browser.store.get(key)).toBe("dark");
    expect(readPref(key)).toBe("light");
  });

  it("returns a cleared value when removeItem throws but getItem still works", () => {
    const key = "ai-audit-nav-folded:Work";
    browser.store.set(key, "1");
    browser.flags.failWrite = true;
    updatePref(key, () => "");
    expect(browser.store.get(key)).toBe("1");
    expect(readPref(key)).toBe("");
  });

  it("still reads memory when getItem itself throws", () => {
    const key = "ai-audit-sidebar";
    writePref(key, "rail");
    browser.flags.failRead = true;
    expect(readPref(key)).toBe("rail");
  });

  it("reads storage for a key this session has not written", () => {
    browser.store.set("ai-audit-fresh", "dark");
    expect(readPref("ai-audit-fresh")).toBe("dark");
  });

  it("lets another tab's storage event replace a value this tab already wrote", () => {
    const key = "ai-audit-sidebar";
    writePref(key, "rail");
    browser.store.set(key, "");
    emitStorage(key, null);
    expect(readPref(key)).toBe("");
  });
});
