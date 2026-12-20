import { expect, test } from "vitest";
import { type Alert, barText } from "./alerts";

const alert = (a: Partial<Alert>): Alert => ({ name: "services:x", kind: "service", level: "critical", text: "X is down", next_step: "", commands: [], affects: [], since: "", ...a });

test("the bar names the first thing that stops work, what it affects, and how many more there are", () => {
  expect(barText([alert({ affects: ["batch-review", "merge-poll"] }), alert({ kind: "job", text: "rest: its timer is off" })]))
    .toBe("X is down (affects batch-review, merge-poll) · and 1 more");
});

test("a failing check or a service jobs can do without raises no bar", () => {
  expect(barText([alert({ kind: "check" }), alert({ level: "warn" })])).toBe("");
  expect(barText([])).toBe("");
});
