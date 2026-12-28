import { ApiError } from "../api/client";

export interface ErrorTextOptions {
  /** Shown when the error has no message for the user. */
  fallback?: string;
  /** Append the API's error code to its message. */
  showCode?: boolean;
  /** The page's own text for some API error codes. */
  byCode?: Readonly<Record<string, string>>;
  /** The page's own text for a request that failed because of one field. */
  byField?: Readonly<Record<string, string>>;
}

/** What to tell the user about a failed request. */
export function errorText(
  error: unknown,
  {
    fallback = "Something went wrong.",
    showCode = false,
    byCode = {},
    byField = {},
  }: ErrorTextOptions = {},
): string {
  if (error instanceof ApiError) {
    const fieldText = error.field === null ? undefined : byField[error.field];
    return (
      fieldText ??
      byCode[error.code] ??
      (showCode ? `${error.message} (${error.code})` : error.message)
    );
  }
  return fallback;
}

export function errorCode(error: unknown): string | null {
  return error instanceof ApiError ? error.code : null;
}
