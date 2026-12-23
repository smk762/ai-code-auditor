"use client";
import { type ChartConfiguration, Chart as ChartJs, registerables } from "chart.js";
import { useEffect, useRef, useState } from "react";
import type { ChartSpec } from "@/lib/charts";
import { token } from "@/lib/palette";

ChartJs.register(...registerables);

/** A colour token's value now, for a canvas. A preset (lib/charts.ts) reads its own; ask lib/palette.ts which token. */
export { token };

/** Counts up each time the theme changes, so a chart drawn with the old colours is drawn again. */
function useThemeTurn(): number {
  const [turn, setTurn] = useState(0);
  useEffect(() => {
    const on = () => setTurn((t) => t + 1);
    const mq = matchMedia("(prefers-color-scheme: dark)");
    mq.addEventListener("change", on);
    document.addEventListener("ui:themechange", on);
    return () => { mq.removeEventListener("change", on); document.removeEventListener("ui:themechange", on); };
  }, []);
  return turn;
}

type Source =
  /** A preset from lib/charts.ts. It is drawn again only when its data changes, so build it inline. */
  | { spec: ChartSpec; make?: undefined }
  /** A config of the page's own: wrap `make` in useCallback over its data, since a new `make` draws the chart again. */
  | { make: () => ChartConfiguration; spec?: undefined };

/** A Chart.js canvas, drawn from a preset (`spec`) or from the page's own config (`make`, which reads colours with
 *  `token()`). `label` says in words what it shows: a canvas is blank to a screen reader, so the numbers also go in a
 *  table (ChartCard does both). `height` is in pixels; a preset that knows its own (a bar per row) says it. */
export function Chart({ make, spec, label, height }: Source & { label: string; height?: number }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const turn = useThemeTurn();
  const build = (spec ? spec.make : make) as () => ChartConfiguration;
  const latest = useRef(build);
  useEffect(() => { latest.current = build; });
  const drawn = spec ? spec.key : make; // what a new drawing waits for
  useEffect(() => {
    if (!canvas.current) return;
    ChartJs.defaults.color = token("--text-secondary");
    ChartJs.defaults.borderColor = token("--grid");
    ChartJs.defaults.font.family = getComputedStyle(document.body).fontFamily;
    const config = latest.current();
    const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
    const chart = new ChartJs(canvas.current, {
      ...config,
      options: { responsive: true, maintainAspectRatio: false, ...(still ? { animation: false as const } : {}), ...config.options },
    } as ChartConfiguration);
    return () => chart.destroy();
  }, [drawn, turn]);
  return <div className="chart" style={{ height: height ?? spec?.height ?? 220 }}><canvas ref={canvas} role="img" aria-label={label} /></div>;
}
