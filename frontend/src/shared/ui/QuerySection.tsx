import { useId, type ReactNode } from "react";
import type { AsyncState } from "../asyncState";
import { errorText, type ErrorTextOptions } from "../errors";
import { Skeleton } from "./Skeleton";

function QueryError({
  error,
  prefix,
  options,
  children,
}: {
  error: unknown;
  prefix: string | undefined;
  options: ErrorTextOptions | undefined;
  children?: ReactNode;
}) {
  return (
    <p role="alert" className="error">
      {prefix ? `${prefix}: ` : ""}
      {errorText(error, options)}
      {children}
    </p>
  );
}

/**
 * Loading, error or content. When a refresh fails, the content stays and an alert says that it is
 * the last data loaded.
 */
export function QueryContent<T>({
  state,
  loading,
  errorPrefix,
  errorOptions,
  children,
}: {
  state: AsyncState<T>;
  loading: ReactNode;
  /** What failed, for example "Holdings could not be loaded". */
  errorPrefix?: string;
  errorOptions?: ErrorTextOptions;
  children: (data: T) => ReactNode;
}) {
  switch (state.status) {
    case "pending":
      return loading;
    case "blocked":
      return <p className="muted">{state.message}</p>;
    case "error":
      return <QueryError error={state.error} prefix={errorPrefix} options={errorOptions} />;
    case "ready":
      return (
        <>
          {state.refreshError ? (
            <QueryError error={state.refreshError} prefix={errorPrefix} options={errorOptions}>
              {" "}
              The last data loaded is still shown.
            </QueryError>
          ) : null}
          {children(state.data)}
        </>
      );
  }
}

/** A report card: heading, then a skeleton, an error or the content. */
export function QuerySection<T>({
  title,
  className,
  dataStatus,
  state,
  loadingLabel,
  loadingLines = 3,
  errorPrefix,
  children,
}: {
  title: ReactNode;
  className: string;
  dataStatus?: string | undefined;
  state: AsyncState<T>;
  loadingLabel: string;
  loadingLines?: number;
  errorPrefix: string;
  children: (data: T) => ReactNode;
}) {
  const titleId = useId();
  return (
    <section className={className} aria-labelledby={titleId} data-status={dataStatus}>
      <h2 id={titleId}>{title}</h2>
      <QueryContent
        state={state}
        loading={<Skeleton label={loadingLabel} lines={loadingLines} />}
        errorPrefix={errorPrefix}
      >
        {children}
      </QueryContent>
    </section>
  );
}
