"use client";
import { useSearchParams } from "next/navigation";
import { useMemo } from "react";
import { InfoTip } from "@/components/ui";
import { send, useApi } from "@/lib/api";
import { ago, int } from "@/lib/format";
import { type Choice, LabelPage, Said } from "../labelling/LabelPage";
import { useLabelQueue } from "../labelling/queue";

type Mode = "" | "recheck" | "settle";
const TITLE: Record<Mode, string> = {
  "": "Which class of mistake is this?", recheck: "Does the label meet its definition?", settle: "Pick the class again",
};
const DONE: Record<Mode, string> = { "": "labelled", recheck: "re-checked", settle: "re-picked" };
const EMPTY: Record<Mode, string> = { "": "The blind set is empty.", recheck: "Nothing to re-check.", settle: "Nothing to re-pick." };

async function save(mode: Mode, id: string, label: string) {
  if (mode === "recheck") await send("post", "/audit/class-gold/recheck", undefined, { id, label });
  else if (mode === "settle") await send("post", "/audit/class-gold/settle", undefined, { id, label });
  else await send("post", "/audit/class-gold", undefined, { id, label });
}

export function GoldPage() {
  const params = useSearchParams();
  const mode: Mode = params.has("recheck") ? "recheck" : params.has("settle") ? "settle" : "";
  return <Gold key={mode} mode={mode} />;
}

function Gold({ mode }: { mode: Mode }) {
  const { data, error } = useApi("/audit/class-gold.json", { query: { recheck: mode === "recheck" || undefined, settle: mode === "settle" || undefined } });
  const rows = useMemo(() => data?.items.map((it) => ({ id: it.id, label: it.label })), [data]);
  const q = useLabelQueue(`gold-${mode}-${data?.set ?? ""}`, rows, { blind: true });
  const it = data?.items.find((x) => x.id === q.current?.id);
  const choices: Choice[] = (data?.choices ?? []).map((c) => ({
    id: c.id, text: c.id, title: c.description, before: mode === "recheck" && it?.first === c.id, keyed: c.id === "unclear" ? "u" : undefined,
  }));
  return (
    <LabelPage q={q} title={TITLE[mode]} error={error} howKey={mode} choices={choices} ready={!!it} empty={EMPTY[mode]}
      clears={mode !== "settle"} save={(id, label) => save(mode, id, label)}
      missing={<>No blind set yet. Run <code>ai-audit eval classes --blind-set 100</code>.</>}
      sub={(t) => <>{int(t.answered)} of {int(t.total)} {DONE[mode]} (set {data?.set}, sampled {ago(data?.generated_at)}).</>}
      how={<><How mode={mode} recheck={data?.recheck ?? []} /><p>Labels are saved outside git, in the eval dir.</p></>}
      after={!!data?.items.length && (
        <section className="card defs"><h2>What each class means</h2>
          <dl>{data.choices.map((c) => <Definition key={c.id} {...c} />)}</dl>
        </section>
      )}>
      {it && <>
        {/* the first label is sent and shown on a re-check only; a settle round must not say what was picked before */}
        {mode === "recheck" && <p className="muted">Your first label: <b className="mono">{it.first}</b> (dashed). Its definition: {data?.choices.find((c) => c.id === it.first)?.description}</p>}
        {it.path && <p className="where mono">{it.path}</p>}
        <h2>{it.title || "(no title)"}</h2>
        <Said>{it.desc || "(no description recorded)"}</Said>
      </>}
    </LabelPage>
  );
}

const Definition = ({ id, description }: { id: string; description: string }) => <><dt className="mono">{id}</dt><dd>{description}</dd></>;

function How({ mode, recheck }: { mode: Mode; recheck: string[] }) {
  if (mode === "recheck") return (
    <p>Re-checking every finding in the set you labelled {recheck.map((c, i) => <span key={c}>{i > 0 && " or "}<b>{c}</b></span>)}, against the written definitions. Pick by the <b>root mechanism</b><InfoTip term="root_mechanism" />: a wrong value or a wrong branch with nothing stored or swallowed is <b>logic_error</b>. Keep your first label by picking it (dashed); <b>unclear</b> drops the finding from the gold set<InfoTip term="gold_set" />. No model answer is shown.</p>
  );
  if (mode === "settle") return (
    <p>Some of these findings the classifier got right and some it missed; you aren&apos;t told which, or what you picked before. Pick each afresh by the <b>root mechanism</b><InfoTip term="root_mechanism" />, against the definitions below. <b>unclear</b> drops the finding from the set.</p>
  );
  return <>
    <p>A fresh blind<InfoTip term="blind_set" /> held-out<InfoTip term="held_out" /> set for the finding classifier: findings nobody has labelled, in a fixed random order. You see the finding&apos;s text only. Pick the class by the <b>root mechanism</b><InfoTip term="root_mechanism" />, not the consequence.</p>
    <dl>
      <dt>undecodable_input</dt><dd>Only when the decode itself is the failure. When it is one of several ways bad input fails, or which error surfaces depends on the path, it is <b>unhandled_error</b>.</dd>
      <dt>test_quality</dt><dd>Only for a finding in a test file (the path above the title). A gap in non-test code is classed by its mechanism.</dd>
      <dt>resource_leak</dt><dd>A handle or process never released, or left running. <b>unbounded_resource</b> is input or work with no upper bound.</dd>
      <dt>logic_error</dt><dd>A plain logic bug that fits no other class.</dd>
      <dt>unclear</dt><dd>When the text can&apos;t tell you.</dd>
    </dl>
  </>;
}
