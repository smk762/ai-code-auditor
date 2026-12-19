import { afterEach, describe, expect, it, vi } from "vitest";
import { useKeys } from "./keys";

// react is mocked so the listener useKeys registers can run without a renderer. The hooks rule
// doesn't apply: this file calls the hook to install that listener, not to render.
const cleanups = vi.hoisted(() => [] as Array<() => void>);

vi.mock("react", () => ({
  useRef: (value: unknown) => ({ current: value }),
  useLayoutEffect: (effect: () => void | (() => void)) => {
    const done = effect();
    if (typeof done === "function") cleanups.push(done);
  },
}));

type Attrs = Record<string, string>;

type Field = {
  tag: string;
  attrs: Attrs;
  parent: Field | null;
  isContentEditable: boolean;
  closest: (selector: string) => Field | null;
};

function editable(attrs: Attrs, parent: Field | null): boolean {
  if ("contenteditable" in attrs) {
    const value = attrs.contenteditable;
    if (value === "false") return false;
    if (value === "true" || value === "" || value === "plaintext-only") return true;
  }
  return parent?.isContentEditable ?? false;
}

function matches(el: Field, selector: string): boolean {
  const not = /^([a-z]+):not\(\[([a-z-]+)='([^']*)'\]\)$/.exec(selector);
  if (not) {
    const tag = not[1];
    const name = not[2];
    const value = not[3];
    return tag !== undefined && name !== undefined && el.tag === tag && el.attrs[name] !== value;
  }
  const attr = /^\[([a-z-]+)(?:='([^']*)')?\]$/.exec(selector);
  if (attr) {
    const name = attr[1];
    if (name === undefined || !(name in el.attrs)) return false;
    return attr[2] === undefined || el.attrs[name] === attr[2];
  }
  return el.tag === selector;
}

function field(tag: string, attrs: Attrs = {}, parent: Field | null = null): Field {
  const el: Field = {
    tag,
    attrs,
    parent,
    isContentEditable: editable(attrs, parent),
    closest: (selector) => {
      const parts = selector.split(",").map((part) => part.trim());
      for (let cur: Field | null = el; cur; cur = cur.parent) if (parts.some((part) => matches(cur, part))) return cur;
      return null;
    },
  };
  return el;
}

type KeyHandler = (e: KeyboardEvent) => void;

let listeners: KeyHandler[] = [];

function installDocument() {
  listeners = [];
  vi.stubGlobal("document", {
    addEventListener: (type: string, fn: KeyHandler) => {
      if (type === "keydown") listeners.push(fn);
    },
    removeEventListener: (type: string, fn: KeyHandler) => {
      if (type === "keydown") listeners = listeners.filter((f) => f !== fn);
    },
    querySelector: () => null,
  });
}

function press(key: string, target: Field | null) {
  const event = {
    key,
    defaultPrevented: false,
    ctrlKey: false,
    metaKey: false,
    altKey: false,
    target,
    preventDefault() { this.defaultPrevented = true; },
  };
  for (const fn of [...listeners]) fn(event as unknown as KeyboardEvent);
  return event;
}

describe("page keys while typing", () => {
  afterEach(() => {
    for (const done of cleanups.splice(0)) done();
    listeners = [];
    vi.unstubAllGlobals();
  });

  function mount(on: (e: KeyboardEvent) => void) {
    installDocument();
    // eslint-disable-next-line react-hooks/rules-of-hooks -- listener under test; react is mocked
    useKeys({ j: on, Escape: on });
  }

  it("stays off in a field whose contenteditable attribute is empty", () => {
    const go = vi.fn();
    mount(go);
    press("j", field("div", { contenteditable: "" }));
    expect(go).not.toHaveBeenCalled();
  });

  it("stays off in a plaintext-only field", () => {
    const go = vi.fn();
    mount(go);
    press("j", field("div", { contenteditable: "plaintext-only" }));
    expect(go).not.toHaveBeenCalled();
  });

  it("stays off in a child of a field the attribute selector misses", () => {
    const go = vi.fn();
    mount(go);
    press("j", field("span", {}, field("div", { contenteditable: "" })));
    expect(go).not.toHaveBeenCalled();
  });

  it("still runs on a plain element, a checkbox, and contenteditable=false", () => {
    const go = vi.fn();
    mount(go);
    press("j", field("div"));
    press("j", field("input", { type: "checkbox" }));
    press("j", field("div", { contenteditable: "false" }));
    expect(go).toHaveBeenCalledTimes(3);
  });

  it("stays off in an input, a textarea, a select, and contenteditable=true", () => {
    const go = vi.fn();
    mount(go);
    press("j", field("input", { type: "text" }));
    press("j", field("textarea"));
    press("j", field("select"));
    press("j", field("div", { contenteditable: "true" }));
    expect(go).not.toHaveBeenCalled();
  });

  it("still runs Escape while typing", () => {
    const go = vi.fn();
    mount(go);
    press("Escape", field("div", { contenteditable: "" }));
    expect(go).toHaveBeenCalledTimes(1);
  });
});
