import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, api } from "../../api/client";
import type { components } from "../../api/schema";

type S = components["schemas"];
export type Account = S["AccountRead"];
export type AccountCreate = S["AccountCreate"];
export type AccountCreated = S["AccountCreated"];
export type AccountType = S["AccountType"];
export type Workspace = S["WorkspaceResponse"];
export type ImportProfile = S["ImportProfileRead"];
export type ImportDetail = S["ImportRead"];
export type ImportCreated = S["ImportCreated"];
export type ImportSummary = S["ImportSummary"];
export type ImportStage = S["ImportStage"];
export type StagedRow = S["StagedRowRead"];
export type StagedRowPage = S["StagedRowPage"];
export type StagedRowStatus = S["StagedRowStatus"];
export type MatchedEvent = S["MatchedEventRead"];
export type Job = S["JobRead"];
export type JobState = S["JobState"];
export type ApproveRequest = S["ApproveIn"];
export type ApprovalResult = S["ApprovalRead"];
export type Decision = S["DecisionIn"];
export type DecisionAction = Decision["action"];

const KEY = "imports";
/** Row pages are fetched up to this many rows for one review (the API caps a page at 500). */
export const MAX_REVIEW_ROWS = 10_000;
const ROW_PAGE = 500;
/** Polling interval while a parse job is still queued/running/retrying. */
export const POLL_MS = 1_500;

/** Import stages in which the owner can still review and approve. */
export const REVIEWABLE: ReadonlySet<ImportStage> = new Set(["validated", "review_required"]);
const TERMINAL_JOB: ReadonlySet<JobState> = new Set([
  "succeeded",
  "failed",
  "cancelled",
  "dead_letter",
]);

/** Keep polling while the batch is still being parsed (job not finished, batch only uploaded). */
export function needsPolling(detail: ImportDetail | undefined): boolean {
  if (!detail) return false;
  if (detail.job) return !TERMINAL_JOB.has(detail.job.state);
  return detail.status === "uploaded";
}

export function useWorkspace() {
  return useQuery({
    queryKey: ["workspace"],
    queryFn: () => api.get<Workspace>("/workspace"),
    staleTime: Infinity,
  });
}

export function useAccounts() {
  return useQuery({
    queryKey: ["accounts"],
    queryFn: () => api.get<Account[]>("/accounts", { query: { status: "active" } }),
  });
}

export function useCreateAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: AccountCreate) => api.post<AccountCreated>("/accounts", body),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["accounts"] }),
  });
}

export function useImportProfiles(workspaceId: string | undefined) {
  return useQuery({
    queryKey: [KEY, "profiles", workspaceId],
    enabled: workspaceId !== undefined,
    queryFn: () =>
      api.get<ImportProfile[]>("/import-profiles", {
        query: { latest_only: true },
        headers: { "X-Workspace-ID": workspaceId ?? "" },
      }),
  });
}

export function useImportHistory() {
  return useQuery({
    queryKey: [KEY, "history"],
    queryFn: () => api.get<ImportSummary[]>("/imports", { query: { limit: 50 } }),
  });
}

export function useImportDetail(importId: string | null) {
  return useQuery({
    queryKey: [KEY, "detail", importId],
    enabled: importId !== null,
    queryFn: () => api.get<ImportDetail>(`/imports/${importId ?? ""}`),
    refetchInterval: (query) => (needsPolling(query.state.data) ? POLL_MS : false),
  });
}

export interface RowsResult {
  rows: StagedRow[];
  truncated: boolean;
}

/** Every staged row of the import in file order (cursor pages, capped at MAX_REVIEW_ROWS). */
export function useImportRows(importId: string | null, revision: number | null, enabled: boolean) {
  return useQuery({
    queryKey: [KEY, "rows", importId, revision],
    enabled: enabled && importId !== null,
    queryFn: async (): Promise<RowsResult> => {
      const rows: StagedRow[] = [];
      let cursor: string | null = null;
      do {
        const page: StagedRowPage = await api.get<StagedRowPage>(`/imports/${importId ?? ""}/rows`, {
          query: { limit: ROW_PAGE, cursor: cursor ?? undefined },
        });
        rows.push(...page.items);
        cursor = page.next_cursor;
      } while (cursor && rows.length < MAX_REVIEW_ROWS);
      return { rows, truncated: cursor !== null };
    },
  });
}

export interface UploadInput {
  file: File;
  accountId: string;
  profileId: string;
}

export function useUploadImport() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ file, accountId, profileId }: UploadInput) => {
      const form = new FormData();
      form.append("file", file, file.name);
      form.append("account_id", accountId);
      form.append("profile_id", profileId);
      return api.post<ImportCreated>("/imports", form);
    },
    onSuccess: (created) => {
      queryClient.setQueryData([KEY, "detail", created.id], created);
      return queryClient.invalidateQueries({ queryKey: [KEY, "history"] });
    },
  });
}

export function useApproveImport(importId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: ApproveRequest) =>
      api.post<ApprovalResult>(`/imports/${importId}/approve`, body),
    onSettled: () => queryClient.invalidateQueries({ queryKey: [KEY] }),
  });
}

export function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return "Something went wrong.";
}

export function errorCode(error: unknown): string | null {
  return error instanceof ApiError ? error.code : null;
}
