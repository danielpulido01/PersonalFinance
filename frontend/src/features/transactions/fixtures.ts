// SYNTHETIC test data only: fictional merchants, accounts and amounts.
import type { ReviewItem } from "./api";

export const ACCOUNT_ID = "33333333-3333-4333-8333-333333333333";
export const GROCERIES = "11111111-1111-4111-8111-111111111111";

/** A transaction that waits for its suggestion to be accepted. */
export function reviewItem(overrides: Partial<ReviewItem> = {}): ReviewItem {
  return {
    event_id: "ev-1",
    booked_date: "2026-04-02",
    account_id: ACCOUNT_ID,
    account_label: "Synthetic card",
    account_subtype: "credit_card",
    description: "SYNTHETIC GROCERY #12",
    amount: "-84.17000000",
    currency: "USD",
    entry_id: "entry-1",
    category_id: null,
    category_path: null,
    flow_group: null,
    review_status: "suggested",
    can_categorize: true,
    cannot_categorize_reason: null,
    feedback_method: null,
    suggestion: {
      category_id: GROCERIES,
      category_path: "Living / Groceries",
      method: "rule",
      reason: 'Rule "Synthetic grocer" (v2, priority 10) matched "GROCERY"',
      rule_id: "rule-1",
      rule_version: 2,
    },
    transfer_status: null,
    lineage: {
      import_batch_id: "batch-1",
      staged_row_id: "row-1",
      row_number: 2,
      source_namespace: "statement",
    },
    ...overrides,
  };
}
