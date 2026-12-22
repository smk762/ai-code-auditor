"use client";
import { AppLink, ExtLink } from "@/components/AppLink";
import { InfoTip } from "@/components/ui";
import { send, useApi } from "@/lib/api";
import { int } from "@/lib/format";
import { Code, LabelPage, Meta, numbered } from "../labelling/LabelPage";
import { useLabelQueue } from "../labelling/queue";

const PATH = "/audit/trust/harm-candidates.json";
const day = (iso: string | null) => (iso ?? "").slice(0, 10);
async function save(id: string, label: string, note: string) {
  const got = await send("post", "/audit/trust/harm-labels", undefined, { id, label, note });
  return { by: got.by, note: got.note, labelled_at: got.at };
}

export function HarmPage() {
  const { data, error } = useApi(PATH, { query: { index: true, all: true } });
  const q = useLabelQueue("harm", data?.index ?? undefined, { show: "waiting" });
  const id = q.current?.id ?? "";
  const one = useApi(PATH, { query: { id } }, { skip: !id });
  useApi(PATH, { query: { id: q.next?.id ?? "" } }, { skip: !q.next });
  const c = one.data?.items.find((x) => x.id === id);
  return (
    <LabelPage q={q} title="Did the PR break something that worked?" error={error} clears={false} notes save={save}
      missing="No trust report yet." empty="Nothing waits for a label: no merged agent PR has a later fix that names it."
      sub={(t) => <>{int(t.waiting)} waiting for a label, {int(t.total)} in all. The next ranks refresh reads a saved label.</>}
      how={<>
        <p>Each item is a merged agent PR and a later <code>fix:</code> commit naming it: a fix-forward<InfoTip term="fix_forward" />. The matcher only finds candidates (in the #558 backtest one in four was real harm), so a person decides.</p>
        <dl>
          <dt>Harmful</dt><dd>The PR broke something that worked, and the later commit repairs it. This demotes the agent&apos;s unit<InfoTip term="unit" /> one rank<InfoTip term="rank" /> and restarts its harm run<InfoTip term="harm_run" />.</dd>
          <dt>Incomplete</dt><dd>The PR only partly fixed its own bug and the later commit finishes the job. Counts for nothing under harm.</dd>
          <dt>False match</dt><dd>The later commit isn&apos;t about this PR. Counts for nothing.</dd>
        </dl>
        <p>An unlabelled candidate<InfoTip term="harm_candidate" /> on a verified PR<InfoTip term="verified_pr" /> holds a promotion back and never demotes. The latest label wins; every label is kept. The rule: <AppLink href="/ui/trust/policy">Trust policy</AppLink>.</p>
        <p>Without the page: <code>ai-audit harm-label list</code> and <code>ai-audit harm-label add &lt;id&gt; &lt;label&gt;</code>, or <code>GET /audit/trust/harm-candidates.json</code> and <code>POST /audit/trust/harm-labels</code> with a person&apos;s credentials (no agent token may label).</p>
      </>}
      choices={numbered(data?.labels ?? [])} ready={!!c} itemError={one.error} retry={() => void one.reload()}>
      {c && <>
        <Meta>
          <span className="mono">{c.repo}</span>
          <ExtLink href={c.pr}>PR #{c.number}</ExtLink>
          <span className="muted">merged {day(c.merged_at)}</span>
          <span className="muted">{[c.agent, c.tier, c.attribution].filter(Boolean).join(" · ")}</span>
        </Meta>
        {!c.counts && <p className="muted">Not verified: this one can&apos;t move a rank.</p>}
        <h2>Later commit <span className="mono">{(c.sha ?? "").slice(0, 12)}</span> <span className="muted">{day(c.at)}</span></h2>
        <p className="muted">Untrusted repo data below: the commit&apos;s own text, shown as written.</p>
        <Code label="Commit subject">{c.subject || "(no subject)"}</Code>
        <Code label="Commit diff">{c.diff || "(no diff: the repo's mirror doesn't have this commit)"}</Code>
      </>}
    </LabelPage>
  );
}
