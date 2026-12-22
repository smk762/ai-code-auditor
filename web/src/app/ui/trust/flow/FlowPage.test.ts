import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

type Rank = { agent: string; tier: string; rank: string };
type Units = {
  units?: { unit: string; rank: string; badges: unknown[] }[];
  no_history?: { agent: string; tier: string; rank: string }[];
};
type Standings = (units: Units | undefined, ranks: Rank[]) => Map<string, { rank: string }>;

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
  const unitOf = "const unitOf = (agent, tier) => `${agent}/${tier}`;";
  return new Function("units", "ranks", `${unitOf}; return (${expr});`) as Standings;
}

const ranks: Rank[] = [{ agent: "cursor:grok-4.7", tier: "MEDIUM", rank: "merge" }];

describe("flow standings", () => {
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
});
