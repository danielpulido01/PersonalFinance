import { queryOptions } from "@tanstack/react-query";
import { api } from "../client";
import type { components } from "../schema";
import { isFinished } from "./jobs";

type S = components["schemas"];
export type ImportProfile = S["ImportProfileRead"];
export type ImportDetail = S["ImportRead"];
export type ImportSummary = S["ImportSummary"];
export type StagedRow = S["StagedRowRead"];
export type StagedRowPage = S["StagedRowPage"];

/** Row pages are fetched up to this many rows for one review (the API caps a page at 500). */
export const MAX_REVIEW_ROWS = 10_000;
const ROW_PAGE = 500;
/** Polling interval while a parse job is still queued/running/retrying. */
export const POLL_MS = 1_500;

export const IMPORTS_KEY = ["imports"] as const;
export const IMPORT_HISTORY_KEY = [...IMPORTS_KEY, "history"] as const;

/** Keep polling while the batch is still being parsed (job not finished, batch only uploaded). */
export function needsPolling(detail: ImportDetail | undefined): boolean {
  if (!detail) return false;
  if (detail.job) return !isFinished(detail.job);
  return detail.status === "uploaded";
}

/** Latest import profiles of the session's workspace (scoped server-side). */
export function importProfilesQuery() {
  return queryOptions({
    queryKey: ["import-profiles", { latest_only: true }],
    queryFn: () => api.get<ImportProfile[]>("/import-profiles", { query: { latest_only: true } }),
  });
}

/** The latest imports, polled while a parse job of one of them is unfinished. */
export function importHistoryQuery() {
  return queryOptions({
    queryKey: IMPORT_HISTORY_KEY,
    queryFn: () => api.get<ImportSummary[]>("/imports", { query: { limit: 50 } }),
    refetchInterval: ({ state }) =>
      state.data?.some(({ job }) => job && !isFinished(job)) ? POLL_MS : false,
  });
}

export function importDetailQuery(importId: string) {
  return queryOptions({
    queryKey: [...IMPORTS_KEY, "detail", importId],
    queryFn: () => api.get<ImportDetail>(`/imports/${importId}`),
    refetchInterval: ({ state }) => (needsPolling(state.data) ? POLL_MS : false),
  });
}

export interface RowsResult {
  rows: StagedRow[];
  truncated: boolean;
}

/** Every staged row of the import in file order (cursor pages, capped at MAX_REVIEW_ROWS). */
export function importRowsQuery(importId: string, revision: number) {
  return queryOptions({
    queryKey: [...IMPORTS_KEY, "rows", importId, revision],
    queryFn: async (): Promise<RowsResult> => {
      const rows: StagedRow[] = [];
      let cursor: string | null = null;
      do {
        const page: StagedRowPage = await api.get<StagedRowPage>(`/imports/${importId}/rows`, {
          query: { limit: ROW_PAGE, cursor: cursor ?? undefined },
        });
        rows.push(...page.items);
        cursor = page.next_cursor;
      } while (cursor && rows.length < MAX_REVIEW_ROWS);
      return { rows, truncated: cursor !== null };
    },
  });
}
