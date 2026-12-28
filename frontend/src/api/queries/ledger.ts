import type { QueryClient } from "@tanstack/react-query";
import { IMPORTS_KEY } from "./imports";
import { PORTFOLIO_KEY } from "./portfolio";
import { SETTINGS_KEY } from "./settings";
import { TRANSACTIONS_KEY } from "./transactions";

// A key matches every query under it: ["accounts"] is also the reconciliation of each account.
const ACCOUNTS_KEY = ["accounts"];
export const FINANCE_KEY = ["finance"];

/** Every query whose answer depends on what is posted to the ledger. */
const LEDGER_KEYS = [
  ACCOUNTS_KEY,
  FINANCE_KEY,
  PORTFOLIO_KEY,
  TRANSACTIONS_KEY,
  // Posting one import can change the duplicates and the revision of the others.
  IMPORTS_KEY,
  // The data freshness table shows the latest posted date.
  SETTINGS_KEY,
];

/**
 * Call after every action that posts to the ledger. Queries on screen are fetched again at once,
 * the others when their page opens. Resolves when the ones on screen are up to date.
 */
export async function invalidateLedger(queryClient: QueryClient): Promise<void> {
  await Promise.all(LEDGER_KEYS.map((queryKey) => queryClient.invalidateQueries({ queryKey })));
}
