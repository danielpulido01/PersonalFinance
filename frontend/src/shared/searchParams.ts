import { useCallback, useEffect, useRef } from "react";
import { useSearchParams, type NavigateOptions } from "react-router";

/**
 * Change some URL search parameters and keep the others; `null` removes one. The change applies to
 * the parameters at the time of the call, so a request that finishes later does not undo what the
 * user changed meanwhile.
 */
export function usePatchSearchParams() {
  const [, setParams] = useSearchParams();
  const latest = useRef(setParams);
  useEffect(() => {
    latest.current = setParams;
  }, [setParams]);
  return useCallback(
    (patch: Readonly<Record<string, string | null>>, options?: NavigateOptions) => {
      latest.current((prev) => {
        for (const [name, value] of Object.entries(patch)) {
          if (value === null) prev.delete(name);
          else prev.set(name, value);
        }
        return prev;
      }, options);
    },
    [],
  );
}
