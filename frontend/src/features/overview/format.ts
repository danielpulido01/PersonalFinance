import type { DateRange } from "../../shared/dateRange";
import { isoDate } from "../../shared/format/dates";

/** Default trend range: the first day of the month 11 months back through today (12 months). */
export function defaultRange(today: Date): DateRange {
  const start = new Date(today.getFullYear(), today.getMonth() - 11, 1);
  return { start: isoDate(start), end: isoDate(today) };
}

/** Every `YYYY-MM` from the month of `start` through the month of `end` (inclusive). */
export function monthsBetween(start: string, end: string): string[] {
  const out: string[] = [];
  let y = Number(start.slice(0, 4));
  let m = Number(start.slice(5, 7));
  const endY = Number(end.slice(0, 4));
  const endM = Number(end.slice(5, 7));
  while (y < endY || (y === endY && m <= endM)) {
    out.push(`${y}-${String(m).padStart(2, "0")}`);
    m += 1;
    if (m > 12) {
      m = 1;
      y += 1;
    }
    if (out.length > 240) break;
  }
  return out;
}
