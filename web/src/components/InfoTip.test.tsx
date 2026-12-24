// What a press does to an open tip. These tests run without a DOM, so React's hooks are stood in for by a store
// the test reads, and the handlers are the ones InfoTip hands to its elements. The same in a real browser:
// e2e/kit.spec.ts, "info tips".
import type { ReactElement } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { InfoTip } from "./InfoTip";

const store = vi.hoisted(() => ({ open: false as unknown, refs: [] as { current: unknown }[], at: 0 }));

vi.mock("react", async (original) => ({
  ...(await original<typeof import("react")>()),
  useId: () => "tip",
  useEffect: () => {},
  useLayoutEffect: () => {},
  useRef: (first: unknown) => (store.refs[store.at++] ??= { current: first }),
  useState: () => [store.open, (next: unknown) => {
    store.open = typeof next === "function" ? next(store.open) : next;
  }],
}));

type Handler = (e: object) => void;
type Props = { ref: { current: unknown }; tabIndex?: number; onClick?: Handler; onBlur?: Handler; children: [icon: ReactElement<Props>, text: ReactElement<Props>] };

/** InfoTip as it stands now, with its wrapper holding its icon and its text, as the page does. */
function draw() {
  store.at = 0;
  const wrap = InfoTip({ label: "About this", children: "Some words." }) as ReactElement<Props>;
  const [icon, text] = wrap.props.children;
  wrap.props.ref.current = { contains: (node: unknown) => node === icon || node === text };
  return { icon, text };
}

const click = () => draw().icon.props.onClick?.({ stopPropagation: () => {} });

describe("a tip kept open by a click", () => {
  beforeEach(() => {
    Object.assign(store, { open: false, refs: [], at: 0 });
    click();
    expect(store.open).toBe("kept");
  });

  it("stays open when its own text is pressed", () => {
    const { icon, text } = draw();
    // The browser moves the focus to what was pressed if it can hold it, and to nothing (null) if it can't.
    icon.props.onBlur?.({ relatedTarget: text.props.tabIndex === undefined ? null : text });
    expect(store.open).toBe("kept");
  });

  it("closes when the focus leaves the icon and the text", () => {
    draw().icon.props.onBlur?.({ relatedTarget: null });
    expect(store.open).toBe(false);
  });
});
