"use client";
import { X } from "lucide-react";
import { type CSSProperties, useCallback, useEffect, useMemo, useRef } from "react";
import { AppLink, ExtLink } from "@/components/AppLink";
import { type Column, DataTable } from "@/components/DataTable";
import { Badge, Empty, FoldCard, InfoTip, PageHead, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { define, type Term } from "@/lib/glossary";
import { useApi } from "@/lib/api";
import { int, plural } from "@/lib/format";
import { useKeys } from "@/lib/keys";
import { packUrl, safeGitHubUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { useTyped } from "../work/typed";
import { EcosystemMap } from "./EcosystemMap";
import { degrees, type Edge, type Kind, type MapData, type MapNode, matches } from "./places";
import "./topology.css";

const FILTERS = { node: "", q: "", hide: "" };
const KINDS: { kind: Kind; label: string; term: Term }[] = [
  { kind: "flow", label: "documented flow", term: "documented_flow" }, { kind: "imports", label: "code imports", term: "code_import" },
  { kind: "uses", label: "service use", term: "service_use" }, { kind: "violation", label: "policy violation", term: "policy_link" },
];
type Ref = { path: string; line: number };
const evidence = (e: Edge): Ref[] => ("evidence" in e ? e.evidence : []);

export function TopologyPage() {
  const { state: f, set, push } = useUrlState(FILTERS);
  const { data, error } = useApi("/audit/topology/map.json");
  const hidden = useMemo(() => new Set(f.hide.split(",")), [f.hide]);
  const edges = useMemo(() => data?.edges.filter((e) => !hidden.has(e.kind)) ?? [], [data, hidden]);
  const found = useMemo(() => data?.nodes.filter((n) => matches(n, f.q)) ?? [], [data, f.q]);
  const lit = useMemo(() => (f.q.trim() ? new Set(found.map((n) => n.id)) : null), [f.q, found]);
  const node = data?.nodes.find((n) => n.id === f.node) ?? null;
  const box = useRef<HTMLElement>(null);
  const jump = useRef(false);

  // The first node opened adds a history entry, so Back closes it; going from node to node replaces that one.
  const open = (id: string | null) => (node || !id ? set({ node: id }) : push({ node: id }));
  /** Opened from a list: the reader is taken to the details, which sit above it. */
  const openAndGo = (id: string) => { if (id === node?.id) box.current?.focus(); else { jump.current = true; open(id); } };
  /** From inside the details: what was pressed goes away with them, so the keyboard stays on the box. */
  const openFromDetails = (id: string | null) => {
    if (box.current?.contains(document.activeElement)) box.current.focus({ preventScroll: !id });
    open(id);
  };
  useEffect(() => { if (jump.current && node) { jump.current = false; box.current?.focus(); } }, [node]);
  useKeys({ Escape: node ? () => openFromDetails(null) : undefined });
  const search = useCallback((q: string) => set({ q }), [set]);

  const toggle = (kind: Kind) => {
    const now = new Set(KINDS.map((k) => k.kind).filter((k) => hidden.has(k) !== (k === kind)));
    set({ hide: [...now].join(",") });
  };
  const n = data?.counts ?? {};
  return (
    <div className="topo" style={data && stageStyle(data)}>
      <PageHead title="Ecosystem map" sub={data ? (
        <>
          {plural(data.nodes.filter((x) => x.kind === "repo").length, "repo")} · {plural(data.nodes.filter((x) => x.kind === "service").length, "external service")}
          {" · "}{plural(n.flow ?? 0, "documented flow")} · {plural(n.imports ?? 0, "code import")} · {plural(n.uses ?? 0, "service link")} · {plural(n.violation ?? 0, "violation link")}
          {" · "}<a href="/audit/topology/map.json">JSON</a> · <AppLink href="/ui/architecture">architecture rules</AppLink> · <a href="/audit/topology/legacy">older generated map</a>
        </>
      ) : undefined} />
      {data && <StaleNote error={error} />}
      {!data ? (
        <section className="card" aria-busy={!error}>
          {error ? <Waiting error={error} /> : <Empty>Scanning the mirrors… This takes a few seconds the first time after a repo has changed.</Empty>}
        </section>
      ) : (
        <>
          <div className="map-wrap">
            <section className="card map-card" aria-label="Map">
              <div className="map-tools">
                <Search value={f.q} onChange={search} onEnter={(q) => { const first = data.nodes.find((x) => matches(x, q)); if (first) openAndGo(first.id); }} />
                {KINDS.map(({ kind, label }) => (
                  <button key={kind} type="button" className="chip" aria-pressed={!hidden.has(kind)} onClick={() => toggle(kind)}>
                    <svg viewBox="0 0 22 8" className={kind} aria-hidden="true"><line x1={1} y1={4} x2={21} y2={4} /></svg>{label}
                  </button>
                ))}
                <InfoTip label="About the kinds of link">
                  <span className="topo-kinds-tip">
                    {KINDS.map(({ kind, label, term }) => <span key={kind}><b>{label[0]?.toUpperCase()}{label.slice(1)}.</b> {define(term)}</span>)}
                    A switch hides its kind on the map and in the list of connections.
                  </span>
                </InfoTip>
                {lit && <span className="muted" role="status">{lit.size === 1 ? "1 match" : `${int(lit.size)} matches`}</span>}
              </div>
              <EcosystemMap data={data} edges={edges} lit={lit} selected={node?.id ?? null} onSelect={open} />
            </section>
            <aside ref={box} className="card detail" role="region" aria-label="Details" aria-live="polite" tabIndex={-1}>
              {node ? <Details key={node.id} data={data} node={node} open={openFromDetails} /> : <Guide min={data.min_files} />}
            </aside>
          </div>
          <FoldCard panel="nodes" title={`Repos and services (${int(found.length)})`} hint="Everything on the map, as a list. A name opens its details.">
            <Nodes data={data} nodes={found} selected={node?.id} open={openAndGo} />
          </FoldCard>
          <FoldCard panel="connections" title="All connections" startClosed hint="The kinds switched on above the map, and the searched names if there is a search.">
            <Connections data={data} edges={lit ? edges.filter((e) => lit.has(e.source) || lit.has(e.target)) : edges} open={openAndGo} />
          </FoldCard>
        </>
      )}
    </div>
  );
}

function Search({ value, onChange, onEnter }: { value: string; onChange: (q: string) => void; onEnter: (q: string) => void }) {
  const [text, setText] = useTyped(value, onChange);
  return <input type="search" aria-label="Search repos and services" placeholder="Search repos and services" value={text}
    onChange={(e) => setText(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter" && text.trim()) onEnter(text); }} />;
}

/** The stage colours come with the data, one per theme; `light-dark()` follows the page's. */
const stageStyle = (data: MapData) => Object.fromEntries(
  Object.entries(data.stage_colours).map(([g, c]) => [`--stage-${g}`, `light-dark(${c.light}, ${c.dark})`])) as CSSProperties;

function Guide({ min }: { min: number }) {
  return (
    <>
      <h2>How to read this</h2>
      <p>Click a node, or a name in the list below, for its details and the code that links it.</p>
      <p className="kv">Repos show their Argus package mark, or a ring, with one eye coloured by pipeline stage; size grows with connections, and a dashed red outline means it breaks an architecture rule. Tags under a name say what the repo is, read from its code: UI, API, CLI, library, infra, CI or template. Boxes are external services: AI and moderation on the left, data stores and chain on the right, ML and geo tooling along the top.</p>
      <p className="kv">Hover to see a node&apos;s neighbours. Drag a node to move it, drag the background to pan, scroll to zoom (two fingers on a touch screen). By keyboard: arrow keys go from node to node, Enter opens one, Esc closes it.</p>
      <p className="kv">Links come from the code (imports, and service mentions in at least {int(min)} files), the documented flow in <span className="mono">ecosystem.md</span>, and architecture-policy violations.</p>
    </>
  );
}

const nameOf = (data: MapData, id: string) => data.nodes.find((n) => n.id === id)?.label ?? id;

/** `file:line` in the repo at the commit that was read, linked when the repo is on GitHub. */
function Refs({ data, repo, refs }: { data: MapData; repo: string; refs: Ref[] }) {
  const n = data.nodes.find((x) => x.id === repo);
  const gh = safeGitHubUrl(n?.kind === "repo" ? n.github : null);
  const head = n?.kind === "repo" ? n.head : null;
  const at = gh && head ? `${gh}/blob/${head}/` : null;
  return refs.map((r, i) => (
    <span key={`${r.path}:${r.line}`}>{i > 0 && " · "}
      <ExtLink href={at && `${at}${r.path.split("/").map(encodeURIComponent).join("/")}#L${r.line}`}>{r.path}:{r.line}</ExtLink>
    </span>
  ));
}

function Links({ data, title, edges, end, open }: { data: MapData; title: string; edges: Edge[]; end: "source" | "target"; open: (id: string) => void }) {
  if (!edges.length) return null;
  return (
    <>
      <h3>{title}</h3>
      <ul>
        {edges.map((e) => (
          <li key={`${e.kind}:${e[end]}:${e.label}`}>
            <button type="button" className="link" onClick={() => open(e[end])}>{nameOf(data, e[end])}</button>{" "}
            <span className="muted">{e.label}{e.weight > 1 && ` · ${int(e.weight)} files`}</span>
            {e.kind === "violation" && <> · <a href={packUrl(e.pack)}>pack</a></>}
            {evidence(e).length > 0 && <div className="ev"><Refs data={data} repo={e.source} refs={evidence(e)} /></div>}
          </li>
        ))}
      </ul>
    </>
  );
}

function Details({ data, node: n, open }: { data: MapData; node: MapNode; open: (id: string | null) => void }) {
  const out = data.edges.filter((e) => e.source === n.id);
  const into = data.edges.filter((e) => e.target === n.id);
  const once = data.mentions.filter((m) => m.source === n.id);
  const head = (
    <div className="detail-head">
      <h2>{n.kind === "repo" ? n.id : n.label}</h2>
      <button type="button" className="btn" aria-label="Close" title="Close (Esc)" onClick={() => open(null)}><X size={14} aria-hidden="true" /></button>
    </div>
  );
  if (n.kind === "service") {
    return (
      <>
        {head}
        <p className="kv">{n.category} · external service</p>
        {into.length ? <Links data={data} title="Used by" edges={into} end="source" open={open} /> : <p className="muted">Nothing drawn.</p>}
      </>
    );
  }
  return (
    <>
      {head}
      <p className="kv">{[`${data.groups[n.group] ?? ""}${n.group === "external" ? "" : " stage"}`.trim(), n.area, `${int(n.files)} source files scanned`].filter(Boolean).join(" · ")}</p>
      {n.role && <p>{n.role}</p>}
      <p className="kv">
        {n.wiki && <><a href={`/ui/wiki/${encodeURIComponent(n.id)}`}>Wiki</a> · </>}
        <AppLink href={`/ui/repos?${new URLSearchParams({ q: n.id })}`}>Repo card</AppLink>
        {n.github && safeGitHubUrl(n.github) && <> · <ExtLink href={n.github}>GitHub</ExtLink></>}
        {n.violations > 0 && <> · <AppLink className="status critical" href={`/ui/architecture?${new URLSearchParams({ repo: n.id })}`}>{plural(n.violations, "violation")}</AppLink></>}
      </p>
      {n.facets.length > 0 && (
        <>
          <h3>What it is (from the code)</h3>
          <ul>
            {n.facets.map((x) => {
              const m = /^(.*?):(\d+)$/.exec(x.evidence);
              return <li key={x.facet}><b>{x.facet}</b><div className="ev">{m?.[1] ? <Refs data={data} repo={n.id} refs={[{ path: m[1], line: Number(m[2]) }]} /> : x.evidence}</div></li>;
            })}
          </ul>
        </>
      )}
      {n.service_role && <p className="kv">Declared role in the architecture rules: {n.service_role}</p>}
      <Links data={data} title="Depends on" edges={out} end="target" open={open} />
      <Links data={data} title="Used by" edges={into} end="source" open={open} />
      {once.length > 0 && (
        <>
          <h3>Mentioned once (not drawn)</h3>
          <ul>{once.map((m) => <li key={m.service}>{m.label.replace(/^uses /, "")}<div className="ev"><Refs data={data} repo={n.id} refs={m.evidence} /></div></li>)}</ul>
        </>
      )}
    </>
  );
}

const nodeColumns = (data: MapData, links: Map<string, number>, open: (id: string) => void): Column<MapNode>[] => [
  { key: "name", label: "Name", value: (n) => (n.kind === "repo" ? n.id : n.label), render: (n) => <button type="button" className="link" onClick={() => open(n.id)}>{n.kind === "repo" ? n.id : n.label}</button> },
  { key: "what", label: "What it is", className: "what", info: "For a repo, what its code shows it to be (UI, API, CLI, library and so on) and its role in the suite.",
    value: (n) => (n.kind === "repo" ? [...n.badges, n.role].filter(Boolean).join(" ") : "External service"),
    render: (n) => (n.kind === "repo" ? <>{n.badges.map((b) => <span key={b}><Badge>{b}</Badge> </span>)}{n.role}</> : "External service") },
  { key: "stage", label: "Stage or kind", term: "pipeline_stage", value: (n) => (n.kind === "repo" ? data.groups[n.group] ?? n.group : n.category) },
  { key: "links", label: "Links", num: true, info: "Every connection drawn to or from it, of any kind, whatever is switched off above the map.", value: (n) => links.get(n.id) ?? 0, render: (n) => int(links.get(n.id)) },
  { key: "violations", label: "Violations", num: true, term: "violation", value: (n) => (n.kind === "repo" && n.violations ? n.violations : null),
    render: (n) => (n.kind === "repo" && n.violations ? <span className="status critical">{int(n.violations)}</span> : "—") },
];

// Neither list has a filter box: the search above the map already narrows both.
function Nodes({ data, nodes, selected, open }: { data: MapData; nodes: MapNode[]; selected?: string | undefined; open: (id: string) => void }) {
  const links = useMemo(() => degrees(data.edges), [data]);
  if (!nodes.length) return <Empty>No repo or service matches.</Empty>;
  return <DataTable label="Repos and services" filter={false} columns={nodeColumns(data, links, open)} rows={nodes} keyOf={(n) => n.id} row={(n) => ({ "data-open": n.id === selected || undefined })} />;
}

type Row = { edge: Edge; from: string; to: string };
// "Kind" holds what the list's own Kind column shows (the link in words); which of the four kinds it is has its own column.
const CONNECTION: Column<Row>[] = [
  { key: "from", label: "From" },
  { key: "to", label: "To" },
  { key: "kind", label: "Kind", info: "What the link is: a documented flow, an import, the use of a service, or a broken rule.", value: (r) => r.edge.label },
  { key: "type", label: "Link type", value: (r) => KINDS.find((k) => k.kind === r.edge.kind)?.label ?? r.edge.kind },
  { key: "pack", label: "Pack", info: "The pack filed for a broken rule.", value: (r) => (r.edge.kind === "violation" ? r.edge.pack : null) },
  { key: "files", label: "Files", num: true, info: "How many files the link was found in. The map draws a link found in more files thicker.", value: (r) => (evidence(r.edge).length ? r.edge.weight : null) },
  { key: "example", label: "Example", value: (r) => { const at = evidence(r.edge)[0]; return at ? `${at.path}:${at.line}` : ""; } },
];

const rowKey = (r: Row) => `${r.edge.kind}:${r.edge.source}:${r.edge.target}:${r.edge.label}`;
/** The list on the page: the download's columns less the two the Kind cell already says, with names that open. */
const connectionList = (data: MapData, open: (id: string) => void): Column<Row>[] => {
  const name = (id: string) => <button type="button" className="link" onClick={() => open(id)}>{nameOf(data, id)}</button>;
  const of = (key: string) => CONNECTION.find((c) => c.key === key) as Column<Row>;
  return [
    { ...of("from"), render: (r) => name(r.edge.source) },
    { ...of("to"), render: (r) => name(r.edge.target) },
    { ...of("kind"), render: ({ edge: e }) => <>{e.label}{e.kind === "violation" && <> · <a href={packUrl(e.pack)}>pack</a></>}</> },
    of("files"),
    { ...of("example"), cellClass: "mono", info: "One place in the code the link was read from.", render: (r) => <Refs data={data} repo={r.edge.source} refs={evidence(r.edge).slice(0, 1)} /> },
  ];
};

function Connections({ data, edges, open }: { data: MapData; edges: Edge[]; open: (id: string) => void }) {
  if (!edges.length) return <Empty>No connections to show.</Empty>;
  const rows = edges.map((edge) => ({ edge, from: nameOf(data, edge.source), to: nameOf(data, edge.target) }));
  return (
    <>
      <DataTable label="Connections" filter={false} columns={connectionList(data, open)} rows={rows} keyOf={rowKey} />
      <div className="chart-foot">
        <div />
        <ViewData id="connections" title="Connections" label="Download these connections" columns={CONNECTION}
          rows={rows} keyOf={rowKey} note="The kinds switched on, and the searched names if there is a search" />
      </div>
    </>
  );
}
