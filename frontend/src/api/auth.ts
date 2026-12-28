import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "./client";
import type { components } from "./schema";

export type AuthStatus = components["schemas"]["AuthStatusResponse"];
export type SessionInfo = components["schemas"]["SessionResponse"];
export type SetupRequest = components["schemas"]["SetupRequest"];
export type LoginRequest = components["schemas"]["LoginRequest"];

export const AUTH_STATUS_KEY = ["auth", "status"] as const;

export function useAuthStatus() {
  return useQuery({
    queryKey: AUTH_STATUS_KEY,
    queryFn: () => api.get<AuthStatus>("/auth/status"),
    staleTime: 0,
  });
}

/** After login, setup, logout or a purge, drop every cached (private) query and re-check the session. */
export function useResetOnAuthChange() {
  const queryClient = useQueryClient();
  return async () => {
    queryClient.removeQueries({ predicate: (q) => q.queryKey[0] !== "auth" });
    await queryClient.invalidateQueries({ queryKey: AUTH_STATUS_KEY });
  };
}

export function useLogin() {
  const reset = useResetOnAuthChange();
  return useMutation({
    mutationFn: (body: LoginRequest) => api.post<SessionInfo>("/auth/login", body),
    onSuccess: reset,
  });
}

export function useSetup() {
  const reset = useResetOnAuthChange();
  return useMutation({
    mutationFn: (body: SetupRequest) => api.post<SessionInfo>("/auth/setup", body),
    onSuccess: reset,
  });
}

export function useLogout() {
  const reset = useResetOnAuthChange();
  return useMutation({
    mutationFn: () => api.post<undefined>("/auth/logout"),
    onSettled: reset,
  });
}
