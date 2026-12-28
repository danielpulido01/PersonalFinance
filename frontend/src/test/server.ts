import { http, HttpResponse, type HttpHandler } from "msw/http";
import { setupServer } from "msw/node";
import type { ApiErrorBody } from "../api/client";

const requests: Request[] = [];
const problems: string[] = [];

/** Runs before the test's own handlers and lets them answer. */
const record = http.all("*", async ({ request }) => {
  const { method, url, headers } = request;
  // Read now: the body is gone once the request has its answer.
  const body = request.body ? await request.clone().arrayBuffer() : null;
  requests.push(new Request(url, { method, headers, body }));
});

/** Runs last. The app may hide a failed request, so remember it: `setup.ts` fails the test. */
const refuse = http.all("*", ({ request }) => {
  problems.push(`Unexpected request: ${request.method} ${request.url}`);
  return HttpResponse.error();
});

/**
 * The API of the tests. No network is ever used: `setup.ts` starts this server for every test file,
 * and a request that no handler expects fails the test.
 */
export const server = setupServer(record, refuse);

// MSW answers 500 when a handler throws, which would hide an `expect` that fails inside one.
server.events.on("unhandledException", ({ error }) => {
  problems.push(`A request handler threw: ${String(error)}`);
});

let mocked: HttpHandler[] = [];

/**
 * Add handlers for this test. The first one that matches answers, and later calls come first.
 * These are plain MSW handlers, so generated ones can be passed as they are.
 */
export function mockApi(...handlers: HttpHandler[]) {
  mocked = [...handlers, ...mocked];
  server.resetHandlers(record, ...mocked, refuse);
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
  // A request sent just before the end arrives one timer later. Wait longer than that, or it would
  // be reported for the next test.
  await new Promise((resolve) => setTimeout(resolve, 10));
  mocked = [];
  server.resetHandlers(record, refuse);
  requests.length = 0;
  return problems.splice(0);
}
