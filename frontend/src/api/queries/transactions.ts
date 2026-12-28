import { infiniteQueryOptions, queryOptions } from "@tanstack/react-query";
import { api } from "../client";
import type { components } from "../schema";

type S = components["schemas"];
export type ReviewPage = S["ReviewPage"];
export type CategoryRead = S["CategoryRead"];
export type LineageRead = S["LineageRead"];

export interface ReviewFilters {
  start_date?: string;
  end_date?: string;
  account_id?: string;
  category_id?: string;
  uncategorized?: boolean;
}

export const TRANSACTIONS_KEY = ["transactions-review"] as const;

export function reviewQuery(filters: ReviewFilters) {
  return infiniteQueryOptions({
    queryKey: [...TRANSACTIONS_KEY, "list", filters],
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) =>
      api.get<ReviewPage>("/transactions/review", {
        query: {
          start_date: filters.start_date || undefined,
          end_date: filters.end_date || undefined,
          account_id: filters.account_id || undefined,
          category_id: filters.category_id || undefined,
          uncategorized: filters.uncategorized ? true : undefined,
          cursor: pageParam,
        },
      }),
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
}

export function lineageQuery(eventId: string) {
  return queryOptions({
    queryKey: [...TRANSACTIONS_KEY, "lineage", eventId],
    queryFn: () => api.get<LineageRead>(`/transactions/review/${eventId}/lineage`),
  });
}

export function categoriesQuery() {
  return queryOptions({
    queryKey: ["categories"],
    queryFn: () => api.get<CategoryRead[]>("/categories"),
  });
}
