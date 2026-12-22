import { int, SEVERITIES } from "@/lib/format";

/** `outline` draws the part as a line in its colour round nothing: for "none", which no filled grey should stand for. */
export type Part = { key: string; label: string; color: string; outline?: boolean };

const paint = (p: Part) => (p.outline ? { borderColor: `var(${p.color})` } : { background: `var(${p.color})` });

/** One bar split by count, in a fixed order. `legend` writes the numbers under it; without it, put them beside the bar. */
export function StackBar({ parts, counts, legend = false }: { parts: readonly Part[]; counts: Record<string, number>; legend?: boolean }) {
  const total = parts.reduce((a, p) => a + (counts[p.key] ?? 0), 0);
  if (!total) return null;
  return (
    <>
      <div className="track" role="img" aria-label={parts.map((p) => `${p.label} ${counts[p.key] ?? 0}`).join(", ")}>
        {parts.filter((p) => counts[p.key]).map((p) => (
          <div key={p.key} className={p.outline ? "fill outline" : "fill"} title={`${p.label}: ${int(counts[p.key])}`}
            style={{ width: `${((counts[p.key] ?? 0) / total) * 100}%`, ...paint(p) }} />
        ))}
      </div>
      {legend && (
        <div className="legend">
          {parts.map((p) => <span key={p.key}><i className={p.outline ? "outline" : undefined} style={paint(p)} />{p.label} <b>{int(counts[p.key])}</b></span>)}
        </div>
      )}
    </>
  );
}

export const SEVERITY_PARTS: Part[] = SEVERITIES.map((s) => ({
  key: s, label: s.charAt(0) + s.slice(1).toLowerCase(), color: `--sev-${s.toLowerCase()}`,
}));
