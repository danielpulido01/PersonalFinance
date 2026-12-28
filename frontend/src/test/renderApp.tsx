import { render } from "@testing-library/react";
import { createMemoryRouter } from "react-router";
import { App } from "../App";
import { routes } from "../routes";
import "./pages";
import { createTestQueryClient } from "./queryClient";

/** Render the whole app at the address `at`. Returns the router. */
export function renderApp(at: string, queryClient = createTestQueryClient()) {
  const router = createMemoryRouter(routes, { initialEntries: [at] });
  render(<App router={router} queryClient={queryClient} />);
  return router;
}
