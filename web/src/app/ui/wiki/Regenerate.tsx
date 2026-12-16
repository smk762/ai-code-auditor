"use client";
import { useEffect, useRef, useState } from "react";
import { send, useApi } from "@/lib/api";
import { ago, money } from "@/lib/format";

/** Rebuild this repo's stale pages. The status is read every 15 s while a refresh runs; `done` reloads the page's
 *  text when it ends. */
export function Regenerate({ repo, done }: { repo: string; done: () => Promise<void> }) {
  const { data, reload } = useApi("/audit/wiki/{repo}/refresh.json", { path: { repo } });
  const [asking, setAsking] = useState(false);
  const [error, setError] = useState("");
  const running = data?.running ?? false;
  const was = useRef(false);

  useEffect(() => {
    if (was.current && !running) void done();
    was.current = running;
    if (!running) return;
    const timer = setInterval(() => { void reload(); }, 15_000);
    return () => clearInterval(timer);
  }, [running, reload, done]);

  const start = async () => {
    setAsking(true);
    setError("");
    try {
      await send("post", "/audit/wiki/{repo}/regenerate", { path: { repo } });
      await reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    setAsking(false);
  };
  const last = data?.last;
  return (
    <span className="regen">
      <span role="status" className={error ? "err" : undefined}>
        {error || (running ? "A wiki refresh is running (batch jobs usually take a few minutes)"
          : data?.paused ? <span title={data.paused}>Refreshes are paused</span>
            : last ? `Regenerated ${ago(last.finished_at)}: ${last.pages_written.length ? `rebuilt ${last.pages_written.join(", ")}` : "nothing was stale"}, ${money(last.cost_usd)}` : "")}
      </span>
      <button type="button" className="secondary" disabled={asking || running || !!data?.paused} onClick={start}
        title="Rebuild this repo's stale pages now (Batch API, costs a little), then publish">Regenerate</button>
    </span>
  );
}
