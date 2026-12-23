import { describe, expect, it } from "vitest";
import { toCsv, toJson } from "./export";
import { cellText, type Column, valueOf, filterRows, sortRows, turnSort } from "./table";

type Row = { name: string; meta?: unknown };
const COLS: Column<Row>[] = [
  { key: "name", label: "Name" },
  { key: "meta", label: "Meta" },
];

describe("valueOf without a value function", () => {
  it("keeps an object field's structure, not [object Object]", () => {
    const col: Column<Row> = { key: "meta", label: "Meta" };
    expect(valueOf(col, { name: "a", meta: { owner: "x", n: 2 } })).toBe('{"owner":"x","n":2}');
  });

  it("keeps an array field as the comma-joined list the export tests pin", () => {
    const col: Column<Row> = { key: "meta", label: "Meta" };
    expect(valueOf(col, { name: "a", meta: ["x", "y"] })).toBe("x,y");
  });

  it("still passes primitives and nothing through unchanged", () => {
    const col: Column<Row> = { key: "meta", label: "Meta" };
    expect(valueOf(col, { name: "a", meta: 3 })).toBe(3);
    expect(valueOf(col, { name: "a", meta: "s" })).toBe("s");
    expect(valueOf(col, { name: "a", meta: null })).toBeNull();
    expect(valueOf(col, { name: "a" })).toBeUndefined();
  });

  it("does not throw on a circular object", () => {
    const col: Column<Row> = { key: "meta", label: "Meta" };
    const loop: Record<string, unknown> = { a: 1 };
    loop.self = loop;
    expect(() => valueOf(col, { name: "a", meta: loop })).not.toThrow();
  });

  it("the download keeps the structure of an object field", () => {
    const rows: Row[] = [{ name: "a", meta: { owner: "x" } }];
    expect(JSON.parse(toJson(COLS, rows))[0].meta).toBe('{"owner":"x"}');
    expect(toCsv(COLS, rows)).toContain('"{""owner"":""x""}"');
    expect(toCsv(COLS, rows)).not.toContain("[object Object]");
  });

  it("the screen path shows the structure, not [object Object]", () => {
    const col: Column<Row> = { key: "meta", label: "Meta" };
    expect(cellText(valueOf(col, { name: "a", meta: { owner: "x" } }))).toBe('{"owner":"x"}');
  });
});

describe("sorting and filtering rows", () => {
  type R = { name: string; n: number | null; at?: string };
  const cols: Column<R>[] = [{ key: "name", label: "Name" }, { key: "n", label: "N", num: true }, { key: "at", label: "When", value: (r) => (r.at ? "a while ago" : null), sort: (r) => r.at }, { key: "act", label: "", sort: false }];
  const rows: R[] = [{ name: "#10", n: 2, at: "2026-12-02" }, { name: "#9", n: null }, { name: "alpha", n: 30, at: "2026-12-01" }, { name: "Beta", n: 2, at: "2026-12-03" }];
  const names = (out: R[]) => out.map((r) => r.name);

  it("orders numbers by size and words with their digits read as numbers, any case", () => {
    expect(names(sortRows(cols, rows, { key: "name", dir: "asc" }))).toEqual(["#9", "#10", "alpha", "Beta"]);
    expect(names(sortRows(cols, rows, { key: "n", dir: "desc" }))).toEqual(["alpha", "#10", "Beta", "#9"]);
  });
  it("keeps rows with nothing in the column last both ways, and ties in the order they came", () => {
    expect(names(sortRows(cols, rows, { key: "n", dir: "asc" }))).toEqual(["#10", "Beta", "alpha", "#9"]);
    expect(names(sortRows(cols, rows, { key: "at", dir: "desc" }))).toEqual(["Beta", "#10", "alpha", "#9"]);
  });
  it("sorts by the column's own sort value where it has one, and not at all by a column that can't be sorted", () => {
    expect(names(sortRows(cols, rows, { key: "at", dir: "asc" }))).toEqual(["alpha", "#10", "Beta", "#9"]);
    for (const sort of [null, { key: "act", dir: "asc" }, { key: "gone", dir: "asc" }] as const) expect(sortRows(cols, rows, sort)).toEqual(rows);
    expect(sortRows(cols, rows, null)).not.toBe(rows);
  });
  it("turns a heading through its two directions and back to the given order, figures largest first", () => {
    const [name, n] = [cols[0]!, cols[1]!];
    expect(turnSort(null, name)).toEqual({ key: "name", dir: "asc" });
    expect(turnSort({ key: "name", dir: "asc" }, name)).toEqual({ key: "name", dir: "desc" });
    expect(turnSort({ key: "name", dir: "desc" }, name)).toBeNull();
    expect(turnSort({ key: "name", dir: "desc" }, n)).toEqual({ key: "n", dir: "desc" });
    expect(turnSort({ key: "n", dir: "desc" }, n)).toEqual({ key: "n", dir: "asc" });
    expect(turnSort({ key: "n", dir: "asc" }, n)).toBeNull();
  });
  it("keeps the rows holding every word typed, in any column and any case", () => {
    expect(names(filterRows(cols, rows, "  BETA "))).toEqual(["Beta"]);
    expect(names(filterRows(cols, rows, "a 30"))).toEqual(["alpha"]);
    expect(names(filterRows(cols, rows, "while #1"))).toEqual(["#10"]);
    expect(filterRows(cols, rows, " ")).toEqual(rows);
    expect(filterRows(cols, rows, "nothing")).toEqual([]);
  });
  it("opens a column the way it says: a level or a bar most first, whatever it holds", () => {
    const level: Column<R> = { key: "name", label: "Severity", first: "desc" };
    expect(turnSort(null, level)).toEqual({ key: "name", dir: "desc" });
    expect(turnSort({ key: "name", dir: "desc" }, level)).toEqual({ key: "name", dir: "asc" });
    expect(turnSort({ key: "name", dir: "asc" }, level)).toBeNull();
    expect(turnSort(null, { key: "n", label: "N", num: true, first: "asc" })).toEqual({ key: "n", dir: "asc" });
  });
  it("finds a row by the words its column says the screen shows, by yes and no, and by a code in plain words", () => {
    type P = { ref: string; title: string; done: boolean; status: string };
    const prs: P[] = [{ ref: "a#1", title: "Fix the pager", done: true, status: "in_progress" }, { ref: "a#2", title: "Sort by level", done: false, status: "open" }];
    const pc: Column<P>[] = [{ key: "ref", label: "PR", search: (p) => p.title }, { key: "done", label: "Done" }, { key: "status", label: "Status" }];
    const refs = (q: string) => filterRows(pc, prs, q).map((p) => p.ref);
    expect(refs("pager")).toEqual(["a#1"]);
    expect(refs("yes")).toEqual(["a#1"]);
    expect(refs("no")).toEqual(["a#2"]);
    expect(refs("true")).toEqual([]);
    expect(refs("in progress")).toEqual(["a#1"]);
    expect(refs("in_progress")).toEqual(["a#1"]);
    expect(filterRows([pc[0]!].map((c) => ({ ...c, search: undefined })), prs, "pager")).toEqual([]);
  });
});
