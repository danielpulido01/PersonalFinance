import { describe, expect, it } from "vitest";
import { calendarDay, formatInstant, isoDate } from "./dates";

describe("formatInstant", () => {
  it("uses the clock of the zone, also across midnight and daylight saving time", () => {
    expect(formatInstant("2026-04-01T02:15:00Z", "America/Costa_Rica")).toBe("2026-03-31 20:15");
    expect(formatInstant("2026-04-01T06:00:00Z", "America/Costa_Rica")).toBe("2026-04-01 00:00");
    expect(formatInstant("2026-01-15T12:00:00Z", "America/New_York")).toBe("2026-01-15 07:00");
    expect(formatInstant("2026-07-15T12:00:00Z", "America/New_York")).toBe("2026-07-15 08:00");
    expect(formatInstant("2026-04-01T02:15:00.123456+00:00", "UTC")).toBe("2026-04-01 02:15");
  });

  it("can show the date only", () => {
    expect(formatInstant("2026-04-01T02:15:00Z", "America/Costa_Rica", { dateOnly: true })).toBe(
      "2026-03-31",
    );
  });

  it("says that it is UTC when the zone is not known", () => {
    expect(formatInstant("2026-04-01T02:15:00Z", null)).toBe("2026-04-01 02:15 UTC");
    expect(formatInstant("2026-04-01T02:15:00Z", "Synthetic/Nowhere", { dateOnly: true })).toBe(
      "2026-04-01 UTC",
    );
  });

  it("returns text that is not a timestamp unchanged", () => {
    expect(formatInstant("soon", "UTC")).toBe("soon");
  });
});

describe("calendarDay", () => {
  const moment = new Date("2026-04-01T10:30:00Z");

  it("is the day on the calendar of the zone", () => {
    expect(isoDate(calendarDay(moment, "Pacific/Kiritimati"))).toBe("2026-04-02");
    expect(isoDate(calendarDay(moment, "UTC"))).toBe("2026-04-01");
    expect(isoDate(calendarDay(moment, "Pacific/Pago_Pago"))).toBe("2026-03-31");
  });

  it("is the browser's day when the zone is not known", () => {
    expect(isoDate(calendarDay(moment, null))).toBe(isoDate(moment));
    expect(isoDate(calendarDay(moment, "Synthetic/Nowhere"))).toBe(isoDate(moment));
  });
});
