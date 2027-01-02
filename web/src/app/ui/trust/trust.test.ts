import { along, scaleTop } from "./gates/bullet";
import { describe, expect, it } from "vitest";
import { STATIC } from "../../../../routes.mjs";
import { agentLine, cameBackAs, daysAhead, epicNeeds, gateNumber, pct, pct1, personLine, prName, reading, signed, usd, waitingFor } from "./fmt";
import { ACTIVITY_SECTIONS, movedTo, POLICY_SECTIONS, TRUST_SECTIONS, unitHash } from "./sections";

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
  const c = { judge_after: "2026-01-20T00:00:00Z", give_up_after: "2026-03-01", before: { min_n: 40 }, unjudgeable: "" };
  it("is work, a run or a date", () => {
    expect(waitingFor({ ...c, window: "since_change" })).toBe("40 resolutions since it, after 2026-01-20, by 2026-03-01");
    expect(waitingFor({ ...c, window: "since_change", before: {} })).toBe("enough resolutions since it, after 2026-01-20, by 2026-03-01");
    expect(waitingFor({ ...c, window: "point", give_up_after: null })).toBe("a run after it, after 2026-01-20");
    expect(waitingFor({ ...c, window: "date" })).toBe("after 2026-01-20");
    expect(waitingFor({ ...c, window: "manual", unjudgeable: "recorded without --n" })).toBe("can't get a verdict: recorded without --n");
  });
});

describe("the epic", () => {
  it("names every part that doesn't hold, the gates not built included", () => {
    const exit = (gates: boolean, metrics: boolean) => ({ gates_two_weeks: { met: gates }, metrics_four_weeks: { met: metrics } });
    expect(epicNeeds(exit(false, false), 0)).toBe("gates green two weeks running and numbers no worse over four weeks");
    expect(epicNeeds(exit(true, true), 2)).toBe("2 gates built");
    expect(epicNeeds(exit(true, true), 0)).toBe("");
  });
});

describe("a grant's expiry", () => {
  it("is a real time whatever is typed", () => {
    const now = Date.parse("2026-01-10T12:00:00Z");
    expect(daysAhead("7", now)).toBe("2026-01-17T12:00:00.000Z");
    for (const typed of ["", "-3", "x"]) expect(daysAhead(typed, now)).toBe("2026-01-10T12:00:00.000Z");
    for (const typed of ["99999999999", "1e400"]) expect(Number.isNaN(Date.parse(daysAhead(typed, now)))).toBe(false);
  });
});

describe("the copied lines", () => {
  it("name the token's variable, never a token, and quote the body for a shell", () => {
    expect(agentLine("/audit/autonomy/merge", { repo: "it's", pr: 4 })).toBe(
      `curl -s -X POST "$AI_AUDIT_PUBLIC_BASE_URL/audit/autonomy/merge" -H 'Content-Type: application/json' -H "X-API-Token: $AI_AUDIT_AGENT_TOKEN" -H "X-Audit-Agent: <your listed agent id>" -d '{"repo":"it'\\''s","pr":4}'`);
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
    for (const to of [...Object.values(TRUST_SECTIONS), ...Object.values(POLICY_SECTIONS), ...Object.values(ACTIVITY_SECTIONS)]) expect(STATIC).toContain(to.split("#")[0]);
    expect(movedTo(TRUST_SECTIONS, "#tagging")).toBe("/ui/trust/policy/tag-grants#tag-grants-head");
    expect(movedTo(ACTIVITY_SECTIONS, "#prs")).toBe("/ui/prs/agents#prs");
    expect(movedTo(ACTIVITY_SECTIONS, "#recur")).toBeNull(); // on the gates, where the old address leads
    expect(movedTo(POLICY_SECTIONS, "#grants")).toBe("/ui/trust/policy/merge-grants#grants");
    expect(movedTo(TRUST_SECTIONS, "#gates-card")).toBe("/ui/trust/gates#gates");
    expect(movedTo(POLICY_SECTIONS, "#tag-form")).toBe("/ui/trust/policy/tag-grants#tag-line");
    for (const stays of ["#ranks-card", "#constructor", "", "#unlocks"]) {
      expect(movedTo(TRUST_SECTIONS, stays)).toBeNull();
      expect(movedTo(POLICY_SECTIONS, stays)).toBeNull();
    }
    expect(unitHash("claude-code:opus/LOW")).toBe("#unit-claude-code_opus_LOW");
  });
});

describe("a gate's scale", () => {
  it("ends at a round number past everything drawn, and at 100% at most for a share", () => {
    expect(scaleTop({ value: 0.054, threshold: 0.05, interval: [0.0327, 0.0839] })).toBe(0.15);
    expect(scaleTop({ value: 0.8, threshold: 0.9, interval: [0.56, 0.94] })).toBe(1);
    expect(scaleTop({ value: 0, threshold: 0, interval: null })).toBe(0.02);
    expect(scaleTop({ value: 12, threshold: 40 })).toBe(50);
    expect(scaleTop({ value: null, threshold: 40 })).toBe(50);
    expect(scaleTop({ value: 900, threshold: 40 })).toBe(2000);
  });

  it("keeps every mark on the scale", () => {
    expect(along(0.05, 0.1)).toBe(50);
    expect(along(5, 0.1)).toBe(100);
    expect(along(-1, 0.1)).toBe(0);
    expect(along(1, 0)).toBe(0);
  });
});
