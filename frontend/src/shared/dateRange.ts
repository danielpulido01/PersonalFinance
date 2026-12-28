import { useSearchParams } from "react-router";
import { isIsoDate } from "./format/dates";
import { usePatchSearchParams } from "./searchParams";

export interface DateRange {
  start: string;
  end: string;
}

export interface RangePreset {
  label: string;
  range: DateRange;
}

/**
 * The date range in the URL (`?start=&end=`). A missing or malformed date uses the fallback's.
 * Each page says which ranges are valid, because some include the start date and some do not.
 */
export function useDateRangeParams({
  fallback,
  isValid,
}: {
  fallback: DateRange;
  isValid: (range: DateRange) => boolean;
}): { range: DateRange; valid: boolean; setRange: (next: DateRange) => void } {
  const [params] = useSearchParams();
  const patchParams = usePatchSearchParams();
  const start = params.get("start");
  const end = params.get("end");
  const range = {
    start: isIsoDate(start) ? start : fallback.start,
    end: isIsoDate(end) ? end : fallback.end,
  };
  return {
    range,
    valid: isValid(range),
    setRange: (next) => {
      patchParams({ start: next.start, end: next.end }, { replace: true });
    },
  };
}
