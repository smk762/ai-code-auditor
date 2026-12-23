"use client";
import type { ReactNode } from "react";
import { Badge, InfoTip } from "@/components/ui";
import { type Json, send, useApi } from "@/lib/api";
import { ago, int, words } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { LabelPage, Meta, numbered, PackLink, Said } from "../labelling/LabelPage";
import { useLabelQueue } from "../labelling/queue";

const PATH = "/audit/recurrence-labels.json";
type Side = Json<typeof PATH>["items"][number]["later"];
type Round = "" | "recheck" | "matched";

const TITLE: Record<Round, string> = {
  "": "Did the resolved issue come back?", recheck: "Recheck: the same defect, or not?", matched: "Did the defect come back?",
};
const MISSING: Record<Round, ReactNode> = {
  "": <>No pair queue yet. Run <code>ai-audit embeddings pairs</code> on a DB with finding embeddings.</>,
  recheck: <>No recheck round yet. Run <code>ai-audit embeddings recheck</code> after a judge run.</>,
  matched: <>No matched round yet. Run <code>ai-audit embeddings matched</code>.</>,
};
const REPORT: Record<Round, string> = {
  "": "ai-audit embeddings labels", recheck: "ai-audit embeddings recheck --report", matched: "ai-audit embeddings matched --report",
};

const HOW: Record<Round, ReactNode> = {
  "": <>
    <p>First is a finding that was resolved. Second is a later finding in the same repo, close in meaning, that today&apos;s same-file matcher<InfoTip term="same_file_matcher" /> doesn&apos;t link.</p>
    <dl>
      <dt>Same issue</dt><dd>The resolved defect is back, perhaps in moved or split code, or reworded.</dd>
      <dt>Same area, different defect</dt><dd>The same code or pattern, but another bug.</dd>
      <dt>Unrelated</dt><dd>Nothing to do with each other.</dd>
    </dl>
    <p>These labels measure what the matcher misses (#334). They never move a pack.</p>
  </>,
  recheck: <>
    <p>A blind recheck<InfoTip term="blind_recheck" /> (#336). The first finding was resolved; the second was reported after that.</p>
    <dl>
      <dt>Same issue</dt><dd>The same defect is present again. It may have moved, been split or merged, or be worded differently, but <i>fixing one would have fixed the other</i>; you&apos;d link them in a tracker as &ldquo;this came back&rdquo;.</dd>
      <dt>Same area, distinct defect</dt><dd>The same code area, component or pattern, but both could be true at once and each needs its own fix. A shared bug class (two different missing timeouts, two different unvalidated inputs) goes here.</dd>
      <dt>Unrelated</dt><dd>Different defects in different areas.</dd>
    </dl>
    <p>Some pairs are disputed and some aren&apos;t; the page doesn&apos;t say which. Your round-1 labels are kept as they were.</p>
  </>,
  matched: <>
    <p>Is the second finding the first one&apos;s defect again?<InfoTip term="matcher_check" /> The first was resolved; the second was reported later in the same repo.</p>
    <dl>
      <dt>Same issue</dt><dd>The same defect is present again, perhaps moved, split, merged or reworded, but <i>fixing one would have fixed the other</i>.</dd>
      <dt>Same area, distinct defect</dt><dd>The same code area, component or pattern, but both could be true at once and each needs its own fix; a shared bug class goes here.</dd>
      <dt>Unrelated</dt><dd>Different defects in different areas.</dd>
    </dl>
    <p>Some pairs are ones the recurrence metric counts as a fix that didn&apos;t hold and some aren&apos;t; the page doesn&apos;t say which.</p>
  </>,
};

export function RecurrencePage() {
  const { state } = useUrlState({ round: "" });
  const round: Round = state.round === "recheck" || state.round === "matched" ? state.round : "";
  return <Pairs key={round} round={round} />;
}

function Pairs({ round }: { round: Round }) {
  // The later rounds are blind to everything but the two findings. A pack's page shows its links and history, and a
  // pair's id names both packs, so neither is on the page or in its address.
  const blind = round !== "";
  const { data, error } = useApi(PATH, { query: { round, index: true } });
  const q = useLabelQueue(`recurrence${round && `-${round}`}`, data?.index ?? undefined, { blind });
  const id = q.current?.id ?? "";
  const one = useApi(PATH, { query: { round, id } }, { skip: !id });
  useApi(PATH, { query: { round, id: q.next?.id ?? "" } }, { skip: !q.next });
  const it = one.data?.items.find((x) => x.pair_id === id);
  const need = data?.min_sample ?? 0;
  return (
    <LabelPage q={q} title={TITLE[round]} error={error} goal={need} skip="unclear" howKey={round} missing={MISSING[round]}
      empty="No candidate pairs: no resolved pack has a close later pack the matcher misses."
      save={async (pair_id, label) => { await send("post", "/audit/recurrence-labels", undefined, { pair_id, label, round }); }}
      sub={(t) => <>{blind ? <>{int(t.counted)} of {int(t.total)} labelled.</>
        : <>{int(t.counted)} labelled of {int(need)} needed<InfoTip term="minimum_sample" />, {int(t.total)} pairs in all (from {int(data?.sampled)} sampled resolved packs, built {ago(data?.generated_at)}).</>}
        {" "}The report is <code>{REPORT[round]}</code>.</>}
      how={<>{HOW[round]}<p>Labels are saved outside git, in the eval dir.</p></>}
      choices={numbered((data?.choices ?? []).map((c) => ({ id: c.id, text: c.label })))}
      ready={!!it} itemError={one.error} retry={() => void one.reload()}>
      {it && <>
        <Meta><span className="mono">{it.repo}</span><span className="muted">{it.same_file ? "same file" : "another file"}</span></Meta>
        <div className="sides">
          <Finding name="Resolved" s={it.resolved} blind={blind} />
          <Finding name="Later" s={it.later} blind={blind} status />
        </div>
      </>}
    </LabelPage>
  );
}

function Finding({ name, s, blind, status = false }: { name: string; s: Side; blind: boolean; status?: boolean }) {
  const resolved = blind && status ? "" : s.resolved_at; // the later finding has one only when its status is resolved
  return (
    <section aria-label={`${name} finding`}>
      <Meta><Badge>{name.toLowerCase()}</Badge>{!blind && status && <span className="muted">{words(s.status)}</span>}{!blind && <PackLink id={s.pack_id} />}</Meta>
      <h2>{s.title || "(no title)"}</h2>
      <p className="where muted mono">{s.path || "(no file)"}{s.line ? `:${s.line}` : ""}{[s.finding_type, s.finding_class].filter(Boolean).map((x) => ` · ${x}`)}</p>
      <p className="where muted">found {s.detected_at.slice(0, 10)}{resolved ? ` · resolved ${resolved.slice(0, 10)}` : ""}</p>
      <Said>{s.description || "(no description recorded)"}</Said>
    </section>
  );
}
