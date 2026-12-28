import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const web = join(import.meta.dirname, "..");

describe("the eslint config", () => {
  const config = readFileSync(join(web, "eslint.config.mjs"), "utf8");
  const component = readFileSync(join(web, "src/components/Markdown.tsx"), "utf8");

  const markdownExemption = /files:\s*\[\s*"src\/components\/Markdown\.tsx"\s*\][^}]*"no-restricted-syntax":\s*"off"/;

  it("exempts <Markdown> from the dangerouslySetInnerHTML ban in the config itself", () => {
    expect(config).toMatch(markdownExemption);
  });

  it("does not find an exemption in a different config block", () => {
    const configWithExemptionInAnotherBlock = `
      { files: ["src/components/Markdown.tsx"], rules: {} },
      { rules: { "no-restricted-syntax": "off" } },
    `;

    expect(configWithExemptionInAnotherBlock).not.toMatch(markdownExemption);
  });

  it("keeps the ban on everywhere else", () => {
    expect(config).toMatch(/selector: "JSXAttribute\[name\.name='dangerouslySetInnerHTML'\]"/);
  });

  it("leaves Markdown.tsx no inline disable to lean on", () => {
    expect(component).not.toMatch(/eslint-disable/);
  });
});
