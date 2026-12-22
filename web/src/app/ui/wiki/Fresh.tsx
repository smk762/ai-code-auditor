/** How far the code the wiki was built from trails the dev tip. Nothing when either is unknown. */
export function Fresh({ behind, commits, tip }: { behind: boolean | null; commits: number | null; tip: string | null }) {
  if (behind === null) return null;
  if (!behind) return <span className="wiki-fresh ok">up to date with dev</span>;
  return (
    <span className="wiki-fresh warn" title={tip ? `dev tip ${tip.slice(0, 10)}` : undefined}>
      {commits === null ? "behind dev" : `${commits.toLocaleString()} commit${commits === 1 ? "" : "s"} behind dev`}
    </span>
  );
}
