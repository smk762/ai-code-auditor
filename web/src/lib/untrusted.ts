// Text an agent reads too comes from the API inside an untrusted-data block (auditor/untrusted.py). A page shows the
// text itself, as plain text React escapes.

/** The text inside its block, with the block's own escapes undone; anything else as it is. */
export function unfence(text: string): string {
  const m = /^(`{3,})untrusted-repo-data\n([\s\S]*)\n\1$/.exec(text.trim());
  return (m ? (m[2] ?? "").replace(/^([ \t]*)\\(`{3,}|~{3,})/gm, "$1$2") : text).trim();
}
