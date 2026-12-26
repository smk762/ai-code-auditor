// The API and CLI lines that do what the page's buttons do. They name the token's variable, never a value.

/** A value in single quotes for a shell line. */
export const quoted = (s: string) => `'${s.replace(/'/g, `'\\''`)}'`;

export type Issue = {
  tool: string; model: string; scope: "read" | "work" | "admin"; expires_days: number | null; label: string; note: string; confirm_admin: boolean;
};
export type Revoke = { agent: string; label: string; sha_prefix: string };

const HEADER = `-H "X-API-Token: $AI_AUDIT_API_TOKEN"`;
const post = (url: string, body?: unknown) =>
  `curl -s -X POST ${HEADER}${body === undefined ? "" : ` -H 'Content-Type: application/json' -d ${quoted(JSON.stringify(body))}`} ${quoted(url)}`;
const filled = (o: Record<string, unknown>) => Object.fromEntries(Object.entries(o).filter(([, v]) => v !== "" && v !== false));

export const listLine = (url: string) => `curl -s ${HEADER} ${quoted(url)}`;

export function issueLines(base: string, b: Issue): string[] {
  const flags = [
    `--agent ${quoted(b.model ? `${b.tool}:${b.model}` : b.tool)}`, `--scope ${b.scope}`,
    b.expires_days ? `--expires-days ${b.expires_days}` : "", b.label && `--label ${quoted(b.label)}`, b.note && `--note ${quoted(b.note)}`,
    b.scope === "admin" && b.confirm_admin ? "--confirm-admin" : "", "--suite-line",
  ];
  return [post(`${base}/audit/agents/tokens`, filled(b)), `ai-audit agent-token add ${flags.filter(Boolean).join(" ")}`];
}

export function revokeLines(base: string, b: Revoke): string[] {
  const flags = [b.agent && `--agent ${quoted(b.agent)}`, b.label && `--label ${quoted(b.label)}`, b.sha_prefix && `--sha ${quoted(b.sha_prefix)}`];
  return [post(`${base}/audit/agents/tokens/revoke`, filled(b)), `ai-audit agent-token revoke ${flags.filter(Boolean).join(" ")}`.trim()];
}

export const rotateLines = (base: string, sha: string): string[] =>
  [post(`${base}/audit/agents/tokens/${encodeURIComponent(sha)}/rotate`), `ai-audit agent-token rotate --sha ${quoted(sha)} --suite-line`];
