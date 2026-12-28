"use client";
// The gates, one row each: the value as a dot on the gate's own scale, the bounds on the true rate as a band behind
// it, the threshold as a tick with the side the gate needs shaded, and the sample against its minimum. The dot's
// colour and the word beside it are the server's `status`; nothing here compares a value with a threshold.
import { Meter } from "@/components/marks";
import { InfoTip } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import type { Json } from "@/lib/api";
import { int } from "@/lib/format";
import { css, neutral, status, type Token } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { gateNumber, pct1 } from "../fmt";
import { Issue, Tag, Verdict } from "../parts";
import { along, scaleTop } from "./bullet";

type Gate = Json<"/audit/trust/gates.json">["gates"][number];

const OP: Record<string, string> = { "<=": "≤", ">=": "≥" };
const STATE: Record<string, string> = { pass: "pass", fail: "fail", insufficient: "needs data", pending: "not built" };
const TONE: Record<string, Token> = { pass: status("ok"), fail: status("critical") };
const needs = (g: Gate) => `${OP[g.op] ?? g.op} ${gateNumber(g.threshold, g.threshold)}`;
const bounds = (g: Gate) => (g.interval && g.threshold <= 1 ? `${pct1(g.interval[0])}–${pct1(g.interval[1])}` : "");
const said = (g: Gate) => (g.status ? STATE[g.status] ?? g.status : "not evaluated");

/** One gate's value against what it needs. A gate with no value yet keeps its threshold and draws no dot. */
function Bullet({ of: g }: { of: Gate }) {
  const top = scaleTop(g);
  const at = (x: number) => `${along(x, top)}%`;
  const need = along(g.threshold, top);
  const tone = g.status ? TONE[g.status] : undefined;
  const band = g.interval && g.threshold <= 1 ? g.interval : null;
  const words = `${gateNumber(g.value, g.threshold)}${band ? `, bounds ${bounds(g)}` : ""}; needs ${needs(g)}; ${said(g)}`;
  return (
    <div className="bullet-wrap">
      <div className="bullet" role="img" aria-label={g.value == null ? `No value yet; needs ${needs(g)}; ${said(g)}` : words}>
        {(g.op === "<=" || g.op === ">=") && <i className="allowed" style={g.op === "<=" ? { left: 0, width: `${need}%` } : { left: `${need}%`, right: 0 }} />}
        {band && <i className="band" style={{ left: at(band[0] ?? 0), width: `${along(band[1] ?? 0, top) - along(band[0] ?? 0, top)}%` }} />}
        <i className="need" style={{ left: `${need}%` }} />
        {g.value != null && <i className={`value${tone ? "" : " open"}`} style={{ left: at(g.value), ...(tone ? { background: css(tone) } : { borderColor: css(neutral()) }) }} />}
      </div>
      <div className="ends" aria-hidden="true"><span>0</span><span>{gateNumber(top, g.threshold)}</span></div>
      <div className="reading">
        <b>{gateNumber(g.value, g.threshold)}</b>
        {band && <span className="muted nowrap" title="Exact (Clopper-Pearson) bounds, each one-sided at 95%"> {bounds(g)}</span>}
        <span className="nowrap"> · needs {needs(g)}</span>
      </div>
    </div>
  );
}

const COLUMNS: Column<Gate>[] = [
  { key: "id", label: "Gate", render: (g) => <span className="mono">{g.id}</span> },
  { key: "description", label: "What it measures", wide: true },
  { key: "status", label: "Status", term: "gate_status", value: (g) => g.status ?? "", render: (g) => <>{said(g)}{g.informational && " (info only)"}</> },
  { key: "value", label: "Value", num: true, render: (g) => gateNumber(g.value, g.threshold) },
  { key: "lower", label: "Lower bound", num: true, term: "exact_bounds", value: (g) => g.interval?.[0] ?? null, render: (g) => pct1(g.interval?.[0]) },
  { key: "upper", label: "Upper bound", num: true, term: "exact_bounds", value: (g) => g.interval?.[1] ?? null, render: (g) => pct1(g.interval?.[1]) },
  { key: "op", label: "Needs", term: "gate_needs", render: (g) => OP[g.op] ?? g.op },
  { key: "threshold", label: "Threshold", num: true, render: (g) => gateNumber(g.threshold, g.threshold) },
  { key: "n", label: "Sample", num: true, term: "gate_sample" },
  { key: "min_n", label: "Minimum sample", num: true },
  { key: "informational", label: "Info only", term: "informational_gate" },
  { key: "suspends_on_fail", label: "Suspends all on fail", term: "suspends_all" },
  { key: "component", label: "Component", render: (g) => `${g.component} #${g.issue}` },
  { key: "note", label: "Note", wide: true, value: (g) => [g.note, g.bound_note].filter(Boolean).join("; ") },
];
export function GateRows({ gates }: { gates: readonly Gate[] }) {
  if (!gates.length) return <p className="muted" id="gates">No gate is defined.</p>;
  return (
    <>
      <div className="bullet-key">
        <span><i className="k-value" />value, in the colour of its status</span>
        <span><i className="k-band" />bounds on the true rate<InfoTip term="exact_bounds" /></span>
        <span><i className="k-need" />threshold</span>
        <span><i className="k-allowed" />where the gate needs the value</span>
      </div>
      <div className="gate-list" id="gates" role="list" aria-label="Reliability gates">
        {gates.map((g) => (
          <div key={g.id} className="gate" role="listitem" data-gate={g.id} data-status={g.status ?? ""}>
            <div className="what">
              {g.description}
              <div className="muted mono">{g.id} · <Issue n={g.issue}>{g.component} #{g.issue}</Issue></div>
              {g.note && <div className="muted">{g.note}</div>}
              {g.bound_note && <div className="muted">{g.bound_note}</div>}
            </div>
            <Bullet of={g} />
            <div className="state">
              <span className="nowrap">
                {g.status ? <Verdict state={g.status} /> : <span className="muted">not evaluated</span>}
                {g.informational && <>{" "}<Tag title="Measured and shown, but kept out of the exit criteria">info only</Tag></>}
                {g.suspends_on_fail && <>{" "}<Tag tone="warn" title="A zero-tolerance gate: failing it suspends every autonomy scope">suspends all</Tag></>}
              </span>
              <span className="sample nowrap">
                {g.n == null ? <span className="muted">no sample yet · min {int(g.min_n)}</span> : (
                  <><Meter value={g.n} of={g.min_n} label={`Sample ${int(g.n)}, minimum ${int(g.min_n)}`} /> {int(g.n)} <span className="muted">/ min {int(g.min_n)}</span></>
                )}
              </span>
            </div>
          </div>
        ))}
      </div>
      <div className="chart-foot">
        <div />
        <ViewData id="gates" title="Reliability gates" columns={COLUMNS} rows={gates} keyOf={(g) => g.id} note="Every gate as the server evaluated it" />
      </div>
    </>
  );
}
