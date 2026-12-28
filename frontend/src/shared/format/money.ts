/**
 * Decimal values travel as JSON strings (e.g. "1234.50000000") and stay strings in the client.
 * Never convert them with Number()/parseFloat for arithmetic: money math happens server-side.
 */
export type DecimalString = string;

/**
 * Shared decimal/money helpers. Values arrive from the API as decimal strings and are formatted
 * and summed with string/BigInt arithmetic only: a value is never converted to a binary float.
 */

const DECIMAL_RE = /^([+-]?)(\d+)(?:\.(\d+))?$/;

/**
 * Group the integer digits of a decimal string ("-1234567.50000000" -> "-1,234,567.5").
 * `minFractionDigits` pads the fraction (e.g. 2 for money); trailing zeros beyond it are dropped.
 * Input that is not a plain decimal string is returned unchanged.
 */
export function formatDecimal(value: DecimalString, minFractionDigits = 0): string {
  const match = DECIMAL_RE.exec(value.trim());
  if (!match) return value;
  const [, rawSign = "", int = "0", frac = ""] = match;
  const grouped = int.replace(/^0+(?=\d)/, "").replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  let trimmed = frac.replace(/0+$/, "");
  if (trimmed.length < minFractionDigits) trimmed = trimmed.padEnd(minFractionDigits, "0");
  const isZero = /^0*$/.test(int) && /^0*$/.test(frac);
  const sign = rawSign === "-" && !isZero ? "-" : "";
  return `${sign}${grouped}${trimmed ? `.${trimmed}` : ""}`;
}

/**
 * Money for display: "1,234.5" + currency -> "1,234.50 USD". Missing values render as an em dash
 * (unknown is never shown as zero).
 */
export function formatMoney(
  value: DecimalString | null | undefined,
  currency?: string | null,
): string {
  if (value === null || value === undefined || value === "") return "—";
  const text = formatDecimal(value, 2);
  return currency ? `${text} ${currency}` : text;
}

/**
 * Round a decimal string half away from zero for display (BigInt only). A nonzero value that would
 * round to zero is returned unchanged, so it is never shown as 0. Other input is returned as is.
 */
export function roundForDisplay(value: DecimalString, digits = 2): DecimalString {
  const scaled = toScaled(value);
  if (scaled === null || scaled.scale <= digits) return value;
  const factor = 10n ** BigInt(scaled.scale - digits);
  const magnitude = scaled.units < 0n ? -scaled.units : scaled.units;
  const rounded = (magnitude + factor / 2n) / factor;
  if (rounded === 0n) return value;
  return fromScaled({ units: scaled.units < 0n ? -rounded : rounded, scale: digits });
}

/** True when the decimal string is negative (and not zero). */
export function isNegative(value: DecimalString): boolean {
  const match = DECIMAL_RE.exec(value.trim());
  if (!match) return false;
  return match[1] === "-" && /[1-9]/.test(`${match[2] ?? ""}${match[3] ?? ""}`);
}

interface Scaled {
  units: bigint;
  scale: number;
}

function toScaled(value: DecimalString): Scaled | null {
  const match = DECIMAL_RE.exec(value.trim());
  if (!match) return null;
  const [, sign = "", int = "0", frac = ""] = match;
  const units = BigInt(`${int}${frac}` || "0");
  return { units: sign === "-" ? -units : units, scale: frac.length };
}

function fromScaled({ units, scale }: Scaled): DecimalString {
  const negative = units < 0n;
  const digits = (negative ? -units : units).toString().padStart(scale + 1, "0");
  const int = digits.slice(0, digits.length - scale);
  const frac = scale > 0 ? digits.slice(digits.length - scale) : "";
  return `${negative ? "-" : ""}${int}${frac ? `.${frac}` : ""}`;
}

/**
 * Exact sum of decimal strings (BigInt on the shared scale). Returns null when any input is not a
 * decimal string, so a bad value never silently becomes zero.
 */
export function sumDecimals(values: readonly DecimalString[]): DecimalString | null {
  const parsed: Scaled[] = [];
  for (const v of values) {
    const s = toScaled(v);
    if (s === null) return null;
    parsed.push(s);
  }
  const scale = parsed.reduce((max, s) => Math.max(max, s.scale), 0);
  let total = 0n;
  for (const s of parsed) total += s.units * 10n ** BigInt(scale - s.scale);
  return fromScaled({ units: total, scale });
}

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

/** For plotting only (the chart scale needs numbers); exact strings are shown in text. */
export function toChartNumber(value: DecimalString | null | undefined): number | null {
  if (value === null || value === undefined) return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}
