import { getGetCurrentWorkspaceQueryOptions } from "../generated/workspace";

/** The workspace of the session. Only the Settings page changes it, and updates this query. */
export function workspaceQuery() {
  return getGetCurrentWorkspaceQueryOptions({ query: { staleTime: Infinity } });
}
