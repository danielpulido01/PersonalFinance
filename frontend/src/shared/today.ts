import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { workspaceQuery } from "../api/queries/workspace";
import { calendarDay } from "./format/dates";

/**
 * Today on the workspace's calendar, like the API's own "today". Until the workspace is known, and
 * if it cannot be loaded, it is the browser's day. It does not change while the page stays open.
 */
export function useToday(): Date {
  const timeZone = useQuery(workspaceQuery()).data?.timezone ?? null;
  const [now] = useState(() => new Date());
  return useMemo(() => calendarDay(now, timeZone), [now, timeZone]);
}
