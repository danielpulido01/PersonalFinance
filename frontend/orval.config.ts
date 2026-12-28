import { defineConfig } from "orval";

/** `API_BASE` in src/api/client.ts, which adds it again to every request. */
const API_PREFIX = /^\/api\/v1(?=\/)/;

// The API client: types, request functions and React Query options (`pnpm gen:api`). A tag of the
// API that the app starts to use has to be added to the list below.
export default defineConfig({
  api: {
    input: {
      target: "./src/api/openapi.json",
      filters: {
        tags: [
          "accounts",
          "auth",
          "categories",
          "finance",
          "health",
          "import-profiles",
          "imports",
          "jobs",
          "portfolio",
          "reconciliation",
          "research",
          "settings",
          "transactions",
          "workspace",
        ],
      },
      override: {
        // Without the prefix a query key starts with the resource, such as ["finance", "net-worth"].
        // Clearing private data and every refresh after a change depend on that first part.
        transformer: (spec) => {
          spec.paths = Object.fromEntries(
            Object.entries(spec.paths ?? {}).map(([path, item]) => [
              path.replace(API_PREFIX, ""),
              item,
            ]),
          );
          return spec;
        },
      },
    },
    output: {
      mode: "tags",
      target: "./src/api/generated/api.ts",
      client: "react-query",
      httpClient: "fetch",
      clean: true,
      formatter: "prettier",
      urlEncodeParameters: true,
      override: {
        mutator: { path: "./src/api/client.ts", name: "apiRequest" },
        // The built-in one sends null as the text "null".
        paramsSerializer: { path: "./src/api/client.ts", name: "toQueryString" },
        fetch: { includeHttpResponseReturnType: false },
        enumGenerationType: "union",
        query: {
          // ["finance", "net-worth"] instead of ["/finance/net-worth"], so that a prefix matches.
          shouldSplitQueryKey: true,
          // A request that has started is finished, also when its page is left.
          signal: false,
          // What to refresh after a change is written by hand, around the generated functions.
          useMutation: false,
        },
      },
    },
  },
});
