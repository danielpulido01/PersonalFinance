/** "UTC" is a valid choice that browsers leave out of their list. */
const UTC = "UTC";

/** For `errorText`: the server refused the zone, because its list of names is older or different. */
export const TIME_ZONE_ERROR = {
  timezone: "The server does not know this time zone. Choose another one.",
};

/** The IANA names the browser knows, plus UTC and `current`: the server's list can be newer. */
export function timeZoneNames(current: string): string[] {
  return [...new Set([current, UTC, ...Intl.supportedValuesOf("timeZone")])].sort();
}

/** The zone of this browser, or UTC when it does not report one that can be chosen. */
export function browserTimeZone(): string {
  const { timeZone } = new Intl.DateTimeFormat().resolvedOptions();
  return Intl.supportedValuesOf("timeZone").includes(timeZone) ? timeZone : UTC;
}
