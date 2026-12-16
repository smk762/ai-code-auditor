"use client";
import { type ChartConfiguration, Chart as ChartJs, registerables } from "chart.js";
import { useEffect, useRef, useState } from "react";

ChartJs.register(...registerables);

/** A colour token's value now ("--series-1" → "#2a78d6"), for a canvas, which can't read CSS variables. */
export const token = (name: string) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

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

/** A Chart.js canvas. `make` builds the config when the chart is drawn (read colours with `token()` there); wrap it
 *  in useCallback over its data, since a new `make` draws the chart again. `label` says in words what it shows: a
 *  canvas is blank to a screen reader, so also give the numbers in a table or a sentence beside it. */
export function Chart({ make, label, height = 220 }: { make: () => ChartConfiguration; label: string; height?: number }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const turn = useThemeTurn();
  useEffect(() => {
    if (!canvas.current) return;
    ChartJs.defaults.color = token("--text-secondary");
    ChartJs.defaults.borderColor = token("--grid");
    ChartJs.defaults.font.family = getComputedStyle(document.body).fontFamily;
    const config = make();
    const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
    const chart = new ChartJs(canvas.current, {
      ...config,
      options: { responsive: true, maintainAspectRatio: false, ...(still ? { animation: false as const } : {}), ...config.options },
    } as ChartConfiguration);
    return () => chart.destroy();
  }, [make, turn]);
  return <div className="chart" style={{ height }}><canvas ref={canvas} role="img" aria-label={label} /></div>;
}
