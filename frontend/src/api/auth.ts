import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { LoginRequest, SetupRequest } from "./generated/api.schemas";
import {
  getGetAuthStatusQueryKey,
  getGetAuthStatusQueryOptions,
  login,
  logout,
  setupOwner,
} from "./generated/auth";

export const AUTH_STATUS_KEY = getGetAuthStatusQueryKey();

export function useAuthStatus() {
  return useQuery(getGetAuthStatusQueryOptions({ query: { staleTime: 0 } }));
}

/**
 * After login, setup, logout or a purge, drop every cached (private) query and re-check the session.
 * Everything is private except what the API has under `/auth`: a query key starts with the first
 * part of the path (see `orval.config.ts`).
 */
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
    mutationFn: (body: LoginRequest) => login(body),
    onSuccess: reset,
  });
}

export function useSetup() {
  const reset = useResetOnAuthChange();
  return useMutation({
    mutationFn: (body: SetupRequest) => setupOwner(body),
    onSuccess: reset,
  });
}

export function useLogout() {
  const reset = useResetOnAuthChange();
  return useMutation({
    mutationFn: () => logout(),
    onSettled: reset,
  });
}
