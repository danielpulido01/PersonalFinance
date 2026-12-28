import { QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import type { ReactNode } from "react";
import { createMemoryRouter, RouterProvider } from "react-router";
import { createTestQueryClient } from "./queryClient";

/**
 * Render one page or component at the address `at`, without the app around it. Returns the router.
 * To render the whole app, use `renderApp`.
 */
export function renderRoute(element: ReactNode, at = "/", queryClient = createTestQueryClient()) {
  const { pathname } = new URL(at, "http://localhost");
  const router = createMemoryRouter([{ path: pathname, element }], { initialEntries: [at] });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}
