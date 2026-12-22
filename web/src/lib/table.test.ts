import { describe, expect, it } from "vitest";
import { toCsv, toJson } from "./export";
import { cellText, type Column, valueOf } from "./table";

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
