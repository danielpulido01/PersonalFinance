import { useQueries, useQuery } from "@tanstack/react-query";
import { accountsQuery, type Account } from "../../api/queries/accounts";
import { cashFlowQuery, netWorthQuery, reconciliationQuery } from "../../api/queries/finance";
import type { components } from "../../api/schema";

type S = components["schemas"];
export type CashFlowReport = S["CashFlowReport"];
export type NetWorthReport = S["NetWorthReport"];
export type NetWorthItem = S["NetWorthItem"];
export type MissingInput = NetWorthReport["missing_inputs"][number];
export type Total = S["Total"];
export type Quality = S["Quality"];
export type AccountReconciliation = S["AccountReconciliationRead"];

export function useCashFlow(start: string, end: string, currency: string | null, ready = true) {
  return useQuery({ ...cashFlowQuery(start, end, currency), enabled: ready && start <= end });
}

export function useNetWorth(currency: string | null, ready = true) {
  return useQuery({ ...netWorthQuery(currency), enabled: ready });
}

/** Single-currency cash and card accounts are the ones the reconciliation API can check. */
const RECONCILABLE_SUBTYPES: ReadonlySet<string> = new Set([
  "checking",
  "savings",
  "cash",
  "credit_card",
]);

export function isReconcilable(account: Account): boolean {
  return account.currency !== null && RECONCILABLE_SUBTYPES.has(account.subtype);
}

export interface ReconciliationResult {
  account: Account;
  data: AccountReconciliation | undefined;
  isError: boolean;
  isPending: boolean;
}

/** Statement reconciliation status of every active cash/card account. */
export function useReconciliations(): {
  pending: boolean;
  failed: boolean;
  results: ReconciliationResult[];
} {
  const accounts = useQuery(accountsQuery("active"));
  const reconcilable = (accounts.data ?? []).filter(isReconcilable);
  const queries = useQueries({
    queries: reconcilable.map((account) => reconciliationQuery(account.id)),
  });
  return {
    pending: accounts.isPending,
    failed: accounts.isError,
    results: reconcilable.map((account, i) => ({
      account,
      data: queries[i]?.data,
      isError: queries[i]?.isError ?? false,
      isPending: queries[i]?.isPending ?? true,
    })),
  };
}
