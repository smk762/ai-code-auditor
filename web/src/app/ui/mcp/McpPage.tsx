"use client";
import { CopyLine } from "@/components/Handoff";
import { Markdown } from "@/components/Markdown";
import { Badge, Card, FoldCard, Grid, PageHead, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { plural } from "@/lib/format";
import { useHashScroll } from "@/lib/hash";
import "./mcp.css";

type Tool = Json<"/audit/mcp.json">["tools"][number];
const anchor = (t: Tool) => t.name.replace(/_/g, "-");

function ToolCard({ t }: { t: Tool }) {
  return (
    <section className="tool" id={anchor(t)}>
      <h3><code>{t.name}</code> {t.read_only ? <Badge>read-only</Badge> : <span className="badge writes">changes state: needs a token</span>}</h3>
      <Markdown html={t.html} />
      {!!t.arguments.length && (
        <div className="table-wrap"><table>
          <thead><tr><th>Argument</th><th>Type</th><th>Default</th></tr></thead>
          <tbody>
            {t.arguments.map((a) => (
              <tr key={a.name}>
                <td><code>{a.name}</code></td><td>{a.type}</td>
                <td>{a.default === "required" || a.default === "optional" ? a.default : <code>{a.default}</code>}</td>
              </tr>
            ))}
          </tbody>
        </table></div>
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
          <Card title="Tools" hint={`${plural(d.tools.length, "tool")}, read from the running server: what a client's tools/list returns.`}>
            <p className="names">{d.tools.map((t) => <a key={t.name} href={`#${anchor(t)}`}>{t.name}</a>)}</p>
            {d.tools.map((t) => <ToolCard key={t.name} t={t} />)}
          </Card>
        </Grid>
      )}
    </div>
  );
}
