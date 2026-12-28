import { http, HttpResponse } from "msw/http";
import { describe, expect, it } from "vitest";
import { apiRequest } from "../api/client";
import { bodiesTo, queriesTo, requestsTo, resetApi, mockApi } from "./server";

// `setup.ts` fails a test for every problem that `resetApi` returns after it.

describe("the test API", () => {
  it("reports a request that no handler expects, even if the app hides the error", async () => {
    await apiRequest("/unknown", { method: "GET" }).catch(() => undefined);
    const problems = await resetApi();
    expect(problems).toHaveLength(1);
    expect(problems[0]).toMatch(/^Unexpected request: GET http:\/\/localhost.*\/api\/v1\/unknown$/);
  });

  it("reports a request that is still on its way when the test ends", async () => {
    void apiRequest("/late", { method: "GET" }).catch(() => undefined);
    expect(await resetApi()).toHaveLength(1);
  });

  it("reports an expectation that fails inside a handler", async () => {
    mockApi(
      http.get("/api/v1/things", () => {
        expect("this").toBe("that");
        return HttpResponse.json([]);
      }),
    );
    await apiRequest("/things", { method: "GET" }).catch(() => undefined);
    const problems = await resetApi();
    expect(problems).toHaveLength(1);
    expect(problems[0]).toMatch(/^A request handler threw: AssertionError/);
  });

  it("records requests, and forgets them and the handlers after a test", async () => {
    mockApi(http.post("/api/v1/things", () => HttpResponse.json({ ok: true })));
    await apiRequest("/things?page=2", { method: "POST", body: '{"amount":"10.50"}' });
    expect(requestsTo("GET /api/v1/things")).toHaveLength(0);
    expect(queriesTo("POST /api/v1/things").map(String)).toEqual(["page=2"]);
    expect(await bodiesTo("POST /api/v1/things")).toEqual([{ amount: "10.50" }]);

    expect(await resetApi()).toEqual([]);
    expect(requestsTo("POST /api/v1/things")).toHaveLength(0);
    await expect(apiRequest("/things", { method: "POST" })).rejects.toThrow(
      "The API could not be reached.",
    );
    expect(await resetApi()).toHaveLength(1);
  });
});
