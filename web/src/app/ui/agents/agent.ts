import { neutral, series, type Token } from "@/lib/palette";
import { modelToken } from "../usage/format";

/** An agent's colour is its model's, the same slot the spend pages give it, so it keeps it on every chart; an agent
 *  whose model has none (and the shared token) is grey. An agent is "tool:model". */
export const agentToken = (agent: string | null | undefined): Token => modelToken((agent ?? "").split(":").at(-1) ?? "");

/** A colour for each of the agents drawn together, no two the same. In name order, the first agent of a model keeps
 *  the model's colour; another agent of that model (the same model in another tool, or a second model of one family)
 *  and an agent whose model has none take the palette's free slots. Past the palette, grey. */
export function agentTokens(agents: readonly string[]): Record<string, Token> {
  const out: Record<string, Token> = {};
  const taken = new Set<Token>();
  const rest: string[] = [];
  for (const a of [...new Set(agents)].sort()) {
    const own = agentToken(a);
    if (own === neutral() || taken.has(own)) { rest.push(a); continue; }
    out[a] = own;
    taken.add(own);
  }
  const free = Array.from({ length: 8 }, (_, i) => series(i)).filter((t) => !taken.has(t));
  rest.forEach((a, i) => { out[a] = free[i] ?? neutral(); });
  return out;
}
