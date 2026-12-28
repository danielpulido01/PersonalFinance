import { useEffect } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { JobRead, PurgeRequest } from "../../api/generated/api.schemas";
import {
  getGetSettingsOverviewQueryOptions,
  purgePrivateData,
  runRawRetention,
  startBackup,
} from "../../api/generated/settings";
import { updateCurrentWorkspace } from "../../api/generated/workspace";
import { FINANCE_KEY } from "../../api/queries/finance";
import { importProfilesQuery } from "../../api/queries/imports";
import { isFinished, jobQuery } from "../../api/queries/jobs";
import { SETTINGS_KEY } from "../../api/queries/settings";
import { workspaceQuery } from "../../api/queries/workspace";
import type { components } from "../../api/schema";

export type {
  ConnectorFreshness,
  JobRead,
  SettingsOverview,
} from "../../api/generated/api.schemas";
export type ImportProfile = components["schemas"]["ImportProfileRead"];

export function useSettingsOverview() {
  return useQuery(getGetSettingsOverviewQueryOptions());
}

export function useImportProfiles() {
  return useQuery(importProfilesQuery());
}

/** The latest state of a started job; when it finishes, the overview is refreshed. */
export function useJob(job: JobRead): JobRead {
  const queryClient = useQueryClient();
  const known = isFinished(job);
  const { data } = useQuery({ ...jobQuery(job.id), enabled: !known });
  const latest = known ? job : (data ?? job);
  const justFinished = !known && isFinished(latest);
  useEffect(() => {
    if (justFinished) void queryClient.invalidateQueries({ queryKey: SETTINGS_KEY });
  }, [justFinished, queryClient]);
  return latest;
}

export function useWorkspace() {
  return useQuery(workspaceQuery());
}

export function useSetTimeZone() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (timezone: string) => updateCurrentWorkspace({ timezone }),
    onSuccess: (workspace) => {
      // The workspace query never goes stale by itself.
      queryClient.setQueryData(workspaceQuery().queryKey, workspace);
      // Net worth is as of the API's "today". Other reports ask for their dates explicitly.
      return queryClient.invalidateQueries({ queryKey: FINANCE_KEY });
    },
  });
}

export function useStartBackup() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => startBackup(),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: SETTINGS_KEY }),
  });
}

export function useRunRetention() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => runRawRetention(),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: SETTINGS_KEY }),
  });
}

/** Irreversible; the caller drops cached private data and re-checks auth afterwards. */
export function usePurge() {
  return useMutation({
    mutationFn: (body: PurgeRequest) => purgePrivateData(body),
  });
}
