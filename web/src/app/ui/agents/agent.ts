import { neutral, series, type Token } from "@/lib/palette";
import { modelToken } from "../usage/format";

/** An agent's colour is its model's, the same slot the spend pages give it, so it keeps it on every chart; an agent
 *  whose model has none (and the shared token) is grey. An agent is "tool:model". */
export const agentToken = (agent: string | null | undefined): Token => modelToken((agent ?? "").split(":").at(-1) ?? "");

/** A colour for each of the agents drawn together. One whose model has a colour keeps it; the others take the
 *  palette's free slots in name order, so two agents on one chart are never both grey. Past the palette, grey. */
export function agentTokens(agents: readonly string[]): Record<string, Token> {
  const known = Object.fromEntries(agents.map((a) => [a, agentToken(a)]).filter(([, t]) => t !== neutral()));
  const taken = new Set(Object.values(known));
  const free = Array.from({ length: 8 }, (_, i) => series(i)).filter((t) => !taken.has(t));
  const rest = [...agents].filter((a) => !(a in known)).sort();
  return { ...known, ...Object.fromEntries(rest.map((a, i) => [a, free[i] ?? neutral()])) };
}
