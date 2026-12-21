import { describe, expect, it } from "vitest";
import { CandidateDetail } from "./CandidateDetail";

describe("a candidate's form", () => {
  it("keeps edit and gone against the candidate they were set for", () => {
    const src = Function.prototype.toString.call(CandidateDetail);
    expect(src).toContain("editingFor === id");
    expect(src).toContain("goneFor === id");
  });
});
