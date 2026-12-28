"use client";
import { useRef, useState } from "react";
import { AppLink, ExtLink } from "@/components/AppLink";
import { type Column, DataTable } from "@/components/DataTable";
import { FoldCard, InfoTip } from "@/components/ui";
import type { Json } from "@/lib/api";
import { send, useApi } from "@/lib/api";
import { int, pct, plural, words } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { Code, LabelPage, Meta, numbered } from "../labelling/LabelPage";
import { useLabelQueue } from "../labelling/queue";

const PATH = "/audit/trust/harm-candidates.json";
const day = (iso: string | null) => (iso ?? "").slice(0, 10);
async function post(id: string, label: string, note: string, fix: string) {
  const got = await send("post", "/audit/trust/harm-labels", undefined, { id, label, note, fix });
  return { by: got.by, note: got.note, labelled_at: got.at };
}

export function HarmPage() {
  const { data, error } = useApi(PATH, { query: { index: true, all: true } });
  const q = useLabelQueue("harm", data?.index ?? undefined, { show: "waiting" });
  const id = q.current?.id ?? "";
  const one = useApi(PATH, { query: { id } }, { skip: !id });
  useApi(PATH, { query: { id: q.next?.id ?? "" } }, { skip: !q.next });
  const c = one.data?.items.find((it) => it.id === id);
  const x = c?.context;
  const k = c?.council;
  const score = useApi("/audit/trust/harm-council.json");
  const [picked, setPicked] = useState<Record<string, string>>({}); // item → the commit the label is about
  const fix = picked[id] ?? c?.fix ?? "";
  // A focused radio turns the label keys off, so a click gives the focus up. Arrow keys click a radio too: those keep
  // it, or the next arrow would move to another item.
  const byKey = useRef(false);
  const save = (of: string, label: string, note: string) => post(of, label, note, of === id ? fix : picked[of] ?? "");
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
          <dt>Deferred</dt><dd>What the later commit fixes was known and written down before the merge (a review, an issue) and left for it on purpose. Counts for nothing.</dd>
        </dl>
        <p>An unlabelled candidate<InfoTip term="harm_candidate" /> on a verified PR<InfoTip term="verified_pr" /> holds a promotion back and never demotes. The latest label wins; every label is kept. The rule: <AppLink href="/ui/trust/policy">Trust policy</AppLink>.</p>
        <p>A council of models answers the same question for each item. Its answers stay hidden until you have labelled the item, they decide nothing, and how often they match your first label is counted below.</p>
        <p>Without the page: <code>ai-audit harm-label list</code> and <code>ai-audit harm-label add &lt;id&gt; &lt;label&gt;</code>, or <code>GET /audit/trust/harm-candidates.json</code> and <code>POST /audit/trust/harm-labels</code> with a person&apos;s credentials (no agent token may label).</p>
      </>}
      after={score.data && <Council s={score.data} />} onSaved={() => void score.reload()}
      choices={numbered(data?.labels ?? [])} ready={!!c} itemError={one.error} retry={() => void one.reload()}>
      {c && <>
        <Meta>
          <span className="mono">{c.repo}</span>
          <ExtLink href={c.pr}>PR #{c.number}</ExtLink>
          <span className="muted">merged {day(c.merged_at)}</span>
          <span className="muted">{[c.agent, c.tier, c.attribution].filter(Boolean).join(" · ")}</span>
        </Meta>
        {!c.counts && <p className="muted">Not verified: this one can&apos;t move a rank.</p>}
        {x?.pr_title && <p className="said">{x.pr_title}</p>}
        {!!x?.packs.length && <>
          <h3>The PR&apos;s packs</h3>
          <ul className="packs">
            {x.packs.map((k) => (
              <li key={k.id}>
                <AppLink href={packUrl(k.id)} className="mono">{k.id}</AppLink> {k.title}
                {k.came_back && <div className="warn">Came back ({words(k.came_back)}){k.later && <> as <AppLink href={packUrl(k.later)} className="mono">{k.later}</AppLink></>}{k.later_in_commit && ", which the later commit works"}.</div>}
              </li>
            ))}
          </ul>
        </>}
        {(x?.commits.length ?? 0) > 1 && <fieldset>
          <legend>Which of the PR&apos;s commits is this about? (optional, saved with the label)</legend>
          {[{ sha: "", subject: "The whole PR, or not sure", packs: [], shared: 0 }, ...x!.commits].map((m) => (
            <label key={m.sha} style={{ display: "block" }} onPointerDown={() => { byKey.current = false; }}>
              <input type="radio" name="fix" checked={fix === m.sha}
                onChange={() => setPicked({ ...picked, [id]: m.sha })}
                onKeyDown={() => { byKey.current = true; }}
                onClick={(e) => { if (!byKey.current) e.currentTarget.blur(); }} />{" "}
              {m.sha && <span className="mono">{m.sha.slice(0, 12)} </span>}{m.subject}
              {m.sha && <span className="muted"> · {plural(m.packs.length, "pack")}{!!x!.later_files && `, ${plural(m.shared, "file")} the later commit also changes`}</span>}
            </label>
          ))}
        </fieldset>}
        <h2>Later commit <span className="mono"><ExtLink href={c.pr?.replace(/\/pull\/\d+$/, `/commit/${c.sha}`)}>{(c.sha ?? "").slice(0, 12)}</ExtLink></span> <span className="muted">{day(c.at)}</span></h2>
        <p className="muted">Untrusted repo data below: the repo&apos;s own text, shown as written.</p>
        <Code label="Commit subject">{c.subject || "(no subject)"}</Code>
        {x && <>
          <h3>Where it names PR #{c.number}</h3>
          <p className="muted">This reference is all the matcher saw.</p>
          <Code label="Where the commit names the PR">{x.named}</Code>
          <details className="more"><summary>The whole commit message</summary><Code label="Commit message">{x.message}</Code></details>
          {!!x.later_packs.length && <>
            <h3>The later commit&apos;s packs</h3>
            <ul className="packs">{x.later_packs.map((k) => <li key={k.id}><AppLink href={packUrl(k.id)} className="mono">{k.id}</AppLink> {k.title}</li>)}</ul>
          </>}
          <h3>Files both change</h3>
          {x.shared_files.length
            ? <><p className="muted">{int(x.shared_files.length)} of the PR&apos;s {int(x.pr_files)} and the later commit&apos;s {int(x.later_files)}. They come first in both diffs.</p>
              <ul className="packs mono">{x.shared_files.map((f) => <li key={f}>{f}</li>)}</ul></>
            : <p className="muted">{x.pr_files && x.later_files ? `None: the PR changes ${int(x.pr_files)} and the later commit ${int(x.later_files)} other ones.` : "Not known: the repo's mirror doesn't have both changes."}</p>}
        </>}
        <div className="sides">
          {x && <div><h3>What the PR changed</h3><Code label="PR diff">{x.pr_files ? x.pr_diff : "(no diff: the repo's mirror doesn't have the PR's merge)"}</Code></div>}
          <div><h3>What the later commit changed</h3><Code label="Commit diff">{!x || x.later_files ? c.diff ?? "" : "(no diff: the repo's mirror doesn't have this commit)"}</Code></div>
        </div>
        {k && <>
          <h3>Council</h3>
          {k.hidden
            ? <p className="muted">{k.answered ? `${int(k.answered)} models have answered.` : "No model has answered yet."} What they said shows here once you have labelled it, so the label is yours alone.</p>
            : !k.answered ? <p className="muted">No model answered before this was labelled.</p> : <>
              {k.label ? <p>The council said <b>{words(k.label)}</b>{k.unanimous && " (all of them)"}{k.agrees !== null && <span className={k.agrees ? "muted" : "warn"}>: {k.agrees ? "as your first label did" : "your first label did not"}</span>}.</p>
                : <p className="muted">A seat is still empty, so the council has no answer yet.</p>}
              <ul className="packs">{k.answers.map((a) => <li key={a.model}><span className="mono">{a.model}</span> {words(a.label)}{a.confidence !== null && <span className="muted"> ({pct(a.confidence)} sure)</span>} <span className="muted">{a.reason}</span></li>)}</ul>
            </>}
        </>}
      </>}
    </LabelPage>
  );
}

type Score = Json<"/audit/trust/harm-council.json">;
type Tally = Score["council"] & { model: string };
const TALLY: Column<Tally>[] = [
  { key: "model", label: "Who" },
  { key: "n", label: "Labelled by both", num: true },
  { key: "agree", label: "Same as the person", num: true },
  { key: "harmful_missed", label: "Harm missed", num: true, info: "The person said harmful and this answer did not." },
  { key: "false_harm", label: "Harm called wrongly", num: true, info: "This answer said harmful and the person did not." },
];

function Council({ s }: { s: Score }) {
  return (
    // closed at first: a running score beside the question can lean the next answer
    <FoldCard panel="council" title="Council so far" startClosed>
      <p className="muted">{int(s.seats)} models answer each item (prompt {s.prompt}), never the one whose PR is judged or the one that wrote the later commit. Counted against the person&apos;s first label: {int(s.council.n)} items so far, {int(s.waiting)} answered and waiting for a label{s.council.split ? `, ${int(s.council.split)} where the council split` : ""}.</p>
      <DataTable columns={TALLY} rows={[{ model: "The council", ...s.council }, ...s.members]} keyOf={(r) => r.model} label="The council and each member against the person's first labels" sort={false} />
    </FoldCard>
  );
}
