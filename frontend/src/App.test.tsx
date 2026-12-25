import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { createQueryClient } from "./api/queryClient";
import { NAV_ITEMS } from "./components/nav";
import { routes } from "./routes";

function renderAt(path: string) {
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  render(<App router={router} queryClient={createQueryClient()} />);
}

function stubHealth() {
  vi.stubGlobal(
    "fetch",
    vi.fn(() =>
      Promise.resolve(
        new Response(JSON.stringify({ status: "ok", version: "0.1.0" }), {
          headers: { "Content-Type": "application/json" },
        }),
      ),
    ),
  );
}

describe("App shell", () => {
  it("renders every nav item", () => {
    stubHealth();
    renderAt("/");
    const nav = screen.getByRole("navigation", { name: "Main" });
    for (const item of NAV_ITEMS) {
      expect(nav).toHaveTextContent(item.label);
    }
    expect(NAV_ITEMS.map((i) => i.label)).toEqual([
      "Overview",
      "Transactions",
      "Imports",
      "Investments",
      "Research",
      "Settings",
    ]);
  });

  it("shows API health on the overview", async () => {
    stubHealth();
    renderAt("/");
    expect(await screen.findByText("API ok (v0.1.0)")).toBeInTheDocument();
  });

  it("navigates between placeholder pages", async () => {
    stubHealth();
    renderAt("/");
    await userEvent.click(screen.getByRole("link", { name: "Research" }));
    expect(screen.getByRole("heading", { level: 1, name: "Research" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("link", { name: "Settings" }));
    expect(screen.getByRole("heading", { level: 1, name: "Settings" })).toBeInTheDocument();
  });

  it("renders a not-found page for unknown routes", () => {
    renderAt("/nope");
    expect(screen.getByRole("heading", { level: 1, name: "Not found" })).toBeInTheDocument();
  });
});
