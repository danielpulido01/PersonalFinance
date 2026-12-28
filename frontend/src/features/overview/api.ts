import { useQueries, useQuery } from "@tanstack/react-query";
import { getListAccountsQueryOptions } from "../../api/generated/accounts";
import type {
  AccountRead,
  AccountReconciliationRead,
  NetWorthReport,
} from "../../api/generated/api.schemas";
import {
  getGetCashFlowReportQueryOptions,
  getGetNetWorthReportQueryOptions,
} from "../../api/generated/finance";
import { getGetAccountReconciliationQueryOptions } from "../../api/generated/reconciliation";

export type {
  AccountRead as Account,
  AccountReconciliationRead as AccountReconciliation,
  CashFlowReport,
  NetWorthItem,
  NetWorthReport,
  Quality,
  Total,
} from "../../api/generated/api.schemas";
export type MissingInput = NetWorthReport["missing_inputs"][number];

/** Without a currency the API reports in the home currency. */
export function useCashFlow(start: string, end: string, currency: string | null, ready = true) {
  return useQuery(
    getGetCashFlowReportQueryOptions(
      { start, end, currency },
      { query: { enabled: ready && start <= end } },
    ),
  );
}

/** Net worth today, in the home currency unless given. */
export function useNetWorth(currency: string | null, ready = true) {
  return useQuery(getGetNetWorthReportQueryOptions({ currency }, { query: { enabled: ready } }));
}

/** Single-currency cash and card accounts are the ones the reconciliation API can check. */
const RECONCILABLE_SUBTYPES: ReadonlySet<string> = new Set([
  "checking",
  "savings",
  "cash",
  "credit_card",
]);

export function isReconcilable(account: AccountRead): boolean {
  return account.currency !== null && RECONCILABLE_SUBTYPES.has(account.subtype);
}

export interface ReconciliationResult {
  account: AccountRead;
  data: AccountReconciliationRead | undefined;
  isError: boolean;
  isPending: boolean;
}

/** Statement reconciliation status of every active cash/card account. */
export function useReconciliations(): {
  pending: boolean;
  failed: boolean;
  results: ReconciliationResult[];
} {
  const accounts = useQuery(getListAccountsQueryOptions({ status: "active" }));
  const reconcilable = (accounts.data ?? []).filter(isReconcilable);
  const queries = useQueries({
    queries: reconcilable.map((account) => getGetAccountReconciliationQueryOptions(account.id)),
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
