import { sumDecimals } from "../../shared/format/money";
import type { DecimalString } from "../../shared/format/money";
import { isoDate } from "../../shared/format/dates";
import { reasonLabel } from "../../shared/format/reasons";
import type { Holding, TwrMetric } from "./api";

/** Human labels for portfolio quality flags and N/A reasons; other codes fall back to Overview's. */
const PORTFOLIO_REASONS: Record<string, string> = {
  price_missing: "Missing price",
  price_only_future: "Only later prices",
  price_stale: "Stale price",
  fx_missing: "Missing FX rate",
  fx_stale: "Stale FX rate",
  quantity_discrepancy: "Quantity differs from broker",
  quantity_unverified: "Quantity not verified",
  snapshot_value_discrepancy: "Value differs from broker",
  cash_discrepancy: "Cash differs from broker",
  valuation_partial: "Valuation incomplete",
  valuation_stale: "Valuation uses stale inputs",
  start_valuation_incomplete: "Start value incomplete",
  end_valuation_incomplete: "End value incomplete",
  external_flow_unknown: "An external flow has no known amount",
  valuation_missing_at_flow: "No complete valuation on a flow date",
  too_many_flow_dates: "Too many flow dates",
  non_positive_subperiod_start_value: "A sub-period starts at zero or below",
  non_positive_denominator: "Denominator zero or negative",
  empty_period: "Empty period",
  short_position_unsupported: "Short position (unsupported)",
  leverage_unsupported: "Leverage (unsupported)",
  no_positive_known_value: "No known positive value",
  unknown_lot_basis: "Unknown lot basis",
  opening_lot_not_in_history: "Opening lot not in imported history",
  trade_fx_missing: "Missing trade-date FX rate",
  unsupported_corporate_action: "Unsupported corporate action",
  lot_quantity_mismatch: "Lots do not match the position",
  market_value_missing: "No market value",
  in_kind_transfer_unsupported: "In-kind transfer (no cash amount)",
  no_observation: "No observation",
  only_future_observations: "Only later observations",
};

export function portfolioReason(code: string | null | undefined): string {
  if (!code) return "Input unknown";
  return code
    .split(",")
    .map((c) => PORTFOLIO_REASONS[c.trim()] ?? reasonLabel(c.trim()))
    .join(", ");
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
  /** Cumulative return since the period start, in percent (plot only; exact values are text). */
  cumulative: number;
}

/**
 * The cumulative TWR path across the cash-flow-bounded sub-periods. Only an available (exact,
 * fully covered) TWR is charted; anything else returns null, so no chart is drawn.
 */
export function growthPoints(twr: TwrMetric): GrowthPoint[] | null {
  if (twr.status !== "available" || twr.subperiods.length === 0) return null;
  const first = twr.subperiods[0];
  if (!first) return null;
  const points: GrowthPoint[] = [{ date: first.start, cumulative: 0 }];
  let index = 1;
  for (const s of twr.subperiods) {
    if (s.period_return === null) return null;
    const r = Number(s.period_return);
    if (!Number.isFinite(r)) return null;
    index *= 1 + r;
    points.push({ date: s.end, cumulative: Number(((index - 1) * 100).toFixed(6)) });
  }
  return points;
}

export interface Period {
  start: string;
  end: string;
}

/** Performance periods are (start, end]: 3M/6M/12M back from today, YTD from the prior year-end. */
export function periodPresets(today: Date): { label: string; period: Period }[] {
  const end = isoDate(today);
  const back = (months: number) => {
    const d = new Date(today.getFullYear(), today.getMonth() - months, 1);
    const lastDay = new Date(d.getFullYear(), d.getMonth() + 1, 0).getDate();
    d.setDate(Math.min(today.getDate(), lastDay));
    return { start: isoDate(d), end };
  };
  return [
    { label: "3M", period: back(3) },
    { label: "6M", period: back(6) },
    { label: "12M", period: back(12) },
    { label: "YTD", period: { start: isoDate(new Date(today.getFullYear() - 1, 11, 31)), end } },
  ];
}

/** A string field of a loosely typed API record (missing or non-string -> fallback). */
export function str(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}
