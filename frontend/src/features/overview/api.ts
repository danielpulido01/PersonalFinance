import { useQueries, useQuery } from "@tanstack/react-query";
import { api } from "../../api/client";
import type { components } from "../../api/schema";
import { useAccounts, type Account } from "../imports/api";

type S = components["schemas"];
export type CashFlowReport = S["CashFlowReport"];
export type NetWorthReport = S["NetWorthReport"];
export type NetWorthItem = S["NetWorthItem"];
export type MissingInput = S["MissingInput"];
export type Total = S["Total"];
export type Quality = S["Quality"];
export type AccountReconciliation = S["AccountReconciliationRead"];

const KEY = "finance";

export function useCashFlow(start: string, end: string, currency: string | null, ready = true) {
  return useQuery({
    queryKey: [KEY, "cash-flow", start, end, currency],
    queryFn: () =>
      api.get<CashFlowReport>("/finance/cash-flow", { query: { start, end, currency } }),
    enabled: ready && start <= end,
    retry: false,
  });
}

export function useNetWorth(currency: string | null, ready = true, asOf?: string) {
  return useQuery({
    queryKey: [KEY, "net-worth", asOf ?? null, currency],
    queryFn: () =>
      api.get<NetWorthReport>("/finance/net-worth", { query: { as_of: asOf, currency } }),
    enabled: ready,
    retry: false,
  });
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
export function useReconciliations(): { pending: boolean; failed: boolean; results: ReconciliationResult[] } {
  const accounts = useAccounts();
  const reconcilable = (accounts.data ?? []).filter(isReconcilable);
  const queries = useQueries({
    queries: reconcilable.map((account) => ({
      queryKey: ["reconciliation", account.id],
      queryFn: () =>
        api.get<AccountReconciliation>(`/accounts/${account.id}/reconciliation`),
      retry: false,
    })),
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
