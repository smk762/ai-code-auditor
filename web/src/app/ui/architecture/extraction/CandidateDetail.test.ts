import { expect, it, vi } from "vitest";

const { slots, api, resetCursor, advance } = vi.hoisted(() => {
  let cursor = 0;
  return {
    slots: [] as Array<{ value: unknown }>,
    api: { id: "first" },
    resetCursor: () => { cursor = 0; },
    advance: () => cursor++,
  };
});

vi.mock("react", async () => {
  const actual = await vi.importActual<typeof import("react")>("react");
  return {
    ...actual,
    useId: () => "test-id",
    useState: (initial: unknown): [unknown, (next: unknown) => void] => {
      const index = advance();
      slots[index] ??= { value: initial };
      return [slots[index]!.value, (next: unknown) => {
        slots[index]!.value = typeof next === "function"
          ? (next as (value: unknown) => unknown)(slots[index]!.value)
          : next;
      }];
    },
  };
});

vi.mock("@/lib/api", () => ({
  useApi: () => ({ data: { candidate: candidate(api.id), default_target: "target", repos: [] }, error: "", reload: async () => {} }),
  send: vi.fn(), get: vi.fn(),
}));
vi.mock("@/components/Handoff", () => ({
  useHandoff: () => ({ state: { busy: false, open: false }, close: () => {}, handOff: async () => {} }),
  HandoffBox: () => null,
}));
vi.mock("@/components/marks", () => ({ Meter: () => null }));
vi.mock("@/components/ui", () => ({ Badge: () => null, InfoTip: () => null, StaleNote: () => null, Waiting: () => null }));
vi.mock("../parts", () => ({
  AUTH_HINT: "", canHandOff: () => false, isThere: async () => false, leaveFieldFirst: () => {},
  PackLink: () => null, RepoLink: () => null, Said: () => null,
  useSave: () => ({ busy: false, error: "", said: null, refuse: () => {}, save: async (_message: string, write: () => Promise<unknown>) => { await write(); return true; } }),
}));

import { send } from "@/lib/api";
import { CandidateDetail } from "./CandidateDetail";

type Node = { type?: unknown; props?: { children?: unknown; onClick?: () => unknown } };

function candidate(id: string) {
  return { id, title: id, priority: "low", domain: "test", reported: true,
    decision: { status: "approved", decided_at: "today", target_repo: "target", target_module: "", note: "" },
    pack: null, left: null, copies: 1, score: 0.5, copy_risk: null,
    repos: [], rationale: [], risks: [], units: [] };
}
function render(id: string): unknown { api.id = id; resetCursor(); return CandidateDetail({ id }); }
function text(node: unknown): string {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(text).join("");
  if (typeof node === "object" && "props" in node) return text((node as Node).props?.children);
  return "";
}
function button(tree: unknown, label: string): Node | null {
  if (tree == null || typeof tree !== "object") return null;
  if (Array.isArray(tree)) { for (const child of tree) { const found = button(child, label); if (found) return found; } return null; }
  const node = tree as Node;
  if (node.type === "button" && text(node.props?.children) === label) return node;
  return button(node.props?.children, label);
}
// A function prop anywhere under the tree: the edit form is a child component, so its buttons are not in `children`.
function prop(tree: unknown, name: string): (() => unknown) | null {
  if (tree == null || typeof tree !== "object") return null;
  if (Array.isArray(tree)) { for (const child of tree) { const found = prop(child, name); if (found) return found; } return null; }
  const props: Record<string, unknown> | undefined = (tree as { props?: Record<string, unknown> }).props;
  if (!props) return null;
  if (typeof props[name] === "function") return props[name] as () => unknown;
  for (const value of Object.values(props)) { const found = prop(value, name); if (found) return found; }
  return null;
}

it("keeps edit and gone against the candidate they were set for", async () => {
  let first = render("first");
  button(first, "Edit")?.props?.onClick?.();
  expect(button(render("second"), "Edit")).not.toBeNull();

  first = render("first");
  const cancel = prop(first, "cancel");
  expect(cancel).not.toBeNull();
  cancel?.();
  first = render("first");
  const withdraw = button(first, "Withdraw");
  expect(withdraw).not.toBeNull();
  withdraw?.props?.onClick?.();
  await new Promise((done) => setTimeout(done, 0));

  expect(send).toHaveBeenCalledWith("delete", "/audit/extraction/{candidate_id}/decision", { path: { candidate_id: "first" } });
  expect(button(render("first"), "Edit")).toBeNull();
  const second = render("second");
  expect(button(second, "Edit")).not.toBeNull();
  expect(button(second, "Withdraw")).not.toBeNull();
});
