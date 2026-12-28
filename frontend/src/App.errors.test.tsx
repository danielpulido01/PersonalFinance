import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw/http";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { APP_HANDLERS } from "./test/handlers";
import { renderApp } from "./test/renderApp";
import { mockApi } from "./test/server";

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

describe("a page that throws", () => {
  beforeEach(() => {
    // React and the router report the error there too.
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    mockApi(
      ...APP_HANDLERS,
      http.get("/api/v1/categories", () => HttpResponse.json([])),
      http.get("/api/v1/accounts", () => HttpResponse.json([])),
      http.get("/api/v1/transactions/review", () =>
        HttpResponse.json({ items: [], next_cursor: null }),
      ),
    );
  });

  it("leaves the navigation usable, and another page clears the error", async () => {
    renderApp("/research");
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
    renderApp("/login");
    expect(await screen.findByRole("alert")).toHaveTextContent("Something went wrong");
    expect(screen.getByRole("button", { name: "Reload page" })).toBeInTheDocument();
  });
});
