import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createAccount, getListAccountsQueryOptions } from "../../api/generated/accounts";
import type { AccountCreate, ApproveIn, ImportStage } from "../../api/generated/api.schemas";
import { approveImport, createImport } from "../../api/generated/imports";
import {
  importDetailQuery,
  importHistoryQuery,
  importProfilesQuery,
  importRowsQuery,
} from "../../api/queries/imports";
import { invalidateLedger } from "../../api/queries/ledger";
import { SETTINGS_KEY } from "../../api/queries/settings";

export type {
  AccountRead as Account,
  AccountType,
  DecisionIn as Decision,
  DecisionInAction as DecisionAction,
  ImportCreated,
  ImportProfileRead as ImportProfile,
  ImportRead as ImportDetail,
  ImportStage,
  ImportSummary,
  JobRead as Job,
  MatchedEventRead as MatchedEvent,
  StagedRowRead as StagedRow,
  StagedRowStatus,
} from "../../api/generated/api.schemas";

/** Import stages in which the owner can still review and approve. */
export const REVIEWABLE: ReadonlySet<ImportStage> = new Set(["validated", "review_required"]);

export function useAccounts() {
  return useQuery(getListAccountsQueryOptions({ status: "active" }));
}

export function useCreateAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: AccountCreate) => createAccount(body),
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
    mutationFn: ({ file, accountId, profileId }: UploadInput) =>
      createImport({ file, account_id: accountId, profile_id: profileId }),
    onSuccess: (created) => {
      queryClient.setQueryData(importDetailQuery(created.id).queryKey, created);
      return Promise.all([
        queryClient.invalidateQueries({ queryKey: importHistoryQuery().queryKey }),
        // The data freshness table counts the uploaded files.
        queryClient.invalidateQueries({ queryKey: SETTINGS_KEY }),
      ]);
    },
  });
}

export function useApproveImport(importId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: ApproveIn) => approveImport(importId, body),
    // On failure too: after a revision conflict the page says that the review was reloaded.
    onSettled: () => invalidateLedger(queryClient),
  });
}
