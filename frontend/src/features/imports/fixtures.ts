// SYNTHETIC test data only: fictional accounts, merchants and amounts.
import type {
  Account,
  ImportDetail,
  ImportProfile,
  ImportSummary,
  Job,
  StagedRow,
} from "./api";

export const WS_ID = "00000000-0000-4000-8000-000000000001";
export const ACCOUNT_ID = "00000000-0000-4000-8000-0000000000a1";
export const PROFILE_ID = "00000000-0000-4000-8000-0000000000b1";
export const IMPORT_ID = "00000000-0000-4000-8000-0000000000c1";
export const EVENT_ID = "00000000-0000-4000-8000-0000000000e1";
export const PRIOR_IMPORT_ID = "00000000-0000-4000-8000-0000000000c0";

export const WORKSPACE = {
  id: WS_ID,
  name: "Synthetic workspace",
  home_currency: "USD",
  book_currency: "USD",
};

export const ACCOUNT: Account = {
  id: ACCOUNT_ID,
  label: "Synthetic card",
  institution_alias: null,
  type: "liability",
  subtype: "credit_card",
  currency: "USD",
  status: "active",
  created_at: "2026-01-01T00:00:00Z",
};

export const PROFILE = {
  id: PROFILE_ID,
  name: "Synthetic USD credit card (CSV)",
  version: 1,
  format: "csv",
  configuration: {},
  created_at: "2026-01-01T00:00:00Z",
} as unknown as ImportProfile;

export function job(overrides: Partial<Job> = {}): Job {
  return {
    id: "00000000-0000-4000-8000-0000000000d1",
    job_type: "import.parse",
    state: "succeeded",
    attempts: 1,
    max_attempts: 5,
    next_run_at: "2026-02-01T10:00:00Z",
    error_code: null,
    created_at: "2026-02-01T09:59:00Z",
    finished_at: "2026-02-01T10:00:01Z",
    ...overrides,
  };
}

export function detail(overrides: Partial<ImportDetail> = {}): ImportDetail {
  return {
    id: IMPORT_ID,
    status: "review_required",
    revision: 2,
    account_id: ACCOUNT_ID,
    profile_id: PROFILE_ID,
    parser_version: "tabular-v1",
    created_at: "2026-02-01T09:59:00Z",
    file_error: null,
    period_start: null,
    period_end: null,
    counters: {
      rows: 4,
      valid: 2,
      invalid: 1,
      duplicates: 0,
      duplicate_candidates: 1,
      balances_reported: 0,
      accepted: null,
      skipped: null,
      rejected: null,
    },
    reconciliation: {
      status: "unverified",
      basis: "statement_preview",
      period_start: null,
      period_end: null,
      opening_balance: null,
      closing_balance: null,
      statement_movement: null,
      booked_movement: "0",
      expected_closing: null,
      difference: null,
      ledger_closing: null,
      ledger_difference: null,
      unmatched_rows: [],
      missing_inputs: ["opening_balance", "closing_balance"],
    },
    job: job(),
    duplicate_candidates: [],
    ...overrides,
  };
}

function row(n: number, overrides: Partial<StagedRow>): StagedRow {
  return {
    id: `00000000-0000-4000-8000-00000000f00${n}`,
    row_number: n,
    status: "valid",
    error_code: null,
    errors: [],
    booked_date: "2026-01-15",
    value_date: null,
    amount: "-10.10",
    currency: "USD",
    description: "SYNTHETIC MERCHANT",
    original_description: "SYNTHETIC MERCHANT",
    reference: null,
    external_id: null,
    occurrence_in_file: 1,
    duplicate: null,
    source_event_id: null,
    entry_id: null,
    ...overrides,
  };
}

export const ROWS: StagedRow[] = [
  row(1, { amount: "-1234.10", description: "SYNTHETIC GROCERY" }),
  row(2, { amount: "-0.20", description: "SYNTHETIC COFFEE" }),
  row(3, {
    status: "invalid",
    error_code: "invalid_date",
    errors: [{ code: "invalid_date", column: "Posted Date" }],
    booked_date: null,
    amount: null,
    description: "SYNTHETIC BAD ROW",
  }),
  row(4, {
    status: "duplicate_candidate",
    amount: "-45.00",
    description: "SYNTHETIC STREAMING",
    duplicate: {
      reason: "fingerprint_match",
      matched_source_event_id: EVENT_ID,
      matched_event: {
        id: EVENT_ID,
        import_batch_id: PRIOR_IMPORT_ID,
        booked_date: "2026-01-15",
        value_date: null,
        amount: "-45.00",
        currency: "USD",
        description: "SYNTHETIC STREAMING (PRIOR FILE)",
        reference: null,
        external_id: null,
        occurrence: 1,
      },
    },
  }),
];

export function summary(overrides: Partial<ImportSummary> = {}): ImportSummary {
  const d = detail();
  return {
    id: d.id,
    status: d.status,
    account_id: d.account_id,
    profile_id: d.profile_id,
    created_at: d.created_at,
    file_error: null,
    period_start: null,
    period_end: null,
    counters: d.counters,
    reconciliation_status: "unverified",
    job: d.job,
    ...overrides,
  };
}
