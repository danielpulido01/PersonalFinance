import { ApiError } from "../../api/client";
import type { DecimalString } from "../../types/money";
import type { MacroObservations } from "./api";

export function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return "Something went wrong.";
}

/**
 * Group the integer digits of a decimal string ("-1234567.50000000" -> "-1,234,567.5").
 * Pure string manipulation: the value is never converted to a binary float.
 */
export function formatDecimal(value: DecimalString): string {
  const match = /^(-?)(\d+)(?:\.(\d+))?$/.exec(value.trim());
  if (!match) return value;
  const [, sign = "", int = "0", frac = ""] = match;
  const grouped = int.replace(/^0+(?=\d)/, "").replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const trimmed = frac.replace(/0+$/, "");
  return `${sign}${grouped}${trimmed ? `.${trimmed}` : ""}`;
}

/** Split text into plain and highlighted segments from [start, end) ranges. */
export function segments(
  text: string,
  highlights: { start: number; end: number }[],
): { text: string; mark: boolean }[] {
  const out: { text: string; mark: boolean }[] = [];
  let pos = 0;
  const sorted = [...highlights].sort((a, b) => a.start - b.start);
  for (const h of sorted) {
    const start = Math.max(pos, Math.min(h.start, text.length));
    const end = Math.max(start, Math.min(h.end, text.length));
    if (start > pos) out.push({ text: text.slice(pos, start), mark: false });
    if (end > start) out.push({ text: text.slice(start, end), mark: true });
    pos = end;
  }
  if (pos < text.length) out.push({ text: text.slice(pos), mark: false });
  return out;
}

/** Only http(s) links to SEC are rendered as links (defense in depth for source URLs). */
export function isSecUrl(url: string): boolean {
  try {
    const parsed = new URL(url);
    return (
      parsed.protocol === "https:" &&
      (parsed.hostname === "www.sec.gov" || parsed.hostname === "data.sec.gov")
    );
  } catch {
    return false;
  }
}

export type MacroSeriesId = "CPIAUCSL" | "FEDFUNDS" | "DGS10";

/**
 * Colorblind-safe categorical slots (validated order: blue, orange, aqua). One series per
 * chart: the three FRED series have different units, so they are small multiples, never a
 * dual-axis chart. Color follows the series, not its position.
 */
export const SERIES_COLORS: Record<MacroSeriesId, string> = {
  CPIAUCSL: "#257de0",
  FEDFUNDS: "#f47230",
  DGS10: "#00b894",
};

export interface Point {
  date: string;
  /** For plotting only; null = missing observation (drawn as a gap, never as zero). */
  value: number | null;
  raw: string | null;
}

export function toPoints(data: MacroObservations): Point[] {
  return data.observations.map((o) => ({
    date: o.date,
    // Number() is used only to position marks on the chart; displayed values stay strings.
    value: o.value === null ? null : Number(o.value),
    raw: o.value,
  }));
}
