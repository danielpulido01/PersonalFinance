import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import { api, ApiError, apiFetch } from "../../api/client";
import { getListAccountsQueryOptions } from "../../api/generated/accounts";
import { invalidateLedger } from "../../api/queries/ledger";
import {
  categoriesQuery,
  lineageQuery,
  reviewQuery,
  type ReviewFilters,
} from "../../api/queries/transactions";
import type { components } from "../../api/schema";

export type ReviewItem = components["schemas"]["ReviewItemRead"];
export type ReviewPage = components["schemas"]["ReviewPage"];
export type CategoryRead = components["schemas"]["CategoryRead"];
export type CategorizeRead = components["schemas"]["CategorizeRead"];
export type LineageRead = components["schemas"]["LineageRead"];
export type ApplySuggestionsRead = components["schemas"]["ApplySuggestionsRead"];

export type { ReviewFilters };

export function useReview(filters: ReviewFilters) {
  return useInfiniteQuery(reviewQuery(filters));
}

export function useCategories() {
  return useQuery(categoriesQuery());
}

export function useAccounts() {
  return useQuery(getListAccountsQueryOptions());
}

export function useLineage(eventId: string) {
  return useQuery(lineageQuery(eventId));
}

/** A refusal (409) means that the list on screen is out of date, so load it again. */
async function reloadIfRefused(queryClient: QueryClient, error: unknown): Promise<void> {
  if (error instanceof ApiError && error.status === 409) await invalidateLedger(queryClient);
}

export function useCategorize() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (args: { eventId: string; categoryId: string; expectedEntryId: string | null }) =>
      apiFetch<CategorizeRead>(`/transactions/review/${args.eventId}/category`, {
        method: "POST",
        body: { category_id: args.categoryId, expected_entry_id: args.expectedEntryId },
      }),
    onSuccess: () => invalidateLedger(queryClient),
    onError: (error) => reloadIfRefused(queryClient, error),
  });
}

export function useApplySuggestions() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (filters: ReviewFilters) =>
      api.post<ApplySuggestionsRead>("/transactions/review/apply-suggestions", {
        start_date: filters.start_date || null,
        end_date: filters.end_date || null,
        account_id: filters.account_id || null,
      }),
    onSuccess: () => invalidateLedger(queryClient),
    onError: (error) => reloadIfRefused(queryClient, error),
  });
}
