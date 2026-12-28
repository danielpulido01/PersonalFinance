import { MutationCache, QueryCache, QueryClient } from "@tanstack/react-query";
import { AUTH_STATUS_KEY } from "./auth";
import { ApiError } from "./client";

/**
 * Ask the API again whether the session is valid when a request was refused for lack of one; the
 * AuthGuard then leads to login. The code decides, not status 401: a wrong password is a 401 too.
 */
function recheckSession(queryClient: QueryClient, error: Error) {
  if (!(error instanceof ApiError && error.code === "unauthorized")) return;
  // A page's requests fail together: the first one starts the check, the others join it.
  void queryClient.invalidateQueries({ queryKey: AUTH_STATUS_KEY }, { cancelRefetch: false });
}

export function createQueryClient(): QueryClient {
  const queryClient: QueryClient = new QueryClient({
    queryCache: new QueryCache({
      onError: (error, query) => {
        // The check itself must not start another one.
        if (query.queryKey[0] !== AUTH_STATUS_KEY[0]) recheckSession(queryClient, error);
      },
    }),
    mutationCache: new MutationCache({
      onError: (error) => {
        recheckSession(queryClient, error);
      },
    }),
    defaultOptions: {
      queries: {
        staleTime: 30_000,
        refetchOnWindowFocus: false,
        // Don't retry client errors (4xx); retry transient failures twice.
        retry: (failureCount, error) =>
          !(error instanceof ApiError && error.status >= 400 && error.status < 500) &&
          failureCount < 2,
      },
    },
  });
  return queryClient;
}
