"use client";
import { ExtLink } from "@/components/AppLink";
import { Markdown } from "@/components/Markdown";
import { FoldCard, Severity } from "@/components/ui";
import { type Json, send, useApi } from "@/lib/api";
import { int, words } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { Code, LabelPage, Meta, numbered, PackLink } from "../labelling/LabelPage";
import { useLabelQueue } from "../labelling/queue";

const PATH = "/audit/introduced-labels.json";
type Summary = Json<typeof PATH>["summary"];
type Counts = Summary["by_side"][string];
const SIDES: Record<string, string> = { agent: "Agent PR", not_agent: "Non-agent PR", unknown: "PR unknown" };
const pct = (p: number | null | undefined) => (p == null ? "–" : `${(p * 100).toFixed(0)}%`);
const ci = (c: number[] | null) => (c ? `${pct(c[0])}–${pct(c[1])}` : "–");

async function save(id: string, label: string, note: string) {
  const got = await send("post", "/audit/introduced-labels", undefined, { id, label, note });
  return { by: got.by, note: got.note, labelled_at: got.at };
}

export function IntroducedPage() {
  const { state: f } = useUrlState({ size: "" });
  const size = Number(f.size) || undefined;
  const { data, error, reload } = useApi(PATH, { query: { index: true, size } });
  const q = useLabelQueue("introduced", data?.index ?? undefined);
  const id = q.current?.id ?? "";
  const one = useApi(PATH, { query: { id, size } }, { skip: !id });
  useApi(PATH, { query: { id: q.next?.id ?? "", size } }, { skip: !q.next });
  const c = one.data?.items.find((x) => x.id === id);
  return (
    <LabelPage q={q} title="Is the introduced finding real?" error={error} skip="unsure" clears={false} notes save={save} onSaved={() => void reload()}
      missing="No sample yet." empty="No open introduced finding of medium severity or above."
      sub={(t) => <>{int(t.waiting)} of {int(t.total)} in the sample wait for a label.</>}
      how={<>
        <p>Each item is an open MEDIUM+ finding the post-merge diff audit raised on a line the merge added (#617). Before a PR is ever blocked on such findings, a person checks how often they are right.</p>
        <dl>
          <dt>Real</dt><dd>A defect in the code the merge added.</dd>
          <dt>Not real</dt><dd>A misread, a non-issue, or not about the added code.</dd>
          <dt>Unsure</dt><dd>A skip: it never counts.</dd>
        </dl>
        <p>The sample is fixed by pack id, so it is the same set on every visit; a pack that closes is replaced by the next one. The latest label wins; every label is kept. Nothing here changes a pack or a gate.</p>
        <p>Without the page: <code>GET /audit/introduced-labels.json</code> and <code>POST /audit/introduced-labels</code> with a person&apos;s credentials (no agent token may label).</p>
      </>}
      choices={numbered(data?.labels ?? [])} ready={!!c} itemError={one.error} retry={() => void one.reload()}
      after={data && <Precision s={data.summary} />}>
      {c && <>
        <Meta>
          <Severity value={c.severity} />
          <span className="mono">{c.repo}</span>
          <span className="mono">{c.file}:{c.line}</span>
          {c.pr_number ? <span><ExtLink href={c.pr_url}>PR #{c.pr_number}</ExtLink> <span className="muted">{{ agent: "agent PR", not_agent: "non-agent PR", unknown: "" }[c.side]}</span></span>
            : <span className="muted">PR unknown (a direct push, or blame couldn&apos;t place the line)</span>}
        </Meta>
        <h2>{c.title || "(no title)"}</h2>
        <p className="muted">Untrusted repo data below: the finding and the code, shown as written.</p>
        <Markdown html={c.description_html} />
        {c.recommendation_html && <><h3>Recommendation</h3><Markdown html={c.recommendation_html} className="muted" /></>}
        <h3>Code from {c.code_from || "nowhere: no mirror, merge range or snippet"}; &gt; marks the flagged line</h3>
        <Code label="Flagged code">{c.code || "(no code)"}</Code>
        <Meta>
          {c.pr_title && <span className="muted">PR title: {c.pr_title}</span>}
          <span className="muted">merge <span className="mono">{c.before.slice(0, 12)}..{c.after.slice(0, 12)}</span></span>
          <span className="muted">detected {(c.detected_at ?? "").slice(0, 10)}</span>
          <span className="muted">{words(c.status)}</span>
          <PackLink id={c.id}>{c.id}</PackLink>
        </Meta>
      </>}
    </LabelPage>
  );
}

function Precision({ s }: { s: Summary }) {
  const line = (name: string, c: Counts) => (
    <tr key={name}>
      <td>{name}</td><td className="num">{int(c.labelled)}</td><td className="num">{int(c.real)}</td><td className="num">{int(c.not_real)}</td>
      <td className="num">{int(c.unsure)}</td><td className="num">{pct(c.precision)}</td><td className="num">{ci(c.ci95)}</td>
    </tr>
  );
  return (
    // closed at first: a running score beside the question can lean the next answer
    <FoldCard panel="precision" title="Precision so far" startClosed>
      <p><b>{pct(s.precision)}</b> <span className="muted">(95% Wilson {ci(s.ci95)})</span></p>
      <p className="muted">{int(s.labelled)} labelled · sample {int(s.sample)} of {int(s.population)} open introduced MEDIUM+ diff-audit packs. Precision = real / (real + not real).</p>
      <div className="table-wrap">
        <table>
          <thead><tr><th /><th className="num">Labelled</th><th className="num">Real</th><th className="num">Not real</th><th className="num">Unsure</th><th className="num">Precision</th><th className="num">95% CI</th></tr></thead>
          <tbody>
            {line("All", s)}
            {Object.entries(s.by_severity).map(([k, v]) => line(k, v))}
            {Object.entries(s.by_side).map(([k, v]) => line(SIDES[k] ?? k, v))}
          </tbody>
        </table>
      </div>
    </FoldCard>
  );
}
