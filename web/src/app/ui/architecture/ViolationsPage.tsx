"use client";
import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { AppLink } from "@/components/AppLink";
import { Pager } from "@/components/Pager";
import { Card, Empty, PageHead, Pick, Severity, StaleNote, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { ago, plural, words } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { movedTo } from "./moved";
import { Chips, PackLink, RepoLink } from "./parts";

const FILTERS = { rule: "", repo: "", offset: "0" };
const LIMIT = 200;

export function ViolationsPage() {
  const router = useRouter();
  useEffect(() => {
    const to = movedTo(window.location.hash, window.location.search);
    if (to) router.replace(to);
  }, [router]);

  const { state: f, set } = useUrlState(FILTERS);
  const offset = Math.max(0, Number(f.offset) || 0);
  const { data, error } = useApi("/audit/architecture/violations.json", { query: { rule: f.rule, repo: f.repo, limit: LIMIT, offset } });
  const all = data ? Object.values(data.by_rule).reduce((a, b) => a + b, 0) : 0;
  return (
    <>
      <PageHead title="Architecture violations" sub={data?.source ? (
        <>
          {plural(all, "violation")} in the latest ecosystem run
          {data.source === "markdown" ? " (read from the markdown report; the next run also writes JSON)" : data.generated_at ? `, ${ago(data.generated_at)}` : ""}
          {" · "}<AppLink href="/ui/reports/architecture_violations.md">report</AppLink>
          {" · "}<AppLink href="/ui/topology">ecosystem map</AppLink>
        </>
      ) : undefined} />
      <Card hint={<>Places where a repo breaks a rule in <span className="mono">config/architecture_rules.yaml</span>. Each is filed as a pack; the run closes it once it no longer finds the violation.</>}>
        {data && <StaleNote error={error} />}
        {!data ? <Waiting error={error} /> : !data.source ? <Empty>No architecture report yet: it is written by the ecosystem run.</Empty> : (
          <>
            <Chips label="Filter by rule" value={f.rule} onChange={(rule) => set({ rule, offset: "" })} options={[
              { value: "", label: "all", count: all },
              ...Object.entries(data.by_rule).map(([value, count]) => ({ value, label: words(value), count })),
            ]} />
            <div className="toolbar"><Pick label="Repo" value={f.repo} onChange={(repo) => set({ repo, offset: "" })} options={data.by_repo} /></div>
            {!data.violations.length ? <Empty>{data.total ? "Nothing on this page." : all ? "No violations match these filters." : "No architecture violations detected."}</Empty> : (
              <div className="table-wrap"><table>
                <thead><tr><th>Severity</th><th>Rule</th><th>Repo</th><th>Where</th><th>Evidence</th><th>Pack</th></tr></thead>
                <tbody>
                  {data.violations.map((v, i) => (
                    <tr key={`${v.rule}:${v.path}:${i}`}>
                      <td><Severity value={v.severity} /></td>
                      <td>{words(v.rule)}</td>
                      <td>{v.repo ? <RepoLink name={v.repo} /> : <span className="muted">—</span>}</td>
                      <td className="mono arch-path">{v.path}</td>
                      <td className="arch-ev">{v.evidence}</td>
                      <td>{v.pack ? <PackLink pack={v.pack} /> : <span className="muted">—</span>}</td>
                    </tr>
                  ))}
                </tbody>
              </table></div>
            )}
            <Pager offset={offset} limit={LIMIT} total={data.total} go={(o) => { set({ offset: String(o) }); window.scrollTo(0, 0); }} />
          </>
        )}
      </Card>
    </>
  );
}
