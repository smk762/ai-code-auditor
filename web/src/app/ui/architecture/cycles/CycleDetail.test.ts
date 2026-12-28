import { expect, it, vi } from "vitest";

// The way in is POST /audit/cycles/{cycle_id}/decision. decide() used to treat a saved approval
// with no pack_id as a dismissal. Hooks are stubbed so the component can be called and that
// callback reached; this file does not render.
const api = vi.hoisted(() => ({
  send: vi.fn(),
  reload: vi.fn(async () => {}),
  said: null as unknown,
  data: {
    id: "cyc-1", repo: "demo", members: ["a", "b"], edges: [], cuts: [], reported: true,
    was: null, decision: null, proposal: null as unknown, note_min: 8, pack: null,
  },
}));

vi.mock("react", async () => {
  const actual = await vi.importActual<typeof import("react")>("react");
  return {
    ...actual,
    useState: (init: unknown) => [typeof init === "function" ? (init as () => unknown)() : init, () => {}],
    useRef: (init: unknown) => ({ current: init }),
    useCallback: (fn: unknown) => fn,
  };
});

vi.mock("@/lib/api", () => ({
  useApi: () => ({
    data: api.data,
    error: "",
    loading: false,
    reload: api.reload,
  }),
  send: (...args: unknown[]) => api.send(...args),
  get: vi.fn(),
}));

vi.mock("@/components/Handoff", () => ({
  useHandoff: () => ({ state: { busy: false, open: false }, close: () => {}, handOff: async () => {} }),
  HandoffBox: () => null,
}));

vi.mock("@/components/ui", () => ({
  Badge: () => null,
  StaleNote: () => null,
  Waiting: () => null,
}));

vi.mock("../parts", () => ({
  AUTH_HINT: "",
  canHandOff: () => false,
  isThere: async () => true,
  leaveFieldFirst: () => {},
  PackLink: () => null,
  RepoLink: () => null,
  Said: () => null,
  useSave: () => ({
    busy: false,
    error: "",
    said: null,
    refuse: () => {},
    save: async (_failed: string, write: () => Promise<unknown>) => {
      api.said = await write();
      return true;
    },
  }),
}));

import { CycleDetail } from "./CycleDetail";

type Given = { status: "approved" | "dismissed"; note: string };

function findDecide(node: unknown): ((g: Given) => Promise<void>) | null {
  if (node == null || typeof node !== "object") return null;
  if (Array.isArray(node)) {
    for (const kid of node) {
      const found = findDecide(kid);
      if (found) return found;
    }
    return null;
  }
  const props = (node as { props?: { decide?: unknown; children?: unknown } }).props;
  if (!props) return null;
  if (typeof props.decide === "function") return props.decide as (g: Given) => Promise<void>;
  return findDecide(props.children);
}

function textOf(node: unknown): string {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(textOf).join("");
  if (typeof node === "object" && "props" in node) return textOf((node as { props?: { children?: unknown } }).props?.children);
  return "";
}

function hrefOf(node: unknown): string | null {
  if (node == null || typeof node !== "object") return null;
  if (Array.isArray(node)) {
    for (const kid of node) {
      const found = hrefOf(kid);
      if (found) return found;
    }
    return null;
  }
  const props = (node as { props?: { href?: unknown; children?: unknown } }).props;
  if (!props) return null;
  if (typeof props.href === "string") return props.href;
  return hrefOf(props.children);
}

async function decide(status: Given["status"], out: { pack_id: string | null; status: string | null }): Promise<unknown> {
  api.send.mockResolvedValue({ decision: status, id: "cyc-1", ...out });
  api.said = null;
  const tree = CycleDetail({ id: "cyc-1" });
  const go = findDecide(tree);
  if (!go) throw new Error("decision form was not shown");
  await go({ status, note: "move the real dependency" });
  return api.said;
}

it("reports an approval with no pack as approved, and links a pack only when one was saved", async () => {
  const none = await decide("approved", { pack_id: null, status: null });
  expect(textOf(none)).toBe("Approved cyc-1");
  expect(textOf(none)).not.toContain("Dismissed");
  expect(hrefOf(none)).toBeNull();

  const packed = await decide("approved", { pack_id: "pack-9", status: "open" });
  expect(textOf(packed)).toBe("Approved: pack pack-9 is open");
  expect(hrefOf(packed)).toBe("/ui/packs/pack-9");

  const dismissed = await decide("dismissed", { pack_id: null, status: null });
  expect(textOf(dismissed)).toBe("Dismissed cyc-1");
  expect(hrefOf(dismissed)).toBeNull();
});

/** Every value given to a `note` control in the tree, rendering through any component function met on the way. */
function notes(node: unknown): string[] {
  const out: string[] = [];
  const walk = (n: unknown): void => {
    if (n == null || typeof n !== "object") return;
    if (Array.isArray(n)) { for (const kid of n) walk(kid); return; }
    const el = n as { type?: unknown; props?: Record<string, unknown> };
    const props = el.props;
    if (!props) return;
    if (props.name === "note" && "defaultValue" in props) out.push(String(props.defaultValue ?? ""));
    if (typeof el.type === "function") {
      try { walk((el.type as (p: unknown) => unknown)(props)); } catch { /* a component we can't call: its children aren't reached */ }
    }
    walk(props.children);
  };
  walk(node);
  return out;
}

it("fills the note box only from a fresh offered proposal, never an out-of-date one", () => {
  const p = {
    author: "agent", verdict: "fix", confidence: "high", at: "2026-01-01T00:00:00Z",
    note: "move the real dependency", why: "", edges_key: "k", remove: [], add: [], repo: "demo",
    stale: true, offered: true,  // written for other imports than the cycle has now
  };
  api.data.proposal = p;
  expect(notes(CycleDetail({ id: "cyc-1" }))).toEqual([""]);

  api.data.proposal = { ...p, stale: false };
  expect(notes(CycleDetail({ id: "cyc-1" }))).toEqual(["move the real dependency"]);
});
