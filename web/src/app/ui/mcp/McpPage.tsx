"use client";
import { Eye, PenLine } from "lucide-react";
import { type Column, DataTable } from "@/components/DataTable";
import { CopyLine } from "@/components/Handoff";
import { Markdown } from "@/components/Markdown";
import { StackBar } from "@/components/StackBar";
import { Badge, Card, FoldCard, Grid, PageHead, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { plural } from "@/lib/format";
import { series } from "@/lib/palette";
import { useHashScroll } from "@/lib/hash";
import "./mcp.css";

type Tool = Json<"/audit/mcp.json">["tools"][number];
const anchor = (t: Tool) => t.name.replace(/_/g, "-");
// Read-only or not is said three ways: the word, the icon (an eye, a pen) and the colour.
const KINDS = [{ key: "read", label: "read-only", color: series(0) }, { key: "write", label: "changes state: needs a token", color: series(1) }];
const Mark = ({ t }: { t: Tool }) => (t.read_only ? <Eye size={13} aria-hidden="true" /> : <PenLine size={13} aria-hidden="true" />);

const ARGUMENT: Column<Tool["arguments"][number]>[] = [
  { key: "name", label: "Argument", render: (a) => <code>{a.name}</code> },
  { key: "type", label: "Type" },
  { key: "default", label: "Default", info: "What the tool uses when the argument is left out. “required” means it can't be left out.",
    render: (a) => (a.default === "required" || a.default === "optional" ? a.default : <code>{a.default}</code>) },
];

function ToolCard({ t }: { t: Tool }) {
  return (
    <section className="tool" id={anchor(t)}>
      <h3><code>{t.name}</code> {t.read_only ? <Badge><Mark t={t} /> read-only</Badge> : <span className="badge writes"><Mark t={t} /> changes state: needs a token</span>}</h3>
      <Markdown html={t.html} />
      {!!t.arguments.length && (
        <details>
          <summary>{plural(t.arguments.length, "argument")}</summary>
          <DataTable label={`Arguments of ${t.name}`} columns={ARGUMENT} rows={t.arguments} keyOf={(a) => a.name} />
        </details>
      )}
    </section>
  );
}

export function McpPage() {
  const { data: d, error } = useApi("/audit/mcp.json");
  useHashScroll(!!d);
  return (
    <div className="mcp">
      <PageHead title="MCP tools" sub="The agent pack loop as tools a coding agent can call" />
      {!d ? <Waiting error={error} /> : (
        <Grid>
          <Card title="Server address" hint="Streamable HTTP."><CopyLine text={d.endpoint} label="Server address" rows={1} /></Card>
          <Card><Markdown html={d.connect_html} /></Card>
          <FoldCard panel="loop" title="The loop" hint="What the server tells every client that connects."><pre className="loop">{d.loop}</pre></FoldCard>
          <Card title="Tools" term="mcp_tool" hint={`${plural(d.tools.length, "tool")}, read from the running server: what a client's tools/list returns.`}>
            <div className="kinds">
              <StackBar legend parts={KINDS} counts={{ read: d.tools.filter((t) => t.read_only).length, write: d.tools.filter((t) => !t.read_only).length }} />
            </div>
            <p className="names">{d.tools.map((t) => <a key={t.name} href={`#${anchor(t)}`} title={t.read_only ? "read-only" : "changes state: needs a token"}><Mark t={t} /> {t.name}</a>)}</p>
            {d.tools.map((t) => <ToolCard key={t.name} t={t} />)}
          </Card>
        </Grid>
      )}
    </div>
  );
}
