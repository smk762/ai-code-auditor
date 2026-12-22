"use client";
import { AppLink } from "@/components/AppLink";
import { Badge, InfoTip } from "@/components/ui";
import { send, useApi } from "@/lib/api";
import { ago, int, plural } from "@/lib/format";
import { Code, LabelPage, Meta, numbered, PackLink, Said } from "../labelling/LabelPage";
import { useLabelQueue } from "../labelling/queue";

const PATH = "/audit/repro-labels.json";
// Where the test source shown came from (#261): the evidence kept it as the bar ran it, or it was looked up.
const SOURCE: Record<string, string> = {
  evidence: "tests as validate_patch ran them", fix_commit: "tests from the fix commit", "origin/dev": "tests as on dev now",
};
const save = async (pack_id: string, label: string) => { await send("post", "/audit/repro-labels", undefined, { pack_id, label }); };

export function ReproPage() {
  const { data, error } = useApi(PATH, { query: { index: true } });
  const q = useLabelQueue("repro", data?.index ?? undefined);
  const id = q.current?.id ?? "";
  const one = useApi(PATH, { query: { id } }, { skip: !id });
  useApi(PATH, { query: { id: q.next?.id ?? "" } }, { skip: !q.next });
  const it = one.data?.items.find((x) => x.pack_id === id);
  const need = data?.min_sample ?? 0;
  const more = it ? it.repro_count - it.repro_tests.length : 0;
  return (
    <LabelPage q={q} title="Does the repro test exercise the bug?" error={error} goal={need} skip="unclear" save={save}
      missing={<>No labelling queue yet. Run <code>ai-audit trust</code> (it also runs after every nightly repo audit).</>}
      empty="No pack is resolved on a repro test right now."
      sub={(t) => <>{int(t.counted)} labelled of {int(need)} needed<InfoTip term="minimum_sample" /> ({int(t.total)} recent repro resolutions in the queue, built {ago(data?.generated_at)}).
        {t.counted >= need && <> Enough: the share appears on the <AppLink href="/ui/trust">trust page</AppLink> after the next trust refresh.</>}</>}
      how={<>
        <p>Read the finding, then the repro<InfoTip term="repro" /> test that resolved it.</p>
        <dl>
          <dt>Exercises the bug</dt><dd>It drives the cited code into the state the finding describes and checks it.</dd>
          <dt>Adjacent<InfoTip term="adjacent_test" /></dt><dd>Right code, wrong property.</dd>
          <dt>Unrelated</dt><dd>It would fail on dev for some other reason.</dd>
        </dl>
        <p>These labels measure the evidence bar<InfoTip term="evidence_bar" /> (#251). They never move a pack. They are saved outside git, in the eval dir.</p>
      </>}
      choices={numbered((data?.choices ?? []).map((c) => ({ id: c.id, text: c.label })))}
      ready={!!it} itemError={one.error} retry={() => void one.reload()}>
      {it && <div className="sides">
        <section aria-label="The finding">
          <Meta><Badge>{it.finding_type || "finding"}</Badge><span className="mono">{it.repo}</span><PackLink id={it.pack_id} /></Meta>
          <h2>{it.title || it.pack_id}</h2>
          <p className="where muted mono">{it.path}{it.line ? `:${it.line}` : ""}</p>
          <Said>{it.description || "(no description recorded)"}</Said>
          {it.snippet && <Code label="Cited code">{it.snippet}</Code>}
        </section>
        <section aria-label="The test">
          <Meta><span className="muted">{plural(it.repro_count, "test")} failed on dev and passed with the fix
            {it.fix_sha && ` · fix ${it.fix_sha.slice(0, 10)}`}{SOURCE[it.source] && ` · ${SOURCE[it.source]}`}</span></Meta>
          {it.note && <p className="muted">{it.note}</p>}
          {it.tests.map((t) => <div key={t.id}><p className="where mono">{t.id}</p><Code label={`Source of ${t.id}`}>{t.source}</Code></div>)}
          <details key={it.pack_id} open={!it.tests.length}>
            <summary>Every repro test id</summary>
            <ul className="ids mono">
              {it.repro_tests.map((t) => <li key={t}>{t}</li>)}
              {more > 0 && <li className="muted">and {int(more)} more</li>}
            </ul>
          </details>
        </section>
      </div>}
    </LabelPage>
  );
}
