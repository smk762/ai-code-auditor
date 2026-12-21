import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

// A tap on the tooltip text blurs the icon button. The span cannot take focus, so relatedTarget is null (or the
// document body). That blur used to call setOpen(false) and close a tip a click had kept open.

type NodeLike = { nodeType: number; ownerDocument?: { body?: NodeLike; documentElement?: NodeLike } | null };

function node(ownerDocument: NodeLike["ownerDocument"] = null): NodeLike {
  return { nodeType: 1, ownerDocument };
}

describe("InfoTip", () => {
  it("stays open when a click-kept tip's text is tapped", async () => {
    const src = readFileSync(new URL("./InfoTip.tsx", import.meta.url), "utf8");
    expect(src).toContain("onBlur={(e) => { setOpen((o) => openAfterBlur(o, e.relatedTarget, wrap.current)); }}");
    expect(src).not.toContain("onBlur={() => setOpen(false)}");

    const { openAfterBlur } = await import("./InfoTip");
    const body = node();
    const root = node();
    const doc = { body, documentElement: root };
    body.ownerDocument = doc;
    root.ownerDocument = doc;
    const inside = node(doc);
    const outside = node(doc);
    const wrap = { contains: (n: Node) => n === (inside as unknown as Node) };
    const asTarget = (n: NodeLike) => n as unknown as EventTarget;

    // Focus drops onto the page: a click-kept tip stays, a hover/focus peek still closes.
    expect(openAfterBlur("kept", null, wrap)).toBe("kept");
    expect(openAfterBlur("kept", asTarget(body), wrap)).toBe("kept");
    expect(openAfterBlur("kept", asTarget(root), wrap)).toBe("kept");
    expect(openAfterBlur("peek", null, wrap)).toBe(false);
    expect(openAfterBlur(false, null, wrap)).toBe(false);
    // Tabbing to another control closes it; focus moving inside the tip does not.
    expect(openAfterBlur("kept", asTarget(outside), wrap)).toBe(false);
    expect(openAfterBlur("peek", asTarget(inside), wrap)).toBe("peek");
  });
});
