import { expect, test } from "./mock";

// The page hands a reported search back through the address bar, a moment after the field reported it. These act in
// that moment: `then` runs right after the address changes, before the page is drawn again.
type Hooked = Window & { then?: ((box: HTMLInputElement) => void) | null; seen: string[]; type: (box: HTMLInputElement, more: string) => void };

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    const w = window as unknown as Hooked;
    w.seen = [];
    w.type = (box, more) => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(box, box.value + more);
      box.dispatchEvent(new InputEvent("input", { bubbles: true }));
    };
    const replace = history.replaceState.bind(history);
    history.replaceState = (...args) => {
      replace(...args);
      const then = w.then;
      w.then = null;
      if (then) queueMicrotask(() => then(document.activeElement as HTMLInputElement));
    };
  });
});

test("a letter typed as the search is reported stays in the field", async ({ page }) => {
  await page.goto("/ui/findings");
  const box = page.getByLabel("Search title or file");
  await box.click();
  await page.evaluate(() => {
    const w = window as unknown as Hooked;
    w.then = (el) => {
      w.type(el, "u");
      const look = () => { if (w.seen.at(-1) !== el.value) w.seen.push(el.value); setTimeout(look, 0); };
      look();
    };
  });
  await page.keyboard.type("q");
  await expect(page).toHaveURL(/q=qu$/);
  await expect(box).toHaveValue("qu");
  expect(await page.evaluate(() => (window as unknown as Hooked).seen)).toEqual(["qu"]); // never back to "q"
});

test("a filter cleared outside the field drops what it had not reported yet", async ({ page }) => {
  await page.goto("/ui/findings?q=queue");
  const box = page.getByLabel("Search title or file");
  await expect(box).toHaveValue("queue");
  await box.click();
  await page.keyboard.type("s");
  await page.evaluate(() => history.replaceState(null, "", "/ui/findings"));
  await expect(box).toHaveValue("");
  await page.waitForTimeout(400); // longer than the field waits before it reports
  await expect(box).toHaveValue("");
  await expect(page).toHaveURL(/\/ui\/findings$/);
});
