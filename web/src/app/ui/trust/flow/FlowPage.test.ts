import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

type Rank = { agent: string; tier: string; rank: string };
type Units = {
  units?: { unit: string; rank: string; badges: unknown[] }[];
  no_history?: { agent: string; tier: string; rank: string }[];
};
type Standings = (units: Units | undefined, ranks: Rank[]) => Map<string, { rank: string }>;

/** `unitOf` from FlowPage.tsx, types stripped so `new Function` can run it. A stub would hide a key-format change. */
function unitOfFrom(src: string): string {
  const start = src.search(/(?:export )?const unitOf = /);
  if (start < 0) throw new Error("unitOf is missing from FlowPage.tsx");
  const open = src.indexOf("(", start);
  const close = src.indexOf(")", open);
  const arrow = src.indexOf("=>", close);
  const semi = src.indexOf(";", arrow);
  if (open < 0 || close < 0 || arrow < 0 || semi < 0) throw new Error("unitOf body is missing from FlowPage.tsx");
  const params = src.slice(open, close + 1).replace(/:\s*[^,)]+/g, "");
  const body = src.slice(arrow + 2, semi).trim();
  return `const unitOf = ${params} => ${body};`;
}

/** Load `standings` from FlowPage.tsx so the test runs on dev, where the helper is not exported. */
function loadStandings(): Standings {
  const src = readFileSync(new URL("./FlowPage.tsx", import.meta.url), "utf8");
  const start = src.search(/(?:export )?const standings = /);
  if (start < 0) throw new Error("standings is missing from FlowPage.tsx");
  const arrow = src.indexOf("=>", start);
  const open = src.indexOf("new Map", arrow);
  const end = src.indexOf("]);", open);
  if (arrow < 0 || open < 0 || end < 0) throw new Error("standings body is missing from FlowPage.tsx");
  const expr = src.slice(arrow + 2, end + 2).replace(/ as const/g, "").replace(/new Map<[^>]+>/, "new Map");
  return new Function("units", "ranks", `${unitOfFrom(src)} return (${expr});`) as Standings;
}

function loadUnitOf(): (agent: string, tier: string) => string {
  const src = readFileSync(new URL("./FlowPage.tsx", import.meta.url), "utf8");
  return new Function(`${unitOfFrom(src)} return unitOf;`)() as (agent: string, tier: string) => string;
}

const ranks: Rank[] = [{ agent: "cursor:grok-4.7", tier: "MEDIUM", rank: "merge" }];

describe("flow standings", () => {
  it("keys a standing with FlowPage's unitOf", () => {
    const key = loadUnitOf()("cursor:grok-4.7", "MEDIUM");
    expect(key).toBe("cursor:grok-4.7/MEDIUM");
    expect(loadStandings()(undefined, ranks).get(key)?.rank).toBe("merge");
  });

  it("keeps the flow ranks when the units answer is missing", () => {
    const at = loadStandings()(undefined, ranks);
    expect(at.get("cursor:grok-4.7/MEDIUM")?.rank).toBe("merge");
  });

  it("lets the units answer override the flow rank", () => {
    const units: Units = {
      units: [{ unit: "cursor:grok-4.7/MEDIUM", rank: "pr", badges: [] }],
      no_history: [],
    };
    const at = loadStandings()(units, ranks);
    expect(at.get("cursor:grok-4.7/MEDIUM")?.rank).toBe("pr");
  });

  it("keeps the flow rank over no_history when units has no entry for the agent", () => {
    const units: Units = {
      units: [],
      no_history: [{ agent: "cursor:grok-4.7", tier: "MEDIUM", rank: "pr" }],
    };
    const at = loadStandings()(units, ranks);
    expect(at.get("cursor:grok-4.7/MEDIUM")?.rank).toBe("merge");
  });
});
