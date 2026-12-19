import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { int } from "@/lib/format";
import { Pager } from "./Pager";

function markup(offset: number, limit: number, total: number): string {
  return renderToStaticMarkup(createElement(Pager, { offset, limit, total, go: () => {} }));
}

describe("Pager", () => {
  it("does not invert the range when the offset is past the end of the data", () => {
    // A stored offset can outlive the list (a row deleted, a filter applied). Start is offset+1 and the
    // end is min(total, offset+limit), which used to read "101–90 of 90".
    const html = markup(100, 10, 90);
    expect(html).toContain(`0 of ${int(90)}`);
    expect(html).not.toContain(`${int(101)}–${int(90)}`);
    // Landing exactly on the total is also an empty page: "91–90 of 90".
    const exact = markup(90, 10, 90);
    expect(exact).toContain(`0 of ${int(90)}`);
    expect(exact).not.toContain(`${int(91)}–${int(90)}`);
  });

  it("keeps a normal page range", () => {
    expect(markup(0, 10, 90)).toContain(`1–${int(10)} of ${int(90)}`);
    expect(markup(80, 10, 90)).toContain(`${int(81)}–${int(90)} of ${int(90)}`);
    expect(markup(0, 100, 90)).toBe("");
  });
});
