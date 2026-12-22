"use client";
import { useMemo } from "react";
import { Badge, InfoTip } from "@/components/ui";
import { send, useApi } from "@/lib/api";
import { int } from "@/lib/format";
import { type Choice, LabelPage, Meta, numbered, Said } from "../labelling/LabelPage";
import { useLabelQueue } from "../labelling/queue";

const save = async (id: string, label: string) => { await send("post", "/audit/class-relabel", undefined, { id, label }); };

export function RelabelPage() {
  const { data, error } = useApi("/audit/class-relabel.json");
  const rows = useMemo(() => data?.items.map((it) => ({ id: it.id, label: it.relabel })), [data]);
  const q = useLabelQueue(`relabel-${data?.version ?? ""}`, rows, { blind: true });
  const it = data?.items.find((x) => x.id === q.current?.id);
  const means = (id: string) => data?.choices.find((c) => c.id === id)?.description ?? "";
  const quick: Choice[] = it && data ? numbered([
    { id: it.label, text: `Keep ${it.label}` },
    ...data.new_classes.filter((c) => c !== it.label).map((c) => ({ id: c, text: c })),
  ]).map((c) => ({ ...c, title: means(c.id) })) : [];
  const rare: Choice[] = (data?.choices ?? []).filter((c) => !quick.some((x) => x.id === c.id))
    .map((c) => ({ id: c.id, text: `${c.id}${c.guard !== "none" ? " (guard)" : ""}`, title: c.description, rare: true }));
  const moved = q.rows?.filter((r) => r.label && r.label !== data?.items.find((x) => x.id === r.id)?.label).length;
  return (
    <LabelPage q={q} title="Does a new class take this finding?" error={error} save={save}
      missing="Nothing to relabel: the current class prompt has no relabel round, or there is no gold set." empty="No gold row is queued."
      sub={(t) => <>{int(t.answered)} of {int(t.total)} done ({int(moved)} moved), {int(data?.items.filter((x) => x.set === "test").length)} of them held-out, for class prompt {data?.version}.</>}
      how={<>
        <p>The class taxonomy gained classes (#360). These gold<InfoTip term="gold_set" /> findings were labelled before they existed.</p>
        <dl>{data?.new_classes.map((c) => <NewClass key={c} id={c} means={means(c)} />)}</dl>
        <p>Each finding is here because a new class&apos;s title rule takes it or its text uses their words, which doesn&apos;t mean it belongs there. <b>Keep</b> the current label (the adjudicated one where a second labeller settled it) when it still fits best; otherwise pick the class it is now. Classify by the root mechanism<InfoTip term="root_mechanism" />, as before.</p>
        <p>Do this before any answer from the new prompt is seen: the held-out<InfoTip term="held_out" /> (<code>test</code>) rows measure it. Saved outside git, in the eval dir.</p>
      </>}
      choices={[...quick, ...rare]} ready={!!it}>
      {it && <>
        <Meta><Badge>{it.set || "dev"}</Badge><span className="muted">current label <b className="mono">{it.label}</b></span></Meta>
        <h2>{it.title || "(no title)"}</h2>
        <Said>{it.desc || "(no description recorded)"}</Said>
      </>}
    </LabelPage>
  );
}

const NewClass = ({ id, means }: { id: string; means: string }) => <><dt className="mono">{id}</dt><dd>{means}</dd></>;
