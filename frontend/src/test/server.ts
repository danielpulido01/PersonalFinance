import { HttpResponse, type HttpHandler } from "msw/http";
import { setupServer } from "msw/node";
import type { ApiErrorBody } from "../api/client";

/**
 * The API of the tests. No network is ever used: `setup.ts` starts this server for every test file,
 * and a request without a handler fails the test.
 *
 * Handlers are plain MSW handlers, so generated ones can be passed to `useApi` as they are.
 */
export const server = setupServer();

const requests: Request[] = [];
const problems: string[] = [];

server.events.on("request:start", ({ request }) => {
  requests.push(request.clone());
});
// MSW answers 500 when a handler throws, which would hide an `expect` that fails inside one.
server.events.on("unhandledException", ({ error }) => {
  problems.push(`A request handler threw: ${String(error)}`);
});

export function listen() {
  server.listen({
    onUnhandledFrame: ({ frame, defaults }) => {
      const what =
        frame.protocol === "http"
          ? `${frame.data.request.method} ${frame.data.request.url}`
          : "a WebSocket connection";
      problems.push(`Unexpected request: ${what}`);
      defaults.error();
    },
  });
}

/** Add handlers for this test. The first one that matches answers, also before earlier calls. */
export function useApi(...handlers: HttpHandler[]) {
  server.use(...handlers);
}

/** The requests of this test for "METHOD /api/v1/path" (query string ignored), oldest first. */
export function requestsTo(route: string): Request[] {
  return requests.filter((r) => `${r.method} ${new URL(r.url).pathname}` === route);
}

/** Every request of this test, oldest first. */
export function allRequests(): readonly Request[] {
  return requests;
}

/** The query strings of the requests for "METHOD /api/v1/path", oldest first. */
export function queriesTo(route: string): URLSearchParams[] {
  return requestsTo(route).map((r) => new URL(r.url).searchParams);
}

/** The JSON bodies of the requests for "METHOD /api/v1/path", oldest first. */
export function bodiesTo(route: string): Promise<unknown[]> {
  return Promise.all(requestsTo(route).map((r) => r.clone().json() as Promise<unknown>));
}

/** An error response of the API. */
export function apiError(
  status: number,
  code: string,
  message = "Synthetic failure.",
  field: string | null = null,
) {
  return HttpResponse.json<ApiErrorBody>({ code, message, field, request_id: null }, { status });
}

/** Forget this test's handlers and requests. Returns what must fail the test. */
export async function resetApi(): Promise<string[]> {
  // A request sent just before the end reaches the server a moment later.
  await new Promise((resolve) => setTimeout(resolve, 0));
  server.resetHandlers();
  requests.length = 0;
  return problems.splice(0);
}
