"use client";
// The repo the Work pages are about: `?repo=` in the address, else the one picked last in this browser.
import { useCallback, useEffect, useRef } from "react";
import type { Json } from "@/lib/api";
import { int } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { usePref } from "@/lib/prefs";

export type RepoWork = Json<"/audit/work/history.json">["repos"][number];
const REPO = { repo: "" };

export function useRepo(): [string, (repo: string) => void] {
  const { state, set } = useUrlState(REPO);
  const [kept, keep] = usePref("work-repo");
  const seen = useRef("");
  useEffect(() => {
    // Only a change of address is remembered: clearing the repo updates `kept` a moment before the address does.
    if (state.repo !== seen.current) {
      seen.current = state.repo;
      // and only if the address still says so: it changes at once, this state a moment later
      if (state.repo && new URLSearchParams(window.location.search).get("repo") === state.repo) keep(state.repo);
    }
    if (!state.repo && kept) set({ repo: kept }); // so a copied link names the repo
  }, [state.repo, kept, keep, set]);
  const choose = useCallback((repo: string) => { keep(repo); set({ repo }); }, [keep, set]);
  return [state.repo || kept, choose];
}

/** `every`: "" is every repo, not none chosen yet. */
export function RepoPick({ repos, value, onChange, every = false }: {
  repos: RepoWork[]; value: string; onChange: (repo: string) => void; every?: boolean;
}) {
  const open = repos.reduce((n, r) => n + r.todo + r.unverified, 0);
  return (
    <label>Repo{" "}
      <select value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">{every ? `all repos${repos.length ? ` (${int(open)} open)` : ""}` : "choose…"}</option>
        {value && !repos.some((r) => r.repo === value) && <option value={value}>{value}</option>}
        {repos.map((r) => (
          <option key={r.repo} value={r.repo}>
            {r.repo} ({int(r.todo + r.unverified)} open{r.in_flight ? `, ${int(r.in_flight)} in flight` : ""})
          </option>
        ))}
      </select>
    </label>
  );
}

/** Every repo with its open work, to start from when none is picked. */
export function RepoTable({ repos, onChange }: { repos: RepoWork[]; onChange: (repo: string) => void }) {
  return (
    <div className="table-wrap"><table>
      <thead><tr><th>Repo</th><th className="num">To do</th><th className="num">In flight</th><th className="num">Unverified</th></tr></thead>
      <tbody>
        {repos.map((r) => (
          <tr key={r.repo}>
            <td><button type="button" className="linklike" onClick={() => onChange(r.repo)}>{r.repo}</button></td>
            <td className="num">{int(r.todo)}</td><td className="num">{int(r.in_flight)}</td><td className="num">{int(r.unverified)}</td>
          </tr>
        ))}
      </tbody>
    </table></div>
  );
}
