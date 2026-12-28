import { http, HttpResponse } from "msw/http";
import { describe, expect, it, vi } from "vitest";
import { apiError, mockApi, requestsTo } from "../test/server";
import { ApiError, api, apiFetch, apiRequest, toQueryString } from "./client";
import { getGetHealthUrl } from "./generated/health";
import { updateCurrentWorkspace } from "./generated/workspace";

const THINGS = "/api/v1/things";

function mockThings() {
  mockApi(
    http.get(THINGS, () => HttpResponse.json({ ok: true })),
    http.post(THINGS, () => HttpResponse.json({ ok: true })),
  );
}

/** The one request sent to THINGS. */
function sent(method: "GET" | "POST"): Request {
  const [request, ...more] = requestsTo(`${method} ${THINGS}`);
  expect(more).toHaveLength(0);
  if (!request) throw new Error("no request was sent");
  return request;
}

describe("apiFetch", () => {
  it("sends credentials and JSON headers to /api/v1", async () => {
    mockThings();
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    await api.post("/things", { amount: "10.50" });
    // Browsers act on this option and do not send it, so it is not in the request MSW sees.
    const [input, init] = fetchSpy.mock.calls[0] ?? [];
    const asked = input instanceof Request ? input : new URL(String(input), location.href);
    expect(new Request(asked, init).credentials).toBe("include");

    const request = sent("POST");
    expect(request.headers.get("Accept")).toBe("application/json");
    expect(request.headers.get("Content-Type")).toBe("application/json");
    expect(await request.text()).toBe('{"amount":"10.50"}');
  });

  it("sends FormData as multipart without forcing a JSON content type", async () => {
    mockThings();
    const form = new FormData();
    form.append("account_id", "synthetic");
    await api.post("/things", form);
    const request = sent("POST");
    expect(request.headers.get("Content-Type")).toMatch(/^multipart\/form-data; boundary=/);
    expect([...(await request.formData())]).toEqual([["account_id", "synthetic"]]);
  });

  it("keeps decimal strings as strings", async () => {
    mockApi(
      http.get(THINGS, () =>
        HttpResponse.json({ amount: "12345678901234.12345678", qty: "0.000000000001" }),
      ),
    );
    const data = await apiFetch<{ amount: string; qty: string }>("/things");
    expect(data.amount).toBe("12345678901234.12345678");
    expect(typeof data.qty).toBe("string");
  });

  it("throws ApiError with the server error shape", async () => {
    mockApi(
      http.get(THINGS, () =>
        HttpResponse.json(
          {
            code: "validation_error",
            message: "The request failed validation.",
            field: "limit",
            request_id: "req-1234",
          },
          { status: 422 },
        ),
      ),
    );
    const error = await apiFetch("/things").catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    const apiFailure = error as ApiError;
    expect(apiFailure.status).toBe(422);
    expect(apiFailure.code).toBe("validation_error");
    expect(apiFailure.field).toBe("limit");
    expect(apiFailure.requestId).toBe("req-1234");
  });

  it("maps non-JSON errors to http_error with the request id header", async () => {
    mockApi(
      http.get(THINGS, () =>
        HttpResponse.html("<html>bad gateway</html>", {
          status: 502,
          headers: { "X-Request-ID": "req-5678" },
        }),
      ),
    );
    const error = (await apiFetch("/things").catch((e: unknown) => e)) as ApiError;
    expect(error.code).toBe("http_error");
    expect(error.status).toBe(502);
    expect(error.requestId).toBe("req-5678");
  });

  it("maps fetch rejection to network_error", async () => {
    mockApi(http.get(THINGS, () => HttpResponse.error()));
    const error = (await apiFetch("/things").catch((e: unknown) => e)) as ApiError;
    expect(error).toBeInstanceOf(ApiError);
    expect(error.code).toBe("network_error");
    expect(error.status).toBe(0);
  });

  it("returns undefined for empty 204 responses", async () => {
    mockApi(http.delete(THINGS, () => new HttpResponse(null, { status: 204 })));
    await expect(apiFetch("/things", { method: "DELETE" })).resolves.toBeUndefined();
  });
});

describe("apiRequest", () => {
  /** The options given to fetch: browsers act on some of them and do not send them. */
  async function optionsFor(init: RequestInit) {
    mockApi(http.all(THINGS, () => HttpResponse.json({})));
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    await apiRequest("/things", init);
    return fetchSpy.mock.calls[0]?.[1];
  }

  it.each(["GET", "POST", "PUT", "PATCH", "DELETE"])(
    "always sends cookies and never uses the HTTP cache (%s)",
    async (method) => {
      expect(await optionsFor({ method })).toMatchObject({
        method,
        credentials: "include",
        cache: "no-store",
      });
    },
  );

  it("does not let a caller turn that off", async () => {
    expect(
      await optionsFor({ method: "GET", credentials: "omit", cache: "force-cache" }),
    ).toMatchObject({ credentials: "include", cache: "no-store" });
  });

  it("is what the generated functions use", async () => {
    expect(getGetHealthUrl()).toBe("/health");
    let sentBody: unknown;
    mockApi(
      http.patch("/api/v1/workspace", async ({ request }) => {
        sentBody = await request.json();
        return apiError(422, "validation_error", "Synthetic.", "timezone");
      }),
    );
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const error = await updateCurrentWorkspace({ timezone: "UTC" }).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 422, code: "validation_error", field: "timezone" });
    expect(sentBody).toEqual({ timezone: "UTC" });
    expect(fetchSpy.mock.calls[0]?.[1]).toMatchObject({
      credentials: "include",
      cache: "no-store",
    });
    const [request] = requestsTo("PATCH /api/v1/workspace");
    expect(request?.headers.get("Content-Type")).toBe("application/json");
    expect(request?.headers.get("Accept")).toBe("application/json");
  });
});

describe("CSRF header", () => {
  it.each([
    ["GET", null],
    ["POST", "synthetic-token"],
    ["PUT", "synthetic-token"],
    ["PATCH", "synthetic-token"],
    ["DELETE", "synthetic-token"],
  ])("for %s is %s", async (method, expected) => {
    document.cookie = "wi_csrf=synthetic-token; path=/";
    try {
      mockApi(http.all(THINGS, () => HttpResponse.json({})));
      await apiRequest("/things", { method });
      const [request] = requestsTo(`${method} ${THINGS}`);
      expect(request?.headers.get("X-CSRF-Token")).toBe(expected);
    } finally {
      document.cookie = "wi_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/";
    }
  });

  it("adds X-CSRF-Token from the wi_csrf cookie on unsafe methods only", async () => {
    document.cookie = "wi_csrf=csrf-synthetic%2Fvalue; path=/";
    try {
      mockThings();
      await api.post("/things", {});
      expect(sent("POST").headers.get("X-CSRF-Token")).toBe("csrf-synthetic/value");
      await api.get("/things");
      expect(sent("GET").headers.has("X-CSRF-Token")).toBe(false);
    } finally {
      document.cookie = "wi_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/";
    }
  });

  it("omits the header when no CSRF cookie exists", async () => {
    mockThings();
    await api.post("/things", { username: "u", password: "p" });
    expect(sent("POST").headers.has("X-CSRF-Token")).toBe(false);
  });
});

describe("toQueryString", () => {
  it("encodes query params, drops null/undefined and repeats lists", () => {
    expect(
      toQueryString({ start: "2026-01-01", account: undefined, q: "a&b", n: null, zero: 0 }),
    ).toBe("start=2026-01-01&q=a%26b&zero=0");
    expect(toQueryString({ form: ["10-K", "10-Q"], empty: [] })).toBe("form=10-K&form=10-Q");
    expect(toQueryString()).toBe("");
  });
});
