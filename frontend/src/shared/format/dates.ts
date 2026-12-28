/** Local calendar date as ISO `YYYY-MM-DD` (no UTC shift). */
export function isoDate(d: Date): string {
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${d.getFullYear()}-${m}-${day}`;
}

const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

export function isIsoDate(value: string | null | undefined): value is string {
  if (!value || !ISO_DATE_RE.test(value)) return false;
  const [y, m, d] = value.split("-").map(Number) as [number, number, number];
  const dt = new Date(y, m - 1, d);
  return dt.getFullYear() === y && dt.getMonth() === m - 1 && dt.getDate() === d;
}

/**
 * A moment (an API timestamp) on the clock of an IANA time zone: "2026-03-31 20:15", or only its
 * date. Without a zone that the browser knows it is UTC and says so. Not for calendar dates such as
 * a booking date: they belong to no time zone and are shown as they are.
 */
export function formatInstant(
  iso: string,
  timeZone: string | null,
  { dateOnly = false }: { dateOnly?: boolean } = {},
): string {
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return iso;
  let format: Intl.DateTimeFormat;
  try {
    format = zoneFormat(timeZone ?? "UTC");
  } catch {
    // Zone names are checked by the server, whose list can be newer than the browser's.
    return formatInstant(iso, null, { dateOnly });
  }
  const parts = Object.fromEntries(format.formatToParts(moment).map((p) => [p.type, p.value]));
  const date = `${parts.year}-${parts.month}-${parts.day}`;
  const text = dateOnly ? date : `${date} ${parts.hour}:${parts.minute}`;
  return timeZone === null ? `${text} UTC` : text;
}

/**
 * The calendar day of a moment in a time zone, as a Date with that day in its local fields (the
 * form `isoDate` reads). Without a zone that the browser knows it is the browser's own day.
 */
export function calendarDay(moment: Date, timeZone: string | null): Date {
  if (timeZone === null) return moment;
  let format: Intl.DateTimeFormat;
  try {
    format = zoneFormat(timeZone);
  } catch {
    return moment;
  }
  const parts = Object.fromEntries(format.formatToParts(moment).map((p) => [p.type, p.value]));
  return new Date(Number(parts.year), Number(parts.month) - 1, Number(parts.day));
}

function zoneFormat(timeZone: string): Intl.DateTimeFormat {
  return new Intl.DateTimeFormat("en-US", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
}
