import { infiniteQueryOptions } from "@tanstack/react-query";
import { getListTransactionReviewQueryKey, listTransactionReview } from "../generated/transactions";

export interface ReviewFilters {
  start_date?: string;
  end_date?: string;
  account_id?: string;
  category_id?: string;
  uncategorized?: boolean;
}

/** The transactions to review, one page at a time. */
export function reviewQuery(filters: ReviewFilters) {
  return infiniteQueryOptions({
    queryKey: [...getListTransactionReviewQueryKey(), "pages", filters],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam }) =>
      listTransactionReview({
        start_date: filters.start_date || null,
        end_date: filters.end_date || null,
        account_id: filters.account_id || null,
        category_id: filters.category_id || null,
        ...(filters.uncategorized ? { uncategorized: true } : {}),
        cursor: pageParam,
      }),
    getNextPageParam: (last) => last.next_cursor,
  });
}
