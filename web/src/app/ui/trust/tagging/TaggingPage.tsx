"use client";
import { AppLink } from "@/components/AppLink";
import { Card, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago } from "@/lib/format";
import { sha } from "../fmt";
import { Code, Codes, Expires, List, On, Table } from "../parts";
import { useSection } from "../sections";

type State = Json<"/audit/trust/tagging/state.json">;
type Level = Json<"/audit/trust/tagging.json">["repos"][number]["levels"][number];

function WhyNot({ of: x }: { of: Level }) {
  const unchecked = Object.entries(x.not_checked);
  if (x.would_tag && !x.harm?.note && !unchecked.length) return <>—</>;
  return (
    <>
      {!x.would_tag && <><Codes codes={x.codes} />{x.reasons.map((m) => <div key={m} className="muted">{m}</div>)}</>}
      {unchecked.map(([k, why]) => <div key={k}>Not checked, <Code>{k}</Code>: {why}</div>)}
      {x.harm?.note && <div className="muted">{x.harm.note}</div>}
    </>
  );
}

/** Asked only when a repo has a grant. It reads GitHub, so it comes seconds after the rest. */
function NextTag({ asked }: { asked: boolean }) {
  const { data, error } = useApi("/audit/trust/tagging.json", undefined, { skip: !asked });
  if (!asked) return <p className="muted">Nothing to ask: no repo has a live tag grant.</p>;
  if (!data) return error ? <Waiting error={error} /> : <p className="muted" role="status">Asking the tag route: it reads GitHub for each repo and level, which takes a few seconds…</p>;
  return (
    <>
      <StaleNote error={error} />
      {data.repos.map((r) => (
        <div key={r.repo}>
          <h3>{r.repo}</h3>
          <Table heads={["Level", "Would tag", "Or why not"]} rows={r.levels} keyOf={(x) => x.level} empty="no level" cells={(x) => [
            <><Code>{x.level}</Code>{!r.granted.includes(x.level) && <span className="muted"> not granted</span>}</>,
            x.would_tag ? <><Code>{x.tag}</Code> on <Code>{sha(x.sha)}</Code></> : <span className="muted">no</span>,
            <WhyNot key="" of={x} />]} />
        </div>
      ))}
      <p className="hint">Read {ago(data.generated_at)}{data.cached && " (kept a few minutes)"}. Only the act checks: <List of={Object.keys(data.not_checked)} />.</p>
    </>
  );
}

function Nightly({ of: n }: { of: State["nightly"] }) {
  if (!n) return <>The nightly step (<Code>ai-audit tag nightly</Code>) hasn&apos;t run yet.</>;
  return (
    <>
      Last nightly step (<Code>ai-audit tag nightly</Code>) <On iso={n.at} />{n.dry_run && " (dry run)"}:{" "}
      {n.note || n.calls.map((c, i) => (
        <span key={`${c.repo}/${c.level}`}>{i > 0 && " · "}{c.repo} <Code>{c.level}</Code> {c.outcome}{!!c.codes.length && <> (<List of={c.codes} />)</>}</span>
      ))}
    </>
  );
}

export function TaggingPage() {
  const { data: t, error } = useApi("/audit/trust/tagging/state.json");
  useSection(!!t);
  return (
    <div className="trust" id="tagging">
      <PageHead title="Tagging" sub={<>The server tags a repo only under a person&apos;s <AppLink href="/ui/trust/policy/tag-grants">tag grant</AppLink>, and only when every condition of the level holds at that moment. It never merges.</>} />
      {!t ? <Waiting error={error} /> : (
        <div className="grid">
          {error && <div className="span-12"><StaleNote error={error} /></div>}
          <Card title="What the next tag would do" className="next-tag"><div id="tag-next"><NextTag asked={!!t.grants.length} /></div></Card>
          <Card title="Live tag grants">
            <Table id="tag-grants" heads={["Repo", "Up to", "By", "Until", "Why"]} rows={t.grants} keyOf={(g) => g.id} empty="No live tag grant: the server tags nothing."
              cells={(g) => [g.repo, <Code key="">{g.level}</Code>, g.by, <Expires key="" iso={g.expires} />, <>{g.reason}<div className="muted mono">{g.id}</div></>]} />
          </Card>
          <Card title="Last tags the server made">
            <Table id="tag-recent" heads={["When", "Repo", "Tag", "Commit", "Asked by"]} rows={t.recent} keyOf={(r) => `${r.repo}/${r.tag}`} empty="The server hasn't made a tag yet."
              cells={(r) => [<On key="" iso={r.at} />, r.repo, <><Code>{r.tag}</Code> <span className="muted">{r.level}</span></>, <Code key="">{sha(r.sha)}</Code>,
                <>{r.caller || "—"}{r.grant && <div className="muted mono">{r.grant}</div>}</>]} />
            <p id="tag-nightly"><Nightly of={t.nightly} /></p>
          </Card>
          <Card title="Levels and what each requires" hint={<>A grant for a level includes the levels below it. The same answer without the page: <Code>ai-audit trust status</Code>; per level, <Code>GET /audit/autonomy/tag/decide?repo=&amp;level=</Code>.</>}>
            <Table id="tag-levels" heads={["Level", "Tags", "Requires, at the moment of the tag"]} rows={t.levels} keyOf={(l) => l.level} empty="none"
              cells={(l) => [<><Code>{l.level}</Code>{!!l.includes.length && <div className="muted">includes <List of={l.includes} /></div>}</>, l.tags, <Codes key="" codes={l.requires} />]} />
            <h3>Every level also needs</h3>
            <Codes codes={t.every_level} />
          </Card>
        </div>
      )}
    </div>
  );
}
