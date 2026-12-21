import { afterEach, describe, expect, test } from "vitest";
import { type Ask, askToken, onAsk } from "./token-prompt";

afterEach(() => onAsk(null));

/** Settles, or reports still-pending so an unsettled prompt fails the test instead of hanging it. */
function settled(p: Promise<string | null>, ms = 50): Promise<{ value: string | null } | { pending: true }> {
  return Promise.race([
    p.then((value) => ({ value })),
    new Promise<{ pending: true }>((resolve) => setTimeout(() => resolve({ pending: true }), ms)),
  ]);
}

function shown(asks: Ask[]): Ask {
  expect(asks).toHaveLength(1);
  const ask = asks[0];
  if (!ask) throw new Error("prompt was not shown");
  return ask;
}

describe("token prompt", () => {
  test("cancels a prompt the UI unmounts without answering, so the next ask is shown", async () => {
    const firstUi: Ask[] = [];
    onAsk((ask) => { firstUi.push(ask); });
    const first = askToken("need a token");
    expect(shown(firstUi).message).toBe("need a token");

    onAsk(null); // <TokenPrompt> cleanup: the host unmounted without calling done
    expect(await settled(first)).toEqual({ value: null });

    const secondUi: Ask[] = [];
    onAsk((ask) => { secondUi.push(ask); });
    const second = askToken("need a token again");
    shown(secondUi).done("secret");
    expect(await settled(second)).toEqual({ value: "secret" });
  });

  test("drops the open prompt when the handler is replaced, and ignores a late answer from the old UI", async () => {
    const oldUi: Ask[] = [];
    onAsk((ask) => { oldUi.push(ask); });
    const first = askToken("sign in");
    const nextUi: Ask[] = [];
    onAsk((ask) => { nextUi.push(ask); });
    expect(await settled(first)).toEqual({ value: null });
    expect(nextUi).toHaveLength(0);

    const again = askToken("sign in");
    const stale = shown(oldUi);
    const fresh = shown(nextUi);
    stale.done("stale");
    fresh.done("fresh");
    expect(await settled(again)).toEqual({ value: "fresh" });
  });

  test("two asks at once share one prompt, and no UI means cancelled", async () => {
    expect(await askToken("nobody home")).toBeNull();
    const asks: Ask[] = [];
    const ui = (ask: Ask) => { asks.push(ask); };
    onAsk(ui);
    onAsk(ui);
    const a = askToken("one");
    const b = askToken("two");
    expect(a).toBe(b);
    shown(asks).done("t");
    expect(await a).toBe("t");
    expect(await b).toBe("t");
  });
});
