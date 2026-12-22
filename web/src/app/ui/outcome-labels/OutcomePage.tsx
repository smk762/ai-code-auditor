"use client";
import { Badge, InfoTip } from "@/components/ui";
import { AppLink } from "@/components/AppLink";
import { send, useApi } from "@/lib/api";
import { ago, int } from "@/lib/format";
import { LabelPage, Meta, numbered, PackLink, Said } from "../labelling/LabelPage";
import { useLabelQueue } from "../labelling/queue";

const PATH = "/audit/outcome-labels.json";
const save = async (pack_id: string, label: string) => { await send("post", "/audit/outcome-labels", undefined, { pack_id, label }); };

export function OutcomePage() {
  const { data, error } = useApi(PATH, { query: { index: true } });
  const q = useLabelQueue("outcome", data?.index ?? undefined);
  const id = q.current?.id ?? "";
  const one = useApi(PATH, { query: { id } }, { skip: !id });
  useApi(PATH, { query: { id: q.next?.id ?? "" } }, { skip: !q.next }); // the next item, ready before it is asked for
  const it = one.data?.items.find((x) => x.pack_id === id);
  const need = data?.min_sample ?? 0;
  return (
    <LabelPage q={q} title="Why did this pack end unverified or waived?" error={error} goal={need} skip="unclear" save={save}
      missing={<>No labelling queue yet. Run <code>ai-audit trust</code> (it also runs after every nightly repo audit).</>}
      empty="No pack is unverified or waived right now."
      sub={(t) => <>{int(t.counted)} labelled of {int(need)} needed<InfoTip term="minimum_sample" /> for precision ({int(t.total)} in the queue, built {ago(data?.generated_at)}).
        {t.counted >= need && <> Enough: precision appears on the <AppLink href="/ui/trust">trust page</AppLink> after the next trust refresh.</>}</>}
      how={<p>Pick the real cause<InfoTip term="outcome_cause" /> of a pack that ended unverified<InfoTip term="unverified" /> or resolved on a waiver<InfoTip term="waiver" /> from the text alone. The rules&apos; answer is hidden on purpose: these labels measure the rules (#165). The queue takes the causes in turn, so label it in order. Labels are saved outside git, in the eval dir.</p>}
      choices={numbered((data?.choices ?? []).map((c) => ({ id: c.id, text: c.label })))}
      ready={!!it} itemError={one.error} retry={() => void one.reload()}>
      {it && <>
        <Meta><Badge>{it.outcome}</Badge><span className="mono">{it.repo}</span><PackLink id={it.pack_id} /></Meta>
        <h2>{it.title || it.pack_id}</h2>
        <Said>{it.text || "(no text recorded)"}</Said>
      </>}
    </LabelPage>
  );
}
