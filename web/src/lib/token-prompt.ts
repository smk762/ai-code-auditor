"use client";
// The sign-in prompt, asked for from any request and shown by <TokenPrompt> in the shell.

export type Ask = { message: string; done: (token: string | null) => void };
let show: ((ask: Ask) => void) | null = null;
let open: Promise<string | null> | null = null;
let settle: ((token: string | null) => void) | null = null;

export function onAsk(fn: ((ask: Ask) => void) | null) {
  // Unmount or a new host never calls the previous done, so don't leave that ask hanging.
  if (fn !== show) settle?.(null);
  show = fn;
}

/** Ask for the token: the string, or null when cancelled. Two requests refused at once share one prompt. */
export function askToken(message: string): Promise<string | null> {
  if (!show) return Promise.resolve(null);
  if (open) return open;
  const ui = show;
  let resolveOpen: ((token: string | null) => void) | null = null;
  const pending = new Promise<string | null>((resolve) => { resolveOpen = resolve; });
  const done = (token: string | null) => {
    if (open !== pending) return;
    settle = null;
    open = null;
    resolveOpen?.(token);
  };
  settle = done;
  open = pending;
  ui({ message, done });
  return pending;
}
