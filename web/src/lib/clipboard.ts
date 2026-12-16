"use client";
// Copying from one click. Safari and Firefox drop the click's permission across an await, so a copy of text that is
// still being fetched must start the clipboard write first (#283).

/** Copy a textarea's text. The clipboard API needs https or localhost; over plain http on the LAN this falls back to
 *  selecting the text and execCommand. */
export async function copyFrom(el: HTMLTextAreaElement): Promise<boolean> {
  el.focus();
  el.select();
  try {
    await navigator.clipboard.writeText(el.value);
    return true;
  } catch {
    try { return document.execCommand("copy"); } catch { return false; }
  }
}

/** Start copying text that is still on its way. Call it in the click handler, before any await. False when this
 *  browser can't; then fall back to copyFrom once the text is shown. */
export function copyLater(text: Promise<string>): Promise<boolean> {
  text.catch(() => {}); // the caller reports the failure
  if (typeof ClipboardItem === "undefined" || !navigator.clipboard?.write) return Promise.resolve(false);
  try {
    const blob = text.then((t) => new Blob([t], { type: "text/plain" }));
    blob.catch(() => {});
    return navigator.clipboard.write([new ClipboardItem({ "text/plain": blob })]).then(() => true, () => false);
  } catch {
    return Promise.resolve(false);
  }
}
