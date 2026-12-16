"use client";
// The sign-in prompt, asked for from any request and shown by <TokenPrompt> in the shell.

export type Ask = { message: string; done: (token: string | null) => void };
let show: ((ask: Ask) => void) | null = null;
let open: Promise<string | null> | null = null;

export function onAsk(fn: ((ask: Ask) => void) | null) { show = fn; }

/** Ask for the token: the string, or null when cancelled. Two requests refused at once share one prompt. */
export function askToken(message: string): Promise<string | null> {
  if (!show) return Promise.resolve(null);
  const ui = show;
  open ??= new Promise<string | null>((resolve) => ui({ message, done: resolve })).finally(() => { open = null; });
  return open;
}
