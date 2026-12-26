import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, apiFetch } from "../../api/client";
import type { components } from "../../api/schema";

export type ReviewItem = components["schemas"]["ReviewItemRead"];
export type ReviewPage = components["schemas"]["ReviewPage"];
export type CategoryRead = components["schemas"]["CategoryRead"];
export type CategorizeRead = components["schemas"]["CategorizeRead"];
export type LineageRead = components["schemas"]["LineageRead"];
export type AccountRead = components["schemas"]["AccountRead"];
export type ApplySuggestionsRead = components["schemas"]["ApplySuggestionsRead"];

export interface ReviewFilters {
  start_date?: string;
  end_date?: string;
  account_id?: string;
  category_id?: string;
  uncategorized?: boolean;
}

const KEY = "transactions-review";

export function useReview(filters: ReviewFilters) {
  return useInfiniteQuery({
    queryKey: [KEY, "list", filters],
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

export function useCategories() {
  return useQuery({
    queryKey: ["categories"],
    queryFn: () => api.get<CategoryRead[]>("/categories"),
  });
}

export function useAccounts() {
  return useQuery({
    queryKey: ["accounts"],
    queryFn: () => api.get<AccountRead[]>("/accounts"),
  });
}

export function useLineage(eventId: string | null) {
  return useQuery({
    queryKey: [KEY, "lineage", eventId],
    queryFn: () => api.get<LineageRead>(`/transactions/review/${eventId ?? ""}/lineage`),
    enabled: eventId !== null,
  });
}

export function useCategorize() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (args: { eventId: string; categoryId: string; expectedEntryId: string | null }) =>
      apiFetch<CategorizeRead>(`/transactions/review/${args.eventId}/category`, {
        method: "POST",
        body: { category_id: args.categoryId, expected_entry_id: args.expectedEntryId },
      }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: [KEY] }),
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
    onSuccess: () => queryClient.invalidateQueries({ queryKey: [KEY] }),
  });
}
