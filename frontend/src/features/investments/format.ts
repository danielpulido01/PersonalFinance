import { sumDecimals, toChartNumber } from "../../shared/format/money";
import type { DecimalString } from "../../shared/format/money";
import type { RangePreset } from "../../shared/dateRange";
import { isoDate } from "../../shared/format/dates";
import { reasonLabel } from "../../shared/format/reasons";
import type { Holding, HoldingsReport, TwrMetric } from "./api";

/** The text for a portfolio reason or quality code. */
export function portfolioReason(code: string | null | undefined): string {
  return reasonLabel(code || "input_unknown", "portfolio");
}

const METHODS: Record<string, string> = {
  twr_exact_end_of_day_flows: "Time-weighted return (exact, end-of-day flows)",
  modified_dietz_end_of_day_flows: "Modified Dietz (approximation, end-of-day flows)",
  end_minus_start_minus_net_external_flows: "End value − start value − net external flows",
  market_value_over_total_positive_known_value: "Market value / total known positive value",
  fifo_economic_event_fx: "FIFO lots, event-date FX (economic, not tax)",
};

export function methodLabel(method: string): string {
  return METHODS[method] ?? method;
}

/** Badges for a holding line: stale/missing status, broker-snapshot inputs and quality flags. */
export function holdingBadges(h: Holding): string[] {
  const out: string[] = [];
  if (h.status === "missing") out.push("Missing value");
  else if (h.status === "stale") out.push("Stale");
  if (h.price_source === "broker_snapshot") out.push("Snapshot price");
  if (h.quantity_source === "snapshot" || h.quantity_source === "snapshot_rollforward") {
    out.push(
      h.quantity_source === "snapshot" ? "Snapshot quantity" : "Snapshot quantity (rolled forward)",
    );
  }
  for (const flag of h.quality) out.push(portfolioReason(flag));
  return [...new Set(out)];
}

/** Why a portfolio value is partial, or null. With a total every line has a value, but an old one. */
export function partialText(report: HoldingsReport): string | null {
  if (report.status !== "partial") return null;
  if (report.total === null) return "known values only; not a complete portfolio value";
  const flags = new Set(report.data_coverage.stale_inputs.map((s) => s.flag));
  const old = [
    ...(flags.has("price_stale") ? ["prices"] : []),
    ...(flags.has("fx_stale") ? ["exchange rates"] : []),
  ];
  return `uses old ${old.join(" and ") || "inputs"}`;
}

export interface CashRow {
  currency: string;
  accounts: string[];
  /** Exact sum of native balances; null when any native balance is unknown. */
  native: DecimalString | null;
  /** Exact sum in the report currency; null when any account lacks a value. */
  value: DecimalString | null;
  fxDates: string[];
  missing: number;
  stale: boolean;
}

/** Broker cash grouped by native currency (each cash account is valued once by the API). */
export function cashByCurrency(items: readonly Holding[]): CashRow[] {
  const groups = new Map<string, Holding[]>();
  for (const h of items) {
    if (h.kind !== "cash") continue;
    const list = groups.get(h.native_currency) ?? [];
    list.push(h);
    groups.set(h.native_currency, list);
  }
  return [...groups.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([currency, lines]) => {
      const natives = lines.map((l) => l.native_value);
      const values = lines.map((l) => l.market_value);
      const known = <T>(xs: (T | null)[]): xs is T[] => xs.every((x) => x !== null);
      return {
        currency,
        accounts: lines.map((l) => l.account_label ?? "Unnamed account"),
        native: known(natives) ? sumDecimals(natives) : null,
        value: known(values) ? sumDecimals(values) : null,
        fxDates: [
          ...new Set(lines.map((l) => l.fx_rate_date).filter((d): d is string => !!d)),
        ].sort(),
        missing: values.filter((v) => v === null).length,
        stale: lines.some((l) => l.status === "stale"),
      };
    });
}

export interface GrowthPoint {
  date: string;
  /** Cumulative return since the period start, from the API: the value to show. */
  cumulative: DecimalString;
  /** The same in percent, only to place the point. */
  plotted: number;
}

/**
 * The cumulative TWR path across the cash-flow-bounded sub-periods. Only an available (exact,
 * fully covered) TWR is charted; anything else returns null, so no chart is drawn.
 */
export function growthPoints(twr: TwrMetric): GrowthPoint[] | null {
  if (twr.status !== "available" || twr.subperiods.length === 0) return null;
  const first = twr.subperiods[0];
  if (!first) return null;
  const points: GrowthPoint[] = [{ date: first.start, cumulative: "0", plotted: 0 }];
  for (const { end, cumulative_return: cumulative } of twr.subperiods) {
    const ratio = toChartNumber(cumulative);
    if (cumulative === null || ratio === null) return null;
    points.push({ date: end, cumulative, plotted: ratio * 100 });
  }
  return points;
}

/** Performance periods are (start, end]: 3M/6M/12M back from today, YTD from the prior year-end. */
export function periodPresets(today: Date): RangePreset[] {
  const end = isoDate(today);
  const back = (months: number) => {
    const d = new Date(today.getFullYear(), today.getMonth() - months, 1);
    const lastDay = new Date(d.getFullYear(), d.getMonth() + 1, 0).getDate();
    d.setDate(Math.min(today.getDate(), lastDay));
    return { start: isoDate(d), end };
  };
  return [
    { label: "3M", range: back(3) },
    { label: "6M", range: back(6) },
    { label: "12M", range: back(12) },
    { label: "YTD", range: { start: isoDate(new Date(today.getFullYear() - 1, 11, 31)), end } },
  ];
}
