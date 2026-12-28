import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, api } from "../../api/client";
import { accountsQuery } from "../../api/queries/accounts";
import {
  IMPORT_HISTORY_KEY,
  importDetailQuery,
  importHistoryQuery,
  importProfilesQuery,
  importRowsQuery,
} from "../../api/queries/imports";
import { invalidateLedger } from "../../api/queries/ledger";
import { SETTINGS_KEY } from "../../api/queries/settings";
import type { components } from "../../api/schema";

type S = components["schemas"];
export type Account = S["AccountRead"];
export type AccountCreate = S["AccountCreate"];
export type AccountCreated = S["AccountCreated"];
export type AccountType = S["AccountType"];
export type ImportProfile = S["ImportProfileRead"];
export type ImportDetail = S["ImportRead"];
export type ImportCreated = S["ImportCreated"];
export type ImportSummary = S["ImportSummary"];
export type ImportStage = S["ImportStage"];
export type StagedRow = S["StagedRowRead"];
export type StagedRowStatus = S["StagedRowStatus"];
export type MatchedEvent = S["MatchedEventRead"];
export type Job = S["JobRead"];
export type ApproveRequest = S["ApproveIn"];
export type ApprovalResult = S["ApprovalRead"];
export type Decision = S["DecisionIn"];
export type DecisionAction = Decision["action"];

/** Import stages in which the owner can still review and approve. */
export const REVIEWABLE: ReadonlySet<ImportStage> = new Set(["validated", "review_required"]);

export function useAccounts() {
  return useQuery(accountsQuery("active"));
}

export function useCreateAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: AccountCreate) => api.post<AccountCreated>("/accounts", body),
    // A new account can come with an opening balance, which is posted.
    onSuccess: () => invalidateLedger(queryClient),
  });
}

export function useImportProfiles() {
  return useQuery(importProfilesQuery());
}

export function useImportHistory() {
  return useQuery(importHistoryQuery());
}

export function useImportDetail(importId: string) {
  return useQuery(importDetailQuery(importId));
}

export function useImportRows(importId: string, revision: number) {
  return useQuery(importRowsQuery(importId, revision));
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
      queryClient.setQueryData(importDetailQuery(created.id).queryKey, created);
      return Promise.all([
        queryClient.invalidateQueries({ queryKey: IMPORT_HISTORY_KEY }),
        // The data freshness table counts the uploaded files.
        queryClient.invalidateQueries({ queryKey: SETTINGS_KEY }),
      ]);
    },
  });
}

export function useApproveImport(importId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: ApproveRequest) =>
      api.post<ApprovalResult>(`/imports/${importId}/approve`, body),
    // On failure too: after a revision conflict the page says that the review was reloaded.
    onSettled: () => invalidateLedger(queryClient),
  });
}

export function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return "Something went wrong.";
}

export function errorCode(error: unknown): string | null {
  return error instanceof ApiError ? error.code : null;
}
