import { describe, expect, it } from "vitest";
import { STATIC } from "../../../../routes.mjs";
import { agentLine, cameBackAs, gateNumber, pct, pct1, personLine, prName, reading, signed, usd, waitingFor } from "./fmt";
import { movedTo, POLICY_SECTIONS, TRUST_SECTIONS, unitHash } from "./sections";

describe("numbers", () => {
  it("rounds a rate at a glance, and keeps a tenth where it decides a gate", () => {
    expect([pct(0.0339), pct(0.5), pct(0), pct(null)]).toEqual(["3%", "50%", "0%", "—"]);
    expect([pct1(0.054), pct1(0.06), pct1(0), pct1(undefined)]).toEqual(["5.4%", "6%", "0%", "—"]);
  });
  it("reads a gate as a share or a count by its threshold", () => {
    expect([gateNumber(0.054, 0.05), gateNumber(12, 40), gateNumber(0, 0), gateNumber(null, 1)]).toEqual(["5.4%", "12", "0%", "—"]);
  });
  it("never shows an unknown spend as $0", () => {
    expect([usd(0), usd(1.256), usd(null), usd(null, "unknown")]).toEqual(["$0.00", "$1.26", "—", "unknown"]);
  });
  it("signs an effect and reads a metric's value", () => {
    expect([signed(0.03), signed(-0.04), signed(0), signed(0.123456), signed(null)]).toEqual(["+0.03", "-0.04", "0", "+0.1235", "—"]);
    expect([reading({ value: 0.12 }), reading({ value: 7 }), reading({}), reading(null)]).toEqual(["12%", "7", "—", "—"]);
  });
});

describe("what a change waits for", () => {
  const c = { judge_after: "2026-01-20T00:00:00Z", give_up_after: "2026-03-01", before: { min_n: 40 } };
  it("is work, a run or a date", () => {
    expect(waitingFor({ ...c, window: "since_change" })).toBe("40 resolutions since it, after 2026-01-20, by 2026-03-01");
    expect(waitingFor({ ...c, window: "since_change", before: {} })).toBe("enough resolutions since it, after 2026-01-20, by 2026-03-01");
    expect(waitingFor({ ...c, window: "point", give_up_after: null })).toBe("a run after it, after 2026-01-20");
    expect(waitingFor({ ...c, window: "date" })).toBe("after 2026-01-20");
  });
});

describe("the copied lines", () => {
  it("name the token's variable, never a token, and quote the body for a shell", () => {
    expect(agentLine("/audit/autonomy/merge", { repo: "it's", pr: 4 })).toBe(
      `curl -s -X POST "$AI_AUDIT_PUBLIC_BASE_URL/audit/autonomy/merge" -H 'Content-Type: application/json' -H "X-API-Token: $AI_AUDIT_AGENT_TOKEN" -d '{"repo":"it'\\''s","pr":4}'`);
    expect(personLine("/audit/autonomy/grants", { by: "Robin" }, "https://audit.test")).toBe(
      `curl -s -X POST -H "X-API-Token: $AI_AUDIT_API_TOKEN" -H 'Content-Type: application/json' -d '{"by":"Robin"}' "https://audit.test/audit/autonomy/grants"`);
  });
});

describe("links", () => {
  it("names a PR by repo and number, and finds the pack an issue came back as", () => {
    expect(prName("https://github.com/acme/forge/pull/12")).toBe("forge#12");
    expect(cameBackAs("pack pack-forge-00ab: Timeout again")).toEqual({ pack: "pack-forge-00ab", text: "Timeout again" });
    expect(cameBackAs("pack pack-forge-00ab")).toEqual({ pack: "pack-forge-00ab", text: "pack-forge-00ab" });
    expect(cameBackAs("scan 7 reports it")).toEqual({ pack: null, text: "scan 7 reports it" });
  });
  it("sends every old section to a page that exists", () => {
    for (const to of [...Object.values(TRUST_SECTIONS), ...Object.values(POLICY_SECTIONS)]) expect(STATIC).toContain(to.split("#")[0]);
    expect(movedTo(TRUST_SECTIONS, "#tagging")).toBe("/ui/trust/tagging#tagging");
    expect(movedTo(POLICY_SECTIONS, "#grants")).toBe("/ui/trust/policy/merge-grants#grants");
    for (const stays of ["#ranks-card", "#constructor", "", "#unlocks"]) {
      expect(movedTo(TRUST_SECTIONS, stays)).toBeNull();
      expect(movedTo(POLICY_SECTIONS, stays)).toBeNull();
    }
    expect(unitHash("claude-code:opus/LOW")).toBe("#unit-claude-code_opus_LOW");
  });
});
