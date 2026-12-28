import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw/http";
import { beforeEach, describe, expect, it } from "vitest";
import { NAV_ITEMS } from "./components/nav";
import { APP_HANDLERS } from "./test/handlers";
import { renderApp } from "./test/renderApp";
import { apiError, mockApi } from "./test/server";

const PAGE_DATA = [
  "/api/v1/accounts",
  "/api/v1/finance/cash-flow",
  "/api/v1/finance/net-worth",
  "/api/v1/import-profiles",
  "/api/v1/research/macro/:series",
  "/api/v1/research/watchlist",
  "/api/v1/settings",
];

describe("App shell", () => {
  beforeEach(() => {
    mockApi(
      ...APP_HANDLERS,
      // The shell must work whatever happens to the data of its pages.
      ...PAGE_DATA.map((path) => http.get(path, () => apiError(503, "unavailable"))),
    );
  });

  it("renders every nav item", async () => {
    renderApp("/");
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
    renderApp("/");
    expect(await screen.findByText("API ok (v0.1.0)")).toBeInTheDocument();
  });

  it("navigates between pages", async () => {
    renderApp("/");
    await userEvent.click(await screen.findByRole("link", { name: "Research" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Research" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("link", { name: "Settings" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Settings" })).toBeInTheDocument();
  });

  it("keeps the report currency in nav links (URL only)", async () => {
    renderApp("/research?currency=CRC");
    const link = await screen.findByRole("link", { name: "Overview" });
    expect(link).toHaveAttribute("href", "/?currency=CRC");
    expect(screen.getByRole("button", { name: "CRC" })).toHaveAttribute("aria-pressed", "true");
  });

  it("renders a not-found page for unknown routes", async () => {
    renderApp("/nope");
    expect(await screen.findByRole("heading", { level: 1, name: "Not found" })).toBeInTheDocument();
  });
});
