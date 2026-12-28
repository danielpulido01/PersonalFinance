import { useQuery } from "@tanstack/react-query";
import { workspaceQuery } from "../../api/queries/workspace";
import { formatInstant } from "../format/dates";

/**
 * A moment (an API timestamp) in the workspace's time zone; the tooltip has the time and the zone.
 * Calendar dates such as a booking date are not moments: show those as they are.
 */
export function Instant({ value, dateOnly = false }: { value: string; dateOnly?: boolean }) {
  const timeZone = useQuery(workspaceQuery()).data?.timezone ?? null;
  return (
    <time
      dateTime={value}
      title={`${formatInstant(value, timeZone)}${timeZone ? ` (${timeZone})` : ""}`}
    >
      {formatInstant(value, timeZone, { dateOnly })}
    </time>
  );
}
