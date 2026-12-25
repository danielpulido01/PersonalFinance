/**
 * Decimal values travel as JSON strings (e.g. "1234.50000000") and stay strings in the client.
 * Never convert them with Number()/parseFloat for arithmetic: money math happens server-side.
 */
export type DecimalString = string;

/** ISO-8601 date ("2026-01-31") or date-time string, as sent by the API. */
export type IsoDate = string;
