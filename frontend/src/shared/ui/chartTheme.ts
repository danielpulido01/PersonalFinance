/**
 * Shared chart constants. Categorical slots are in validated order (adjacent pairs pass the CVD and
 * contrast checks on white). SVG presentation attributes need literal colors, so the few
 * values that also exist in index.css are repeated here and nowhere else.
 */
export const SERIES = {
  petrol: "#0082a0",
  ochre: "#c27c00",
  oxide: "#a8324e",
  indigo: "#5b55b5",
} as const;

const INK_MUTED = "#4a5d62";

export const GRID_COLOR = "#dfe6e7";
export const ZERO_LINE_COLOR = "#8fa0a3";
export const HOVER_FILL = "#eef3f3";

export const AXIS = {
  tick: { fill: INK_MUTED, fontSize: 12 },
  axisLine: false,
  tickLine: false,
} as const;

export const CATEGORY_TICK = { fill: "#14262b", fontSize: 13 } as const;

export const CHART_MARGIN = { top: 12, right: 16, bottom: 4, left: 0 } as const;

const compact = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 });

/** Axis ticks only; exact values are always in the tooltip and the table view. */
export function formatTick(value: number): string {
  return compact.format(value);
}
