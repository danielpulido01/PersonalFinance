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
