import { sumDecimals } from "../../shared/format/money";
import type { Decision, DecisionAction, StagedRow, StagedRowStatus } from "./api";

/**
 * Per-row review decisions, mirroring the backend approval rules (app/ingestion/approval.py):
 * valid rows default to accept, exact stable-ID duplicates to skip, invalid rows to reject;
 * duplicate candidates have no default and need an explicit decision. "Quarantine" is the UI
 * name of `reject`: the row is not posted and stays visible with its status.
 */
export const ALLOWED_ACTIONS: Partial<Record<StagedRowStatus, readonly DecisionAction[]>> = {
  valid: ["accept", "reject"],
  duplicate_candidate: ["accept", "skip", "reject"],
  duplicate: ["skip", "reject"],
  invalid: ["reject"],
};

export const DEFAULT_ACTION: Partial<Record<StagedRowStatus, DecisionAction | null>> = {
  valid: "accept",
  duplicate_candidate: null,
  duplicate: "skip",
  invalid: "reject",
};

export const ACTION_LABEL: Record<DecisionAction, string> = {
  accept: "Accept",
  skip: "Skip",
  reject: "Quarantine",
};

export const STATUS_LABEL: Record<StagedRowStatus, string> = {
  pending: "Pending",
  valid: "Valid",
  invalid: "Invalid",
  duplicate: "Duplicate",
  duplicate_candidate: "Possible duplicate",
  needs_review: "Needs review",
  approved: "Approved",
  rejected: "Quarantined",
  posted: "Posted",
  skipped: "Skipped",
};

/** Explicit choices made by the owner, keyed by row number. */
export type Choices = Readonly<Record<number, DecisionAction>>;

export function effectiveAction(row: StagedRow, choices: Choices): DecisionAction | null {
  const chosen = choices[row.row_number];
  const allowed = ALLOWED_ACTIONS[row.status];
  if (chosen && allowed?.includes(chosen)) return chosen;
  return DEFAULT_ACTION[row.status] ?? null;
}

export interface CurrencyTotal {
  currency: string;
  /** Exact decimal string, or null when an amount could not be summed. */
  total: string | null;
  rows: number;
}

export interface ReviewTotals {
  accept: number;
  skip: number;
  reject: number;
  undecided: number;
  /** Net amount of the rows that will be posted, per currency (never mixed across currencies). */
  acceptedByCurrency: CurrencyTotal[];
}

export function reviewTotals(rows: readonly StagedRow[], choices: Choices): ReviewTotals {
  const totals: ReviewTotals = {
    accept: 0,
    skip: 0,
    reject: 0,
    undecided: 0,
    acceptedByCurrency: [],
  };
  const amounts = new Map<string, string[]>();
  for (const row of rows) {
    if (!(row.status in ALLOWED_ACTIONS)) continue;
    const action = effectiveAction(row, choices);
    if (action === null) {
      totals.undecided += 1;
      continue;
    }
    totals[action] += 1;
    if (action === "accept" && row.amount !== null) {
      const currency = row.currency ?? "?";
      const list = amounts.get(currency) ?? [];
      list.push(row.amount);
      amounts.set(currency, list);
    }
  }
  totals.acceptedByCurrency = [...amounts.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([currency, values]) => ({ currency, total: sumDecimals(values), rows: values.length }));
  return totals;
}

/** Only explicit choices that differ from the server default are sent (plus every candidate). */
export function buildDecisions(rows: readonly StagedRow[], choices: Choices): Decision[] {
  const out: Decision[] = [];
  for (const row of rows) {
    const action = effectiveAction(row, choices);
    if (action === null) continue;
    if (action !== DEFAULT_ACTION[row.status]) out.push({ row_number: row.row_number, action });
  }
  return out;
}
