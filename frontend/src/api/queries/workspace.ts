import { queryOptions } from "@tanstack/react-query";
import { api } from "../client";
import type { components } from "../schema";

export type Workspace = components["schemas"]["WorkspaceResponse"];

export function workspaceQuery() {
  return queryOptions({
    queryKey: ["workspace"],
    queryFn: () => api.get<Workspace>("/workspace"),
    staleTime: Infinity,
  });
}
