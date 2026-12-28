/** What a section can show about the data it needs. */
export type AsyncState<T> =
  | { status: "pending" }
  /** Nothing was requested: the user has to correct something first. */
  | { status: "blocked"; message: string }
  | { status: "error"; error: unknown }
  /** `refreshError` is set when the data is on screen but could not be refreshed. */
  | { status: "ready"; data: T; refreshError: unknown };

interface QueryLike<T> {
  data: T | undefined;
  error: unknown;
  isError: boolean;
}

/**
 * The state of a query. Data that was loaded once stays, also when a later refresh fails. A query
 * that waits for something else (`enabled: false`) is pending; pass `blocked` when it is the user
 * who has to act.
 */
export function queryState<T>(query: QueryLike<T>, blocked: string | null = null): AsyncState<T> {
  if (blocked !== null) return { status: "blocked", message: blocked };
  if (query.data !== undefined) {
    return { status: "ready", data: query.data, refreshError: query.error };
  }
  return query.isError ? { status: "error", error: query.error } : { status: "pending" };
}
