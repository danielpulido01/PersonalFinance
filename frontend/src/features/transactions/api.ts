import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import { ApiError } from "../../api/client";
import { getListAccountsQueryOptions } from "../../api/generated/accounts";
import { getListCategoriesQueryOptions } from "../../api/generated/categories";
import {
  applyCategorySuggestions,
  categorizeTransaction,
  getGetTransactionLineageQueryOptions,
} from "../../api/generated/transactions";
import { invalidateLedger } from "../../api/queries/ledger";
import { reviewQuery, type ReviewFilters } from "../../api/queries/transactions";

export type {
  CategoryRead,
  LineageRead,
  ReviewItemRead as ReviewItem,
  ReviewPage,
} from "../../api/generated/api.schemas";
export type { ReviewFilters };

export function useReview(filters: ReviewFilters) {
  return useInfiniteQuery(reviewQuery(filters));
}

export function useCategories() {
  return useQuery(getListCategoriesQueryOptions());
}

export function useAccounts() {
  return useQuery(getListAccountsQueryOptions());
}

export function useLineage(eventId: string) {
  return useQuery(getGetTransactionLineageQueryOptions(eventId));
}

/** A refusal (409) means that the list on screen is out of date, so load it again. */
async function reloadIfRefused(queryClient: QueryClient, error: unknown): Promise<void> {
  if (error instanceof ApiError && error.status === 409) await invalidateLedger(queryClient);
}

export function useCategorize() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (args: { eventId: string; categoryId: string; expectedEntryId: string | null }) =>
      categorizeTransaction(args.eventId, {
        category_id: args.categoryId,
        expected_entry_id: args.expectedEntryId,
      }),
    onSuccess: () => invalidateLedger(queryClient),
    onError: (error) => reloadIfRefused(queryClient, error),
  });
}

export function useApplySuggestions() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (filters: ReviewFilters) =>
      applyCategorySuggestions({
        start_date: filters.start_date || null,
        end_date: filters.end_date || null,
        account_id: filters.account_id || null,
      }),
    onSuccess: () => invalidateLedger(queryClient),
    onError: (error) => reloadIfRefused(queryClient, error),
  });
}
