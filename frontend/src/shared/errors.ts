import { ApiError } from "../api/client";

/** Input that a page refuses itself; its message is written for the user. */
export class InputError extends Error {
  override name = "InputError";
}

interface ErrorTextOptions {
  /** Shown when the error has no message for the user. */
  fallback?: string;
  /** Append the API's error code to its message. */
  showCode?: boolean;
  /** The page's own text for some API error codes. */
  byCode?: Readonly<Record<string, string>>;
}

/** What to tell the user about a failed request or refused input. */
export function errorText(
  error: unknown,
  { fallback = "Something went wrong.", showCode = false, byCode = {} }: ErrorTextOptions = {},
): string {
  if (error instanceof ApiError) {
    return byCode[error.code] ?? (showCode ? `${error.message} (${error.code})` : error.message);
  }
  return error instanceof InputError ? error.message : fallback;
}

export function errorCode(error: unknown): string | null {
  return error instanceof ApiError ? error.code : null;
}
