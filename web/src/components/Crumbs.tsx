"use client";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { Fragment } from "react";
import { useKeys } from "@/lib/keys";
import { around, markReturn, useTrail } from "@/lib/trail";
import { AppLink } from "./AppLink";

export type Crumb = { label: string; href?: string };

/** Where a detail page sits, and the way to its neighbours: "Runs › nightly-123", with previous and next through the
 *  list it was opened from. `list` names that list (useRecordTrail) and `base` is its address; the crumb with that
 *  address leads back to the filters and scroll position it was left at. Keys: J next, K previous. */
export function Crumbs({ items, list, base, id, urlOf }: {
  items: Crumb[]; list?: string; base?: string; id?: string; urlOf?: (id: string) => string;
}) {
  const trail = useTrail(list ?? "", base ?? "");
  const step = list && trail ? around(trail.ids, id ?? null) : { at: -1, prev: null, next: null };
  const go = (to: string | null) => (to && urlOf ? () => { window.location.assign(urlOf(to)); } : undefined);
  useKeys({ j: go(step.next), k: go(step.prev) });
  return (
    <div className="crumbs">
      <nav aria-label="Breadcrumb">
        <ol>
          {items.map((c, i) => {
            const back = c.href && c.href === base && trail ? trail.url : c.href;
            return (
              <li key={`${i}:${c.label}`}>
                {back ? <AppLink href={back} onClick={() => markReturn(back)}>{c.label}</AppLink>
                  : <span aria-current={i === items.length - 1 ? "page" : undefined}>{c.label}</span>}
              </li>
            );
          })}
        </ol>
      </nav>
      {step.at >= 0 && trail && urlOf && (
        <Stepper at={step.at} of={trail.ids.length} prev={step.prev} next={step.next}
          link={(to, label, body) => <a className="btn" href={urlOf(to)} title={label} aria-label={label}>{body}</a>} />
      )}
    </div>
  );
}

/** "3 of 50" between two arrows. `link` draws an arrow that leads somewhere. */
export function Stepper({ at, of, prev, next, link }: {
  at: number; of: number; prev: string | null; next: string | null;
  link: (to: string, label: string, body: React.ReactNode) => React.ReactNode;
}) {
  const arrow = (to: string | null, label: string, body: React.ReactNode) =>
    <Fragment>{to ? link(to, label, body) : <span className="btn" aria-hidden="true" data-off>{body}</span>}</Fragment>;
  return (
    <div className="stepper">
      {arrow(prev, "Previous (K)", <ChevronLeft size={14} aria-hidden="true" />)}
      <span className="muted">{(at + 1).toLocaleString()} of {of.toLocaleString()}</span>
      {arrow(next, "Next (J)", <ChevronRight size={14} aria-hidden="true" />)}
    </div>
  );
}
