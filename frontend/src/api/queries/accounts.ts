import { queryOptions } from "@tanstack/react-query";
import { api } from "../client";
import type { components } from "../schema";

export type Account = components["schemas"]["AccountRead"];
export type AccountStatus = components["schemas"]["AccountStatus"];

export const ACCOUNTS_KEY = ["accounts"] as const;

/** Accounts of the workspace; every account, closed ones too, when no status is given. */
export function accountsQuery(status?: AccountStatus) {
  return queryOptions({
    queryKey: [...ACCOUNTS_KEY, { status }],
    queryFn: () => api.get<Account[]>("/accounts", { query: { status } }),
  });
}
