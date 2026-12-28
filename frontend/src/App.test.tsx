import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter } from "react-router";
import { describe, expect, it } from "vitest";
import { App } from "./App";
import { NAV_ITEMS } from "./components/nav";
import { routes } from "./routes";
import { AUTHED, HEALTH, json, stubApi } from "./test/fetchStub";
import "./test/pages";
import { createTestQueryClient } from "./test/queryClient";

function renderAt(path: string) {
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  render(<App router={router} queryClient={createTestQueryClient()} />);
  return router;
}

function stubAuthed() {
  return stubApi({
    "GET /api/v1/auth/status": () => json(AUTHED),
    "GET /api/v1/health": () => json(HEALTH),
  });
}

describe("App shell", () => {
  it("renders every nav item", async () => {
    stubAuthed();
    renderAt("/");
    const nav = await screen.findByRole("navigation", { name: "Main" });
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
    stubAuthed();
    renderAt("/");
    expect(await screen.findByText("API ok (v0.1.0)")).toBeInTheDocument();
  });

  it("navigates between pages", async () => {
    stubAuthed();
    renderAt("/");
    await userEvent.click(await screen.findByRole("link", { name: "Research" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Research" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("link", { name: "Settings" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Settings" })).toBeInTheDocument();
  });

  it("keeps the report currency in nav links (URL only)", async () => {
    stubAuthed();
    renderAt("/research?currency=CRC");
    const link = await screen.findByRole("link", { name: "Overview" });
    expect(link).toHaveAttribute("href", "/?currency=CRC");
    expect(screen.getByRole("button", { name: "CRC" })).toHaveAttribute("aria-pressed", "true");
  });

  it("renders a not-found page for unknown routes", async () => {
    stubAuthed();
    renderAt("/nope");
    expect(await screen.findByRole("heading", { level: 1, name: "Not found" })).toBeInTheDocument();
  });
});
