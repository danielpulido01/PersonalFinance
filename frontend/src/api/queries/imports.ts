import { queryOptions } from "@tanstack/react-query";
import type { ImportRead, StagedRowPage, StagedRowRead } from "../generated/api.schemas";
import { getListImportProfilesQueryOptions } from "../generated/import-profiles";
import {
  getGetImportQueryOptions,
  getListImportRowsQueryKey,
  getListImportsQueryOptions,
  listImportRows,
} from "../generated/imports";
import { isFinished } from "./jobs";

/** Row pages are fetched up to this many rows for one review (the API caps a page at 500). */
export const MAX_REVIEW_ROWS = 10_000;
const ROW_PAGE = 500;
/** Polling interval while a parse job is still queued/running/retrying. */
export const POLL_MS = 1_500;

/** Keep polling while the batch is still being parsed (job not finished, batch only uploaded). */
export function needsPolling(detail: ImportRead | undefined): boolean {
  if (!detail) return false;
  if (detail.job) return !isFinished(detail.job);
  return detail.status === "uploaded";
}

/** Latest import profiles of the session's workspace (scoped server-side). */
export function importProfilesQuery() {
  return getListImportProfilesQueryOptions({ latest_only: true });
}

/** The latest imports, polled while a parse job of one of them is unfinished. */
export function importHistoryQuery() {
  return getListImportsQueryOptions(
    { limit: 50 },
    {
      query: {
        refetchInterval: ({ state }) =>
          state.data?.some(({ job }) => job && !isFinished(job)) ? POLL_MS : false,
      },
    },
  );
}

export function importDetailQuery(importId: string) {
  return getGetImportQueryOptions(importId, {
    query: {
      refetchInterval: ({ state }) => (needsPolling(state.data) ? POLL_MS : false),
    },
  });
}

export interface RowsResult {
  rows: StagedRowRead[];
  truncated: boolean;
}

/** Every staged row of the import in file order (cursor pages, capped at MAX_REVIEW_ROWS). */
export function importRowsQuery(importId: string, revision: number) {
  return queryOptions({
    queryKey: [...getListImportRowsQueryKey(importId), { revision }],
    queryFn: async (): Promise<RowsResult> => {
      const rows: StagedRowRead[] = [];
      let cursor: string | null = null;
      do {
        const page: StagedRowPage = await listImportRows(importId, { limit: ROW_PAGE, cursor });
        rows.push(...page.items);
        cursor = page.next_cursor;
      } while (cursor && rows.length < MAX_REVIEW_ROWS);
      return { rows, truncated: cursor !== null };
    },
  });
}
