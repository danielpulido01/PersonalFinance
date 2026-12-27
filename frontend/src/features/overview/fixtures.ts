// SYNTHETIC test data only: fictional accounts and amounts, not anyone's finances.
import type { Account } from "../../api/queries/accounts";
import type {
  AccountReconciliation,
  CashFlowReport,
  NetWorthItem,
  NetWorthReport,
  Total,
} from "./api";

export const WS_ID = "00000000-0000-4000-8000-000000000001";
export const CHECKING_ID = "00000000-0000-4000-8000-0000000000a1";
export const CARD_ID = "00000000-0000-4000-8000-0000000000a2";
export const SAVINGS_ID = "00000000-0000-4000-8000-0000000000a3";
export const SUSPENSE_ID = "00000000-0000-4000-8000-0000000000a4";

export const WORKSPACE = {
  id: WS_ID,
  name: "Synthetic workspace",
  home_currency: "USD",
  book_currency: "USD",
  timezone: "America/Costa_Rica",
};

export function total(
  value: string | null,
  status: Total["status"] = "complete",
  reason?: string,
): Total {
  return reason ? { value, status, reason } : { value, status };
}

function account(
  id: string,
  label: string,
  type: Account["type"],
  subtype: string,
  currency: string,
): Account {
  return {
    id,
    label,
    institution_alias: null,
    type,
    subtype,
    currency,
    status: "active",
    created_at: "2026-01-01T00:00:00Z",
  };
}

export const ACCOUNTS: Account[] = [
  account(CHECKING_ID, "Synthetic checking", "asset", "checking", "USD"),
  account(SAVINGS_ID, "Synthetic CRC savings", "asset", "savings", "CRC"),
  account(CARD_ID, "Synthetic card", "liability", "credit_card", "USD"),
];

export function nwItem(over: Partial<NetWorthItem>): NetWorthItem {
  return {
    account_id: CHECKING_ID,
    account_label: "Synthetic checking",
    account_type: "asset",
    account_subtype: "checking",
    section: "cash",
    currency: "USD",
    native_balance: "1500.00000000",
    reporting_value: "1500.00000000",
    included_in_total: true,
    movement_sum: "1500.00000000",
    posting_count: 4,
    last_posting_date: "2026-03-28",
    opening_anchor_date: "2026-01-01",
    opening_anchor_entry_id: null,
    quality: "ok",
    reason: null,
    rate_ids: [],
    rate_date: null,
    ...over,
  };
}

export function netWorth(over: Partial<NetWorthReport> = {}): NetWorthReport {
  return {
    report: "net_worth",
    as_of: "2026-03-31",
    report_currency: "USD",
    calculation_version: "finance-v1",
    status: "complete",
    data_coverage: { status: "complete", accounts: 2, items: 2, items_in_total: 2 },
    missing_inputs: [],
    input_manifest_hash: "synthetic",
    totals: {
      assets: total("1500.00000000"),
      liabilities: total("-250.00000000"),
      debts: total("-250.00000000"),
      cash: total("1500.00000000"),
      investments: total("0"),
      net_worth: total("1250.00000000"),
    },
    items: [
      nwItem({}),
      nwItem({
        account_id: CARD_ID,
        account_label: "Synthetic card",
        account_type: "liability",
        account_subtype: "credit_card",
        section: "liabilities",
        native_balance: "-250.00000000",
        reporting_value: "-250.00000000",
        movement_sum: "-250.00000000",
        last_posting_date: "2026-03-20",
        opening_anchor_date: "2026-01-05",
      }),
    ],
    ...over,
  };
}

/** Net worth where the CRC savings account has no USD/CRC rate: partial, value unknown. */
export function partialNetWorth(): NetWorthReport {
  const base = netWorth();
  return {
    ...base,
    status: "partial",
    data_coverage: { status: "partial", accounts: 3, items: 3, items_in_total: 2 },
    missing_inputs: [
      {
        kind: "fx_rate",
        reason: "no_observation",
        account_id: SAVINGS_ID,
        currency_pair: "CRC/USD",
        date: "2026-03-31",
        rate_date: null,
        count: 1,
      },
    ],
    totals: {
      ...base.totals,
      assets: total("1500.00000000", "partial"),
      cash: total("1500.00000000", "partial"),
      net_worth: total("1250.00000000", "partial"),
    },
    items: [
      ...base.items,
      nwItem({
        account_id: SAVINGS_ID,
        account_label: "Synthetic CRC savings",
        account_subtype: "savings",
        currency: "CRC",
        native_balance: "250000.00000000",
        reporting_value: null,
        included_in_total: false,
        quality: "missing_fx",
        reason: "no_observation",
        last_posting_date: "2026-02-14",
        opening_anchor_date: "2026-02-01",
      }),
    ],
  };
}

function monthTotals(
  income: string,
  consumption: string,
  fees: string,
  savings: string,
  rate: string,
) {
  return {
    eligible_income: total(income),
    consumption: total(consumption),
    fees: total(fees),
    taxes: total("0"),
    household_savings: total(savings),
    savings_rate: total(rate),
  };
}

export function cashFlow(over: Partial<CashFlowReport> = {}): CashFlowReport {
  return {
    report: "cash_flow",
    as_of: "2026-03-31",
    start: "2026-01-01",
    end: "2026-03-31",
    account_id: null,
    report_currency: "USD",
    calculation_version: "finance-v1",
    status: "complete",
    data_coverage: { status: "complete", postings_in_scope: 10 },
    missing_inputs: [],
    input_manifest_hash: "synthetic",
    totals: monthTotals("6000.00", "3600.00", "30.00", "2370.00", "0.3950"),
    monthly: [
      { month: "2026-01", totals: monthTotals("3000.00", "1800.00", "15.00", "1185.00", "0.3950") },
      // 2026-02 has no postings at all: it must render as a gap, never as zero.
      { month: "2026-03", totals: monthTotals("3000.00", "1800.00", "15.00", "1185.00", "0.3950") },
    ],
    items: [
      {
        metric: "operating_income",
        month: "2026-01",
        account_id: CHECKING_ID,
        account_label: "Synthetic checking",
        category_id: null,
        currency: "USD",
        native_amount: "3000.00",
        reporting_amount: "3000.00",
        quality: "ok",
        reason: null,
        first_date: "2026-01-15",
        last_date: "2026-01-15",
        entry_ids: [],
        posting_ids: [],
        source_event_ids: [],
        rate_ids: [],
        rate_dates: [],
      },
    ],
    ...over,
  };
}

export function reconciliation(
  id: string,
  status: AccountReconciliation["status"],
  last: string | null,
): AccountReconciliation {
  return {
    account_id: id,
    currency: "USD",
    status,
    ledger_balance: "0",
    last_reconciled_date: last,
    checkpoints: [],
    statements: [],
    missing_inputs: [],
  };
}
