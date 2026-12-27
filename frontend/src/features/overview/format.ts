import type { DecimalString } from "../../types/money";
import { formatDecimal } from "../../lib/money";

/** Local calendar date as ISO `YYYY-MM-DD` (no UTC shift). */
export function isoDate(d: Date): string {
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${d.getFullYear()}-${m}-${day}`;
}

/** Default trend range: the first day of the month 11 months back through today (12 months). */
export function defaultRange(today: Date): { start: string; end: string } {
  const start = new Date(today.getFullYear(), today.getMonth() - 11, 1);
  return { start: isoDate(start), end: isoDate(today) };
}

const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

export function isIsoDate(value: string | null | undefined): value is string {
  if (!value || !ISO_DATE_RE.test(value)) return false;
  const [y, m, d] = value.split("-").map(Number) as [number, number, number];
  const dt = new Date(y, m - 1, d);
  return dt.getFullYear() === y && dt.getMonth() === m - 1 && dt.getDate() === d;
}

/** Every `YYYY-MM` from the month of `start` through the month of `end` (inclusive). */
export function monthsBetween(start: string, end: string): string[] {
  const out: string[] = [];
  let y = Number(start.slice(0, 4));
  let m = Number(start.slice(5, 7));
  const endY = Number(end.slice(0, 4));
  const endM = Number(end.slice(5, 7));
  while (y < endY || (y === endY && m <= endM)) {
    out.push(`${y}-${String(m).padStart(2, "0")}`);
    m += 1;
    if (m > 12) {
      m = 1;
      y += 1;
    }
    if (out.length > 240) break;
  }
  return out;
}

const DECIMAL_RE = /^([+-]?)(\d+)(?:\.(\d+))?$/;

/**
 * A ratio decimal string as a percentage, by moving the decimal point (no float):
 * "0.2534" -> "25.34%", "-0.5" -> "-50%".
 */
export function formatPercent(ratio: DecimalString): string {
  const match = DECIMAL_RE.exec(ratio.trim());
  if (!match) return ratio;
  const [, sign = "", int = "0", frac = ""] = match;
  const padded = frac.padEnd(2, "0");
  const shifted = `${sign}${int}${padded.slice(0, 2)}.${padded.slice(2) || "0"}`;
  return `${formatDecimal(shifted)}%`;
}

/** Human labels for API reason / quality codes. Unknown codes are shown verbatim. */
const REASONS: Record<string, string> = {
  stale: "Stale FX rate",
  stale_fx: "Stale FX rate",
  missing_fx: "Missing FX rate",
  no_observation: "No FX rate",
  only_future_observations: "Only later FX rates",
  no_usable_observation: "No usable FX rate",
  missing_opening_balance: "Missing opening balance",
  market_value_unavailable: "No market value",
  some_holdings_unpriced: "Some holdings have no price",
  price_missing: "No price",
  price_only_future: "Only later prices",
  stale_price: "Stale price",
  unreconciled: "Unreconciled",
  suspense_unreconciled: "Suspense items",
  unreconciled_suspense: "Suspense items",
  in_transit: "In transit",
  transfer_in_transit: "Transfer in transit",
  input_unknown: "Input unknown",
  no_known_values: "No known values",
  eligible_income_not_positive: "Income zero or negative",
  no_postings: "No postings",
};

export function reasonLabel(code: string): string {
  return code
    .split(",")
    .map((c) => REASONS[c.trim()] ?? c.trim())
    .join(", ");
}

/** For plotting only (the chart scale needs numbers); exact strings are shown in text. */
export function toChartNumber(value: DecimalString | null | undefined): number | null {
  if (value === null || value === undefined) return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}
