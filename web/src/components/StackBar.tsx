import { int, SEVERITIES } from "@/lib/format";

export type Part = { key: string; label: string; color: string };

/** One bar split by count, in a fixed order. `legend` writes the numbers under it; without it, put them beside the bar. */
export function StackBar({ parts, counts, legend = false }: { parts: Part[]; counts: Record<string, number>; legend?: boolean }) {
  const total = parts.reduce((a, p) => a + (counts[p.key] ?? 0), 0);
  if (!total) return null;
  return (
    <>
      <div className="track" role="img" aria-label={parts.map((p) => `${p.label} ${counts[p.key] ?? 0}`).join(", ")}>
        {parts.filter((p) => counts[p.key]).map((p) => (
          <div key={p.key} className="fill" title={`${p.label}: ${int(counts[p.key])}`}
            style={{ width: `${((counts[p.key] ?? 0) / total) * 100}%`, background: `var(${p.color})` }} />
        ))}
      </div>
      {legend && (
        <div className="legend">
          {parts.map((p) => <span key={p.key}><i style={{ background: `var(${p.color})` }} />{p.label} <b>{int(counts[p.key])}</b></span>)}
        </div>
      )}
    </>
  );
}

export const SEVERITY_PARTS: Part[] = SEVERITIES.map((s) => ({
  key: s, label: s.charAt(0) + s.slice(1).toLowerCase(), color: `--sev-${s.toLowerCase()}`,
}));
