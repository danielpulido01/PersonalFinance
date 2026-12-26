import type { CashFlowReport, Total } from "./api";
import { monthsBetween, toChartNumber } from "./format";

/**
 * Trend series in the validated categorical order (dataviz reference palette, slots 1-4; the
 * adjacent pairs pass the CVD checks). Slots 2-4 are below 3:1 on white, so every value is also
 * available in the table view below the chart.
 */
export const TREND_SERIES = [
  { key: "eligible_income", label: "Income", color: "#257de0" },
  { key: "consumption", label: "Consumption", color: "#f47230" },
  { key: "fees", label: "Fees", color: "#00b894" },
  { key: "household_savings", label: "Savings", color: "#f2a600" },
] as const;

type SeriesKey = (typeof TREND_SERIES)[number]["key"];

export interface TrendRow {
  month: string;
  /** False when the API returned no postings for the month (drawn as a gap, never as zero). */
  hasData: boolean;
  totals: Partial<Record<SeriesKey | "savings_rate", Total>>;
  /** Plot values only; null = unknown or no postings. */
  plot: Partial<Record<SeriesKey, number | null>>;
}

/** One row per month in the range; months without postings and unknown totals stay null. */
export function trendRows(report: CashFlowReport): TrendRow[] {
  const byMonth = new Map(report.monthly.map((m) => [m.month, m.totals]));
  return monthsBetween(report.start, report.end).map((month) => {
    const totals = byMonth.get(month);
    const row: TrendRow = { month, hasData: totals !== undefined, totals: {}, plot: {} };
    for (const s of TREND_SERIES) {
      const t = totals?.[s.key];
      if (t) row.totals[s.key] = t;
      row.plot[s.key] = toChartNumber(t?.value);
    }
    if (totals?.savings_rate) row.totals.savings_rate = totals.savings_rate;
    return row;
  });
}
