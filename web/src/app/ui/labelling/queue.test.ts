import { describe, expect, it } from "vitest";
import { beside, LabelStore, nextWaiting, opened, type Row } from "./queue";

const rows: Row[] = [{ id: "a", label: "x" }, { id: "b", label: "" }, { id: "c", label: "y" }, { id: "d", label: "" }];
const later = () => {
  let done: (fail?: string) => void = () => {};
  const promise = new Promise<void>((ok, no) => { done = (fail) => (fail ? no(new Error(fail)) : ok()); });
  return { promise, done };
};

describe("where a queue goes next", () => {
  it("finds the next waiting item, round to the start, and never the one just left", () => {
    expect(nextWaiting(rows, "b")?.id).toBe("d");
    expect(nextWaiting(rows, "d")?.id).toBe("b");
    expect(nextWaiting(rows, null)?.id).toBe("b");
    expect(nextWaiting([{ id: "a", label: "" }], "a")).toBeNull();
    expect(nextWaiting([], null)).toBeNull();
  });
  it("steps in order, over labelled items only when they are hidden", () => {
    expect(beside(rows, "b", 1, false)?.id).toBe("c");
    expect(beside(rows, "b", 1, true)?.id).toBe("d");
    expect(beside(rows, "b", -1, true)).toBeNull();
    expect(beside(rows, "d", 1, false)).toBeNull();
  });
  it("opens the item the address names, by place in a blind queue, else the first that waits", () => {
    expect(opened(rows, "c", false, true)?.id).toBe("c");
    expect(opened(rows, "gone", false, false)?.id).toBe("b");
    expect(opened(rows, "3", true, false)?.id).toBe("c");
    expect(opened(rows, "c", true, false)?.id).toBe("b");
    const done = rows.map((r) => ({ ...r, label: "x" }));
    expect(opened(done, "", false, false)?.id).toBe("a");
    expect(opened(done, "", false, true)).toBeNull();
  });
});

describe("saving", () => {
  it("runs one save at a time and drops the second pick", async () => {
    const s = new LabelStore("one");
    const first = later();
    const sent: string[] = [];
    const save = (id: string, label: string) => { sent.push(`${id}:${label}`); return first.promise; };
    const a = s.pick("a", "x", save);
    expect(await s.pick("a", "y", save)).toBe(false);
    first.done();
    expect(await a).toBe(true);
    expect(sent).toEqual(["a:x"]);
    expect(s.get()).toMatchObject({ saving: null, saved: { a: { label: "x" } }, last: { id: "a", label: "x" } });
  });
  it("keeps a failed pick and its note, and drops both once a retry lands", async () => {
    const s = new LabelStore("two");
    s.write("a", "why");
    expect(await s.pick("a", "x", () => Promise.reject(new Error("503 disk full")))).toBe(false);
    expect(s.get()).toMatchObject({ saving: null, saved: {}, failed: { a: { label: "x", why: "503 disk full" } } });
    expect(s.draft("a")).toBe("why");
    const notes: string[] = [];
    expect(await s.pick("a", "x", (_i, _l, note) => { notes.push(note); return Promise.resolve(); })).toBe(true);
    expect(notes).toEqual(["why"]);
    expect(s.get().failed).toEqual({});
    expect(s.draft("a")).toBe("");
  });
  it("keeps what was typed while the save was running", async () => {
    const s = new LabelStore("three");
    const l = later();
    s.write("a", "first");
    const p = s.pick("a", "x", () => l.promise);
    s.write("a", "first, and more");
    l.done();
    await p;
    expect(s.draft("a")).toBe("first, and more");
  });
});
