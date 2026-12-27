import { describe, expect, it, vi } from "vitest";
import { ApiError, apiFetch, api, buildUrl } from "./client";

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

function stubFetch(response: Response | Promise<Response>) {
  const fetchMock = vi.fn(() => Promise.resolve(response));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

describe("apiFetch", () => {
  it("sends credentials and JSON headers to /api/v1", async () => {
    const fetchMock = stubFetch(jsonResponse({ ok: true }));
    await api.post("/things", { amount: "10.50" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/api/v1/things");
    expect(init.credentials).toBe("include");
    expect(init.method).toBe("POST");
    expect(init.body).toBe('{"amount":"10.50"}');
    expect(init.headers).toMatchObject({
      Accept: "application/json",
      "Content-Type": "application/json",
    });
  });

  it("sends FormData as multipart without forcing a JSON content type", async () => {
    const fetchMock = stubFetch(jsonResponse({ ok: true }));
    const form = new FormData();
    form.append("account_id", "synthetic");
    await api.post("/imports", form);
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(init.body).toBe(form);
    expect(init.headers).not.toHaveProperty("Content-Type");
  });

  it("keeps decimal strings as strings", async () => {
    stubFetch(jsonResponse({ amount: "12345678901234.12345678", qty: "0.000000000001" }));
    const data = await apiFetch<{ amount: string; qty: string }>("/x");
    expect(data.amount).toBe("12345678901234.12345678");
    expect(typeof data.qty).toBe("string");
  });

  it("throws ApiError with the server error shape", async () => {
    stubFetch(
      jsonResponse(
        {
          code: "validation_error",
          message: "The request failed validation.",
          field: "limit",
          request_id: "req-1234",
        },
        422,
      ),
    );
    const error = await apiFetch("/x").catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    const apiError = error as ApiError;
    expect(apiError.status).toBe(422);
    expect(apiError.code).toBe("validation_error");
    expect(apiError.field).toBe("limit");
    expect(apiError.requestId).toBe("req-1234");
  });

  it("maps non-JSON errors to http_error with the request id header", async () => {
    stubFetch(
      new Response("<html>bad gateway</html>", {
        status: 502,
        headers: { "X-Request-ID": "req-5678" },
      }),
    );
    const error = (await apiFetch("/x").catch((e: unknown) => e)) as ApiError;
    expect(error.code).toBe("http_error");
    expect(error.status).toBe(502);
    expect(error.requestId).toBe("req-5678");
  });

  it("maps fetch rejection to network_error", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.reject(new TypeError("Failed to fetch"))),
    );
    const error = (await apiFetch("/x").catch((e: unknown) => e)) as ApiError;
    expect(error).toBeInstanceOf(ApiError);
    expect(error.code).toBe("network_error");
    expect(error.status).toBe(0);
  });

  it("returns undefined for empty 204 responses", async () => {
    stubFetch(new Response(null, { status: 204 }));
    await expect(apiFetch("/x", { method: "DELETE" })).resolves.toBeUndefined();
  });
});

describe("CSRF header", () => {
  it("adds X-CSRF-Token from the wi_csrf cookie on unsafe methods only", async () => {
    document.cookie = "wi_csrf=csrf-synthetic%2Fvalue; path=/";
    try {
      const fetchMock = stubFetch(jsonResponse({ ok: true }));
      await api.post("/things", {});
      const [, postInit] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
      expect(postInit.headers).toMatchObject({ "X-CSRF-Token": "csrf-synthetic/value" });

      const getMock = stubFetch(jsonResponse({ ok: true }));
      await api.get("/things");
      const [, getInit] = getMock.mock.calls[0] as unknown as [string, RequestInit];
      expect(getInit.headers).not.toHaveProperty("X-CSRF-Token");
    } finally {
      document.cookie = "wi_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/";
    }
  });

  it("omits the header when no CSRF cookie exists", async () => {
    const fetchMock = stubFetch(jsonResponse({ ok: true }));
    await api.post("/auth/login", { username: "u", password: "p" });
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(init.headers).not.toHaveProperty("X-CSRF-Token");
  });
});

describe("buildUrl", () => {
  it("encodes query params and drops null/undefined", () => {
    expect(buildUrl("/tx", { start: "2026-01-01", account: undefined, q: "a&b", n: null })).toBe(
      "/api/v1/tx?start=2026-01-01&q=a%26b",
    );
  });
});
