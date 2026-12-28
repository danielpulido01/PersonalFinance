import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { routes } from "./routes";
import { WORKSPACE } from "./test/fixtures";
import { AUTHED, json, stubApi } from "./test/fetchStub";
import "./test/pages";
import { createTestQueryClient } from "./test/queryClient";

vi.mock("./features/research/ResearchPage", () => ({
  ResearchPage: () => {
    throw new Error("Synthetic render error");
  },
}));
vi.mock("./features/auth/LoginPage", () => ({
  LoginPage: () => {
    throw new Error("Synthetic render error");
  },
}));

function renderAt(path: string) {
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  render(<App router={router} queryClient={createTestQueryClient()} />);
}

describe("a page that throws", () => {
  beforeEach(() => {
    // React and the router report the error there too.
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    stubApi({
      "GET /api/v1/auth/status": () => json(AUTHED),
      "GET /api/v1/workspace": () => json(WORKSPACE),
      "GET /api/v1/categories": () => json([]),
      "GET /api/v1/accounts": () => json([]),
      "GET /api/v1/transactions/review": () => json({ items: [], next_cursor: null }),
    });
  });

  it("leaves the navigation usable, and another page clears the error", async () => {
    renderAt("/research");
    expect(await screen.findByRole("alert")).toHaveTextContent("Something went wrong");
    expect(screen.getByRole("button", { name: "Reload page" })).toBeInTheDocument();
    expect(screen.queryByText(/Synthetic render error/)).not.toBeInTheDocument();

    const nav = screen.getByRole("navigation", { name: "Main" });
    await userEvent.click(within(nav).getByRole("link", { name: "Transactions" }));
    expect(
      await screen.findByRole("heading", { level: 1, name: "Transactions" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Something went wrong")).not.toBeInTheDocument();
  });

  it("shows the app's own error page outside the layout too", async () => {
    renderAt("/login");
    expect(await screen.findByRole("alert")).toHaveTextContent("Something went wrong");
    expect(screen.getByRole("button", { name: "Reload page" })).toBeInTheDocument();
  });
});
