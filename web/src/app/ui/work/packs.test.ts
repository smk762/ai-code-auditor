import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

const useApiMock = vi.fn();
vi.mock("@/lib/api", () => ({
  useApi: (...args: unknown[]) => useApiMock(...args),
}));
vi.mock("@/components/Handoff", () => ({
  HandoffBox: () => null,
  useHandoff: () => ({ state: { open: false }, handOff: vi.fn(), close: vi.fn() }),
}));

import { PackPanel } from "./packs";

function renderPack(overrides: Record<string, unknown>) {
  useApiMock.mockReturnValue({
    error: null,
    data: {
      brief_html: "",
      pack: {
        id: "pack-ai-code-auditor-world",
        title: "World model",
        kind: "world_model",
        kind_label: "World model",
        severity: "INFO",
        score: 1,
        status: "open",
        group: "todo",
        status_updated_at: "",
        path: "",
        line: 0,
        draft_pr_url: "",
        finding_class: "",
        class_parent: "",
        class_exception: false,
        repo: "ai-code-auditor",
        detected_at: "",
        ...overrides,
      },
    },
  });
  return renderToStaticMarkup(createElement(PackPanel, { id: String(overrides.id ?? "pack-ai-code-auditor-world") }));
}

describe("PackPanel hand-off visibility", () => {
  it("hides the hand-off button for open world_model reference packs", () => {
    const html = renderPack({ kind: "world_model", status: "open" });
    expect(html).not.toContain("Hand this pack to an agent");
  });

  it("shows the hand-off button for open work packs", () => {
    const html = renderPack({ id: "pack-ai-code-auditor-abc", kind: "nightly", status: "open" });
    expect(html).toContain("Hand this pack to an agent");
  });
});
