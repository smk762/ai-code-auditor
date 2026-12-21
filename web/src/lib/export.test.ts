import { describe, expect, it } from "vitest";
import { fileName, toCsv, toJson } from "./export";
import { cellText, type Column, valueOf } from "./table";

type Row = { name: string; cost: number | null; note?: string; ok?: boolean };
const COLS: Column<Row>[] = [
  { key: "name", label: "Name" },
  { key: "cost", label: "Spend, $", num: true, render: (r) => `$${r.cost}` },
  { key: "note", label: "Note" },
];
const BOM = "\uFEFF";
const lines = (csv: string) => csv.slice(1).split("\r\n");
/** The one cell of a one-column, one-row table. */
const cell = (v: string | number | boolean | null | undefined) => lines(toCsv([{ key: "v", label: "v", value: () => v }], [{}]))[1];

describe("toCsv", () => {
  it("starts with the UTF-8 mark, then the headings, then a line per row, each ended by CRLF", () => {
    const csv = toCsv(COLS, [{ name: "forge", cost: 12.5, note: "ok" }, { name: "lantern", cost: 0 }]);
    expect(csv).toBe(`${BOM}Name,"Spend, $",Note\r\nforge,12.5,ok\r\nlantern,0,\r\n`);
  });

  it("writes only the headings for no rows", () => {
    expect(toCsv(COLS, [])).toBe(`${BOM}Name,"Spend, $",Note\r\n`);
  });

  it("writes the column's value, never what the screen renders", () => {
    expect(lines(toCsv(COLS, [{ name: "a", cost: 1234.5 }]))[1]).toBe("a,1234.5,");
  });

  it("quotes a comma, a quote, a line break and outer spaces, and doubles the quote", () => {
    expect(cell("a,b")).toBe('"a,b"');
    expect(cell('say "hi"')).toBe('"say ""hi"""');
    expect(toCsv([{ key: "v", label: "v", value: () => "two\nlines" }], [{}])).toBe(`${BOM}v\r\n"two\nlines"\r\n`);
    expect(toCsv([{ key: "v", label: "v", value: () => "a\r\nb" }], [{}])).toBe(`${BOM}v\r\n"a\r\nb"\r\n`);
    expect(cell(" padded ")).toBe('" padded "');
    expect(cell("plain text; semi 'single'")).toBe("plain text; semi 'single'");
  });

  it("keeps other alphabets and emoji as they are", () => {
    expect(cell("naïve — 日本語 ✓")).toBe("naïve — 日本語 ✓");
  });

  it("writes nothing for nothing, and never the words null or undefined", () => {
    expect([cell(null), cell(undefined), cell(""), cell(NaN), cell(Infinity)]).toEqual(["", "", "", "", ""]);
    expect([cell(0), cell(false), cell(true)]).toEqual(["0", "false", "true"]);
  });

  it("makes text of a cell a spreadsheet would run as a formula", () => {
    expect(cell("=1+1")).toBe("'=1+1");
    expect(cell("+SUM(A1)")).toBe("'+SUM(A1)");
    expect(cell("-cmd|' /C calc'!A0")).toBe("'-cmd|' /C calc'!A0");
    expect(cell("@import")).toBe("'@import");
    expect(cell("\t=1")).toBe("'\t=1");
    expect(cell("\r=1")).toBe("\"'\r=1\"");
    expect(cell("  =HYPERLINK(\"http://x\")")).toBe("\"'  =HYPERLINK(\"\"http://x\"\")\"");
    expect(cell('=A1,"x"')).toBe('"\'=A1,""x"""');
  });

  it("neutralises a formula in a heading too", () => {
    expect(lines(toCsv([{ key: "v", label: "=cmd" }], []))[0]).toBe("'=cmd");
  });

  it("keeps a negative number a number, as a number or as plain digits", () => {
    expect(cell(-5)).toBe("-5");
    expect(cell(-0.25)).toBe("-0.25");
    expect(cell("-12.5")).toBe("-12.5");
    expect(cell("-12.5+1")).toBe("'-12.5+1");
    expect(cell("--5")).toBe("'--5");
    expect(cell("+5")).toBe("'+5");
  });

  it("leaves a dash inside a value alone", () => {
    expect(cell("pack-loop")).toBe("pack-loop");
    expect(cell("a@b")).toBe("a@b");
  });
});

describe("toJson", () => {
  it("is an array of objects keyed by column key, in column order, with null for nothing", () => {
    const out = JSON.parse(toJson(COLS, [{ name: "forge", cost: 12.5, note: "=1" }, { name: "lantern", cost: null }])) as unknown;
    expect(out).toEqual([{ name: "forge", cost: 12.5, note: "=1" }, { name: "lantern", cost: null, note: null }]);
    expect(Object.keys((out as object[])[0] ?? {})).toEqual(["name", "cost", "note"]);
  });

  it("writes a number that isn't one as null, and no rows as an empty list", () => {
    expect(JSON.parse(toJson([{ key: "v", label: "v", value: () => NaN }], [{}]))).toEqual([{ v: null }]);
    expect(toJson(COLS, [])).toBe("[]\n");
  });

  it("has the same columns and rows as the CSV", () => {
    const rows: Row[] = [{ name: "a", cost: 1 }, { name: "b", cost: 2, note: "x" }];
    const json = JSON.parse(toJson(COLS, rows)) as Record<string, unknown>[];
    const csv = lines(toCsv(COLS, rows));
    expect(json.length).toBe(csv.length - 2); // less the headings and the last line's end
    expect(json.map((o) => Object.values(o).map((v) => v ?? "").join(","))).toEqual(csv.slice(1, -1));
  });
});

describe("fileName", () => {
  const now = new Date(2026, 11, 3, 9, 30);
  it("is <page>-<table>-<day>.<ext>, the page from its address", () => {
    expect(fileName("/ui/usage/lanes", "daily", "csv", now)).toBe("usage-lanes-daily-2026-12-03.csv");
    expect(fileName("/ui/usage/lanes/", "Top hours", "json", now)).toBe("usage-lanes-top-hours-2026-12-03.json");
    expect(fileName("/", "runs", "csv", now)).toBe("overview-runs-2026-12-03.csv");
    expect(fileName("/ui", "runs", "csv", now)).toBe("overview-runs-2026-12-03.csv");
  });
  it("keeps only letters, digits and dashes: an id in the address can't name a path", () => {
    expect(fileName("/ui/runs/../../etc/passwd", "a/b\\c", "csv", now)).toBe("runs-etc-passwd-a-b-c-2026-12-03.csv");
  });
});

describe("a column", () => {
  it("reads the row's own field unless it has a value of its own", () => {
    expect(valueOf({ key: "name", label: "Name" }, { name: "forge" })).toBe("forge");
    expect(valueOf({ key: "x", label: "X", value: (r: { a: number }) => r.a * 2 }, { a: 2 })).toBe(4);
    expect(valueOf({ key: "missing", label: "M" }, { name: "forge" })).toBeUndefined();
    expect(valueOf({ key: "o", label: "O" }, { o: ["a", "b"] })).toBe("a,b");
  });
  it("shows nothing as a dash, never as 0", () => {
    expect([null, undefined, "", NaN].map(cellText)).toEqual(["—", "—", "—", "—"]);
    expect([0, true, false, "x"].map(cellText)).toEqual(["0", "yes", "no", "x"]);
  });
});
