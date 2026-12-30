// SYNTHETIC test data only: fictional accounts, tickers and amounts, not anyone's finances.
import type { Holding, HoldingsReport, PerformanceReport } from "./api";

export const BROKER_ID = "00000000-0000-4000-8000-0000000000b1";
export const CASH_USD_ID = "00000000-0000-4000-8000-0000000000b2";
export const CASH_CRC_ID = "00000000-0000-4000-8000-0000000000b3";
export const INST_A = "00000000-0000-4000-8000-0000000000c1";
export const INST_B = "00000000-0000-4000-8000-0000000000c2";

export function holding(over: Partial<Holding>): Holding {
  return {
    kind: "security",
    account_id: BROKER_ID,
    account_label: "Synthetic broker",
    instrument_id: INST_A,
    symbol: "SYNA",
    quantity: "10.000000000000",
    quantity_source: "ledger",
    price: "50.000000000000",
    price_currency: "USD",
    price_date: "2026-03-31",
    price_source: "synthetic_csv",
    price_id: "00000000-0000-4000-8000-0000000000d1",
    price_age_days: 0,
    native_currency: "USD",
    native_value: "500.00000000",
    fx_rate: null,
    fx_rate_date: null,
    fx_derivation: null,
    fx_source: null,
    fx_observation_ids: [],
    market_value: "500.00000000",
    status: "valued",
    quality: [],
    quality_reason: null,
    quantity_check: null,
    value_check: null,
    ...over,
  };
}

export const SEC_B_EUR = holding({
  instrument_id: INST_B,
  symbol: "SYNB",
  quantity: "4.000000000000",
  price: "25.000000000000",
  price_currency: "EUR",
  price_date: "2026-03-30",
  price_source: "broker_snapshot",
  price_age_days: 1,
  quantity_source: "snapshot",
  native_currency: "EUR",
  native_value: "100.00000000",
  fx_rate: "1.100000000000",
  fx_rate_date: "2026-03-31",
  fx_source: "synthetic_ecb",
  market_value: "110.00000000",
});

export const CASH_USD = holding({
  kind: "cash",
  account_id: CASH_USD_ID,
  account_label: "Synthetic broker USD cash",
  instrument_id: null,
  symbol: null,
  quantity: null,
  quantity_source: null,
  price: null,
  price_currency: null,
  price_date: null,
  price_source: null,
  price_id: null,
  price_age_days: null,
  native_value: "390.00000000",
  market_value: "390.00000000",
});

export const CASH_CRC = holding({
  ...CASH_USD,
  account_id: CASH_CRC_ID,
  account_label: "Synthetic broker CRC cash",
  native_currency: "CRC",
  native_value: "50000.00000000",
  fx_rate: "0.002000000000",
  fx_rate_date: "2026-03-31",
  fx_source: "synthetic_bccr",
  market_value: "100.00000000",
});

const COVERAGE: HoldingsReport["data_coverage"] = {
  policy_version: "valuation-v2",
  status: "complete",
  lines_total: 4,
  lines_valued: 4,
  lines_missing: 0,
  lines_stale: 0,
  known_total: "1100.00000000",
  known_holdings: "610.00000000",
  known_cash: "490.00000000",
  total: "1100.00000000",
  missing_inputs: [],
  stale_inputs: [],
  discrepancies: [],
};

export function holdings(over: Partial<HoldingsReport> = {}): HoldingsReport {
  return {
    as_of: "2026-03-31",
    report_currency: "USD",
    calculation_version: "valuation-v2",
    status: "complete",
    input_manifest_hash: "synthetic-hash",
    known_total: "1100.00000000",
    known_holdings: "610.00000000",
    known_cash: "490.00000000",
    total: "1100.00000000",
    data_coverage: COVERAGE,
    missing_inputs: [],
    items: [holding({}), SEC_B_EUR, CASH_USD, CASH_CRC],
    run_id: null,
    ...over,
  };
}

/** Every line has a value, but one is old: partial valuation with a total. */
export function staleHoldings(flags: string[]): HoldingsReport {
  return holdings({
    status: "partial",
    data_coverage: {
      ...COVERAGE,
      status: "partial",
      lines_stale: 1,
      stale_inputs: flags.map((flag) => ({ account_id: BROKER_ID, instrument_id: INST_B, flag })),
    },
    items: [
      holding({}),
      { ...SEC_B_EUR, status: "stale", quality: flags, quality_reason: flags[0] ?? null },
      CASH_USD,
      CASH_CRC,
    ],
  });
}

/** One security has no price: partial valuation, no total. */
export function partialHoldings(): HoldingsReport {
  const missing_inputs: HoldingsReport["missing_inputs"] = [
    { kind: "price", instrument_id: INST_B, reason: "no_observation" },
  ];
  return holdings({
    status: "partial",
    total: null,
    known_total: "990.00000000",
    known_holdings: "500.00000000",
    data_coverage: {
      ...COVERAGE,
      status: "partial",
      lines_valued: 3,
      lines_missing: 1,
      known_total: "990.00000000",
      known_holdings: "500.00000000",
      total: null,
      missing_inputs,
    },
    missing_inputs,
    items: [
      holding({}),
      holding({
        ...SEC_B_EUR,
        price: null,
        price_currency: null,
        price_date: null,
        price_source: null,
        price_id: null,
        price_age_days: null,
        native_value: null,
        market_value: null,
        status: "missing",
        quality: ["price_missing"],
        quality_reason: "price_missing",
      }),
      CASH_USD,
      CASH_CRC,
    ],
  });
}

const FIFO_DISCLOSURE = "Synthetic FIFO disclosure: economic analysis only, not tax reporting.";
const DIETZ_DISCLOSURE = "Synthetic disclosure: Modified Dietz is an approximation.";

export function performance(over: Partial<PerformanceReport> = {}): PerformanceReport {
  return {
    start: "2025-12-31",
    end: "2026-03-31",
    as_of: "2026-03-31",
    report_currency: "USD",
    calculation_version: "portfolio-analytics-v1",
    status: "complete",
    input_manifest_hash: "synthetic-hash",
    data_coverage: {
      status: "complete",
      start_valuation: "complete",
      end_valuation: "complete",
      start_value_reason: null,
      end_value_reason: null,
      external_flows: 2,
      external_flows_unknown: 0,
      flow_dates: 1,
      twr: "available",
      twr_missing_dates: [],
      allocation_coverage: "complete",
      allocation_excluded_lines: 0,
      disposals: 1,
      disposals_known: 1,
      positions: 2,
      positions_with_known_unrealized: 2,
    },
    missing_inputs: [],
    start_value: {
      date: "2025-12-31",
      value: "800.00000000",
      status: "complete",
      known_value: "800.00000000",
      reason: null,
      input_manifest_hash: "h1",
    },
    end_value: {
      date: "2026-03-31",
      value: "1100.00000000",
      status: "complete",
      known_value: "1100.00000000",
      reason: null,
      input_manifest_hash: "h2",
    },
    flows: {
      net_external_flows: "200.00000000",
      contributions: "250.00000000",
      withdrawals: "-50.00000000",
      count: 2,
      unknown: 0,
      items: [],
    },
    absolute_gain: {
      status: "available",
      value: "100.00000000",
      method: "end_minus_start_minus_net_external_flows",
      reason: null,
    },
    twr: {
      status: "available",
      value: "0.1000000000",
      method: "twr_exact_end_of_day_flows",
      reason: null,
      missing_dates: [],
      subperiods: [
        {
          start: "2025-12-31",
          end: "2026-02-15",
          start_value: "800.00000000",
          end_value: "880.00000000",
          flow_at_end: "200.00000000",
          period_return: "0.1000000000",
          cumulative_return: "0.1000000000",
        },
        {
          start: "2026-02-15",
          end: "2026-03-31",
          start_value: "1080.00000000",
          end_value: "1100.00000000",
          flow_at_end: "0.00000000",
          period_return: "0.0000000000",
          cumulative_return: "0.1000000000",
        },
      ],
    },
    modified_dietz: {
      status: "available",
      value: "0.1070000000",
      method: "modified_dietz_end_of_day_flows",
      reason: null,
      is_approximation: true,
      disclosure: DIETZ_DISCLOSURE,
      numerator: "100.00000000",
      denominator: "934.00000000",
    },
    allocation: {
      status: "available",
      method: "market_value_over_total_positive_known_value",
      reason: null,
      coverage: "complete",
      as_of: "2026-03-31",
      denominator: "1100.00000000",
      securities_weight: "0.5545454545",
      cash_weight: "0.4454545455",
      items: [
        {
          kind: "security",
          account_id: BROKER_ID,
          instrument_id: INST_A,
          symbol: "SYNA",
          native_currency: "USD",
          market_value: "500.00000000",
          weight: "0.4545454545",
        },
        {
          kind: "security",
          account_id: BROKER_ID,
          instrument_id: INST_B,
          symbol: "SYNB",
          native_currency: "EUR",
          market_value: "110.00000000",
          weight: "0.1000000000",
        },
        {
          kind: "cash",
          account_id: CASH_USD_ID,
          instrument_id: null,
          symbol: null,
          native_currency: "USD",
          market_value: "390.00000000",
          weight: "0.3545454545",
        },
        {
          kind: "cash",
          account_id: CASH_CRC_ID,
          instrument_id: null,
          symbol: null,
          native_currency: "CRC",
          market_value: "100.00000000",
          weight: "0.0909090909",
        },
      ],
      excluded: [],
    },
    pnl: {
      disclosure: FIFO_DISCLOSURE,
      realized: {
        status: "available",
        value: "15.00000000",
        method: "fifo_economic_event_fx",
        reason: null,
        known_value: "15.00000000",
        disposals_total: 1,
        disposals_known: 1,
        items: [
          {
            trade_id: "00000000-0000-4000-8000-0000000000e1",
            account_id: BROKER_ID,
            instrument_id: INST_A,
            trade_date: "2026-02-01",
            quantity: "2.000000000000",
            net_proceeds: "95.00000000",
            allocated_cost: "80.00000000",
            realized: "15.00000000",
            reason: null,
          },
        ],
      },
      unrealized: {
        status: "available",
        value: "130.00000000",
        method: "fifo_economic_event_fx",
        reason: null,
        known_value: "130.00000000",
        items: [
          {
            account_id: BROKER_ID,
            instrument_id: INST_A,
            symbol: "SYNA",
            quantity: "10.000000000000",
            lot_quantity: "10.000000000000",
            market_value: "500.00000000",
            basis: "400.00000000",
            unrealized: "100.00000000",
            reason: null,
          },
          {
            account_id: BROKER_ID,
            instrument_id: INST_B,
            symbol: "SYNB",
            quantity: "4.000000000000",
            lot_quantity: "4.000000000000",
            market_value: "110.00000000",
            basis: "80.00000000",
            unrealized: "30.00000000",
            reason: null,
          },
        ],
      },
    },
    denominators: [],
    ...over,
  };
}

/** End valuation incomplete: no exact TWR or gain; allocation partial; one lot basis unknown. */
export function partialPerformance(): PerformanceReport {
  const base = performance();
  return {
    ...base,
    status: "partial",
    data_coverage: {
      ...base.data_coverage,
      status: "partial",
      end_valuation: "partial",
      end_value_reason: "valuation_partial",
      twr: "unavailable",
      twr_missing_dates: ["2026-02-15"],
      allocation_coverage: "partial",
      allocation_excluded_lines: 1,
      positions_with_known_unrealized: 1,
    },
    end_value: {
      ...base.end_value,
      value: null,
      status: "partial",
      known_value: "990.00000000",
      reason: "valuation_partial",
    },
    absolute_gain: {
      ...base.absolute_gain,
      status: "unavailable",
      value: null,
      reason: "end_valuation_incomplete",
    },
    twr: {
      ...base.twr,
      status: "unavailable",
      value: null,
      reason: "valuation_missing_at_flow",
      missing_dates: ["2026-02-15"],
      subperiods: [],
    },
    modified_dietz: {
      ...base.modified_dietz,
      status: "unavailable",
      value: null,
      reason: "end_valuation_incomplete",
      numerator: null,
      denominator: null,
    },
    allocation: {
      ...base.allocation,
      coverage: "partial",
      denominator: "990.00000000",
      items: base.allocation.items.filter((i) => i.instrument_id !== INST_B),
      excluded: [
        {
          kind: "security",
          account_id: BROKER_ID,
          instrument_id: INST_B,
          reason: "market_value_missing",
        },
      ],
    },
    pnl: {
      ...base.pnl,
      unrealized: {
        ...base.pnl.unrealized,
        status: "unavailable",
        value: null,
        reason: "unknown_lot_basis",
        known_value: "100.00000000",
        items: base.pnl.unrealized.items.map((i) =>
          i.instrument_id === INST_B
            ? {
                ...i,
                market_value: null,
                basis: null,
                unrealized: null,
                reason: "opening_lot_not_in_history",
              }
            : i,
        ),
      },
    },
  };
}
