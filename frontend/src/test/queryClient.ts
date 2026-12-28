import type { QueryClient } from "@tanstack/react-query";
import { createQueryClient } from "../api/queryClient";

/** The app's query client without retries, so a stubbed failure shows at once. */
export function createTestQueryClient(): QueryClient {
  const client = createQueryClient();
  const defaults = client.getDefaultOptions();
  client.setDefaultOptions({ ...defaults, queries: { ...defaults.queries, retry: false } });
  return client;
}
