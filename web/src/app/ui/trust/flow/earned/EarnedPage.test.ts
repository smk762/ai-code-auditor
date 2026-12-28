import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const hasBareTextSecondaryBackground = (css: string) => {
  const rules = /([^{}]+)\{([^{}]*)\}/g;
  let rule: RegExpExecArray | null;

  while ((rule = rules.exec(css)) !== null) {
    const selectors = rule[1]!.split(",").map((selector) => selector.trim());
    if (!selectors.includes(".flow-key i.e-run")) continue;

    const background = rule[2]!.match(/(?:^|;)\s*background\s*:\s*([^;}]*)/i);
    if (background?.[1]?.trim().replace(/\s*!important\s*$/i, "") === "var(--text-secondary)") {
      return true;
    }
  }

  return false;
};

describe("earned flow key swatch styles", () => {
  it("does not override the flow-key run swatch with a bare text-secondary background", () => {
    const css = readFileSync(join(__dirname, "earned.css"), "utf8");
    expect(hasBareTextSecondaryBackground(css)).toBe(false);
  });

  it("checks the background declaration when the rule has other declarations or selectors", () => {
    expect(
      hasBareTextSecondaryBackground(
        ".flow-key i.e-run, .other { width: 12px; background: var(--text-secondary) !important; }",
      ),
    ).toBe(true);
  });
});
