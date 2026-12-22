import type { ChartSpec } from "@/lib/charts";

/** The same room for the value axis on charts stacked in one card, so a day's bars stand one under the other
 *  whatever the widths of their axis labels. (Two measures never share an axis: each gets its own chart.) */
export function aligned(spec: ChartSpec, width = 52): ChartSpec {
  return { ...spec, make: () => {
    const config = spec.make();
    const y = (config.options as { scales?: { y?: { afterFit?: (scale: { width: number }) => void } } } | undefined)?.scales?.y;
    if (y) y.afterFit = (scale) => { scale.width = width; };
    return config;
  } };
}
