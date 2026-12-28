import { Suspense } from "react";
import { Outlet } from "react-router";
import { Skeleton } from "../shared/ui/Skeleton";

/** The current page, or a skeleton while its code is downloaded. */
export function PageOutlet() {
  return (
    <Suspense fallback={<Skeleton label="Loading page" />}>
      <Outlet />
    </Suspense>
  );
}
