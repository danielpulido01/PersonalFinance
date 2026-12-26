import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import type { components } from "../../api/schema";

export type SettingsOverview = components["schemas"]["SettingsOverview"];
export type ConnectorFreshness = components["schemas"]["ConnectorFreshness"];
export type SecretStatus = components["schemas"]["SecretStatus"];
export type JobRead = components["schemas"]["JobRead"];
export type PurgeRequest = components["schemas"]["PurgeRequest"];
export type PurgeResponse = components["schemas"]["PurgeResponse"];
export type ImportProfile = components["schemas"]["ImportProfileRead"];
export type Workspace = components["schemas"]["WorkspaceResponse"];

const KEY = "settings";
const TERMINAL = new Set(["succeeded", "failed", "cancelled", "dead_letter"]);

export function useSettingsOverview() {
  return useQuery({
    queryKey: [KEY, "overview"],
    queryFn: () => api.get<SettingsOverview>("/settings"),
  });
}

export function useImportProfiles() {
  return useQuery({
    queryKey: [KEY, "import-profiles"],
    queryFn: async () => {
      const workspace = await api.get<Workspace>("/workspace");
      // TODO(WI-03): drop the header once import profiles use the session workspace.
      return api.get<ImportProfile[]>("/import-profiles", {
        query: { latest_only: true },
        headers: { "X-Workspace-ID": workspace.id },
      });
    },
  });
}

/** Poll a job until it reaches a terminal state. */
export function useJob(jobId: string | null) {
  return useQuery({
    queryKey: [KEY, "job", jobId],
    enabled: jobId !== null,
    queryFn: () => api.get<JobRead>(`/jobs/${jobId ?? ""}`),
    refetchInterval: (query) =>
      query.state.data && TERMINAL.has(query.state.data.state) ? false : 2000,
  });
}

export function useStartBackup() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<JobRead>("/settings/backup"),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: [KEY, "overview"] }),
  });
}

export function useRunRetention() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<JobRead>("/settings/retention/run"),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: [KEY, "overview"] }),
  });
}

/** Irreversible; the caller drops cached private data and re-checks auth afterwards. */
export function usePurge() {
  return useMutation({
    mutationFn: (body: PurgeRequest) => api.post<PurgeResponse>("/settings/purge", body),
  });
}

export function isTerminal(state: string): boolean {
  return TERMINAL.has(state);
}
