import type { ErrorResponse } from "./generated/api.schemas";

/** Error body returned by every failing API call: {code, message, field, request_id}. */
export type ApiErrorBody = ErrorResponse;

export const API_BASE = "/api/v1";

/** Cookie set by the API at login (readable on purpose) and echoed on unsafe requests. */
export const CSRF_COOKIE = "wi_csrf";
export const CSRF_HEADER = "X-CSRF-Token";
const UNSAFE_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

export function readCookie(name: string): string | null {
  if (typeof document === "undefined") return null;
  for (const part of document.cookie.split(";")) {
    const [key, ...rest] = part.trim().split("=");
    if (key === name) return decodeURIComponent(rest.join("="));
  }
  return null;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly field: string | null;
  readonly requestId: string | null;

  constructor(status: number, body: ApiErrorBody) {
    super(body.message);
    this.name = "ApiError";
    this.status = status;
    this.code = body.code;
    this.field = body.field ?? null;
    this.requestId = body.request_id ?? null;
  }
}

/**
 * The error type of the generated query options. Any `Error`, as everywhere in React Query: check
 * for {@link ApiError} before using its code.
 */
// eslint-disable-next-line @typescript-eslint/no-unused-vars -- Orval passes the body type.
export type ErrorType<_Body> = Error;

export type QueryValue = string | number | boolean | null | undefined;

export interface RequestOptions {
  method?: "GET" | "POST" | "DELETE";
  /** Serialized as JSON (decimal amounts must already be strings); FormData is sent as multipart. */
  body?: unknown;
  query?: Record<string, QueryValue>;
  headers?: Record<string, string>;
  signal?: AbortSignal;
}

function isErrorBody(value: unknown): value is ApiErrorBody {
  if (typeof value !== "object" || value === null) return false;
  const record = value as Record<string, unknown>;
  return typeof record.code === "string" && typeof record.message === "string";
}

/** The query string without "?". Leaves out null and undefined, and repeats the key of a list. */
export function toQueryString(query: Record<string, QueryValue | string[]> = {}): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    for (const item of Array.isArray(value) ? value : [value]) {
      if (item !== undefined && item !== null) params.append(key, String(item));
    }
  }
  return params.toString();
}

/**
 * The one way to the Wealth Intelligence API; the generated functions call it too (see
 * `orval.config.ts`). `path` is relative to {@link API_BASE}.
 *
 * - Always sends cookies (`credentials: "include"`) for the server-side session.
 * - Unsafe methods carry the CSRF token (`X-CSRF-Token`, from the `wi_csrf` cookie).
 * - JSON out; decimals are left as the strings the API sent (plain JSON.parse never turns a
 *   quoted value into a number).
 * - Failures throw {@link ApiError} carrying the server's sanitized error shape.
 */
export async function apiRequest<T>(path: string, init: RequestInit): Promise<T> {
  const headers = new Headers(init.headers);
  if (!headers.has("Accept")) headers.set("Accept", "application/json");
  const csrf = UNSAFE_METHODS.has(init.method ?? "GET") ? readCookie(CSRF_COOKIE) : null;
  if (csrf) headers.set(CSRF_HEADER, csrf);

  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...init,
      headers,
      credentials: "include",
      cache: "no-store",
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new ApiError(0, {
      code: "network_error",
      message: "The API could not be reached.",
      field: null,
      request_id: null,
    });
  }

  const text = await response.text();
  let parsed: unknown = undefined;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = undefined;
    }
  }

  if (!response.ok) {
    if (isErrorBody(parsed)) throw new ApiError(response.status, parsed);
    throw new ApiError(response.status, {
      code: "http_error",
      message: `Request failed with status ${response.status}.`,
      field: null,
      request_id: response.headers.get("X-Request-ID"),
    });
  }
  if (text && parsed === undefined) {
    throw new ApiError(response.status, {
      code: "invalid_response",
      message: "The API returned a response that is not valid JSON.",
      field: null,
      request_id: response.headers.get("X-Request-ID"),
    });
  }
  return parsed as T;
}

/** {@link apiRequest} for the features whose client is not generated yet. */
export function apiFetch<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { method = "GET", body, query, headers, signal } = options;
  // The browser sets the multipart Content-Type (with its boundary) for FormData bodies.
  const isForm = body instanceof FormData;
  const init: RequestInit = {
    method,
    headers: {
      ...(body !== undefined && !isForm ? { "Content-Type": "application/json" } : {}),
      ...headers,
    },
  };
  if (body !== undefined) init.body = isForm ? body : JSON.stringify(body);
  if (signal) init.signal = signal;
  const qs = toQueryString(query);
  return apiRequest<T>(qs ? `${path}?${qs}` : path, init);
}

export const api = {
  get: <T>(path: string, options?: Omit<RequestOptions, "method" | "body">) =>
    apiFetch<T>(path, { ...options, method: "GET" }),
  post: <T>(path: string, body?: unknown, options?: Omit<RequestOptions, "method" | "body">) =>
    apiFetch<T>(path, { ...options, method: "POST", body }),
};
