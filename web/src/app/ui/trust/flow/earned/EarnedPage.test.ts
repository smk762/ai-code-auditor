import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

describe("earned flow key swatch styles", () => {
  it("does not override the flow-key run swatch with a bare text-secondary background", () => {
    const css = readFileSync(join(__dirname, "earned.css"), "utf8");
    expect(css).not.toMatch(/\.flow-key i\.e-run\s*\{\s*background:\s*var\(--text-secondary\);\s*\}/);
  });
});
