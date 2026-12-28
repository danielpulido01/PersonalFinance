import { queryOptions } from "@tanstack/react-query";
import { api } from "../client";
import type { components } from "../schema";

type S = components["schemas"];
export type CashFlowReport = S["CashFlowReport"];
export type NetWorthReport = S["NetWorthReport"];
export type AccountReconciliation = S["AccountReconciliationRead"];

export const FINANCE_KEY = ["finance"] as const;
export const RECONCILIATION_KEY = ["reconciliation"] as const;

/** GET /finance/cash-flow; without a currency the API reports in the home currency. */
export function cashFlowQuery(start: string, end: string, currency: string | null) {
  return queryOptions({
    queryKey: [...FINANCE_KEY, "cash-flow", { start, end, currency }],
    queryFn: () =>
      api.get<CashFlowReport>("/finance/cash-flow", { query: { start, end, currency } }),
  });
}

/** GET /finance/net-worth; today and the home currency unless given. */
export function netWorthQuery(currency: string | null, asOf?: string) {
  return queryOptions({
    queryKey: [...FINANCE_KEY, "net-worth", { asOf, currency }],
    queryFn: () =>
      api.get<NetWorthReport>("/finance/net-worth", { query: { as_of: asOf, currency } }),
  });
}

/** Statement reconciliation status of one account. */
export function reconciliationQuery(accountId: string) {
  return queryOptions({
    queryKey: [...RECONCILIATION_KEY, accountId],
    queryFn: () => api.get<AccountReconciliation>(`/accounts/${accountId}/reconciliation`),
  });
}
