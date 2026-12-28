/** Texts for the reason and quality codes of the finance reports. */
const FINANCE_REASONS: Record<string, string> = {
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

/** Texts that the portfolio reports add or word differently; for other codes the ones above apply. */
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

const REASONS = {
  finance: FINANCE_REASONS,
  portfolio: { ...FINANCE_REASONS, ...PORTFOLIO_REASONS },
};

/** Which API a code comes from: the same code can mean something else in the other one. */
export type ReasonDomain = keyof typeof REASONS;

/** The text for one code, or several separated by commas. Unknown codes are shown as they are. */
export function reasonLabel(code: string, domain: ReasonDomain = "finance"): string {
  return code
    .split(",")
    .map((c) => REASONS[domain][c.trim()] ?? c.trim())
    .join(", ");
}
