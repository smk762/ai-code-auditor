import { act, createElement } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { SearchBox } from "./SearchBox";

// No DOM in these tests: react-dom gets just enough of one to mount a single input, and each test calls the field's
// own change handler. React itself, its effects and the 250 ms timer are the real ones.
type Field = { value: string } & Record<string, unknown>;

function fakeDom() {
  const made: Field[] = [];
  const bare = { addEventListener() {}, removeEventListener() {} };
  const node = (): Record<string, unknown> => ({
    ...bare, nodeType: 1, nodeName: "INPUT", tagName: "INPUT", namespaceURI: "http://www.w3.org/1999/xhtml", value: "",
    style: {}, setAttribute() {}, removeAttribute() {}, appendChild() {}, insertBefore() {}, removeChild() {},
  });
  const doc: Record<string, unknown> = {
    ...bare, nodeType: 9,
    createElement: () => { const n = { ...node(), ownerDocument: doc } as unknown as Field; made.push(n); return n; },
  };
  return { made, doc, root: { ...node(), nodeName: "DIV", tagName: "DIV", ownerDocument: doc } };
}

async function mount(value: string) {
  const { made, doc, root } = fakeDom();
  vi.stubGlobal("window", { ...globalThis, document: doc, addEventListener() {}, removeEventListener() {}, HTMLIFrameElement: class {} });
  vi.stubGlobal("document", doc);
  const { createRoot } = await import("react-dom/client");
  const onChange = vi.fn();
  const tree = createRoot(root as unknown as Element);
  const show = (v: string) => act(async () => tree.render(createElement(SearchBox, { value: v, onChange, label: "Search" })));
  await show(value);
  const propsKey = (n: Field) => Object.keys(n).find((k) => k.startsWith("__reactProps"));
  const field = made.find(propsKey)!; // react-dom also makes elements of its own when first loaded
  const type = (text: string) => act(async () => {
    const props = field[propsKey(field)!] as { onChange: (e: unknown) => void };
    field.value = text;
    props.onChange({ target: field });
  });
  const wait = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  return { field, onChange, show, type, wait };
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

test("the echo of a report leaves what was typed since", async () => {
  const box = await mount("");
  await box.type("q");
  await box.wait(250);
  expect(box.onChange.mock.calls).toEqual([["q"]]);
  await box.type("qu");
  await box.show("q");
  expect(box.field.value).toBe("qu");
  await box.wait(250);
  expect(box.onChange.mock.calls).toEqual([["q"], ["qu"]]);
});

test("a change from outside drops what was not reported yet", async () => {
  const box = await mount("queue");
  await box.type("queues");
  await box.show("");
  expect(box.field.value).toBe("");
  await box.wait(400);
  expect(box.onChange).not.toHaveBeenCalled();
});
