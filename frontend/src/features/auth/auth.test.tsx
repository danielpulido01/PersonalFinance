import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter } from "react-router";
import { afterEach, describe, expect, it } from "vitest";
import { App } from "../../App";
import { createQueryClient } from "../../api/queryClient";
import { routes } from "../../routes";
import { AUTHED, HEALTH, json, stubApi } from "../../test/fetchStub";

const SESSION = {
  username: "owner",
  workspace: {
    id: "00000000-0000-4000-8000-000000000001",
    name: "Synthetic household",
    home_currency: "USD",
    book_currency: "USD",
    timezone: "UTC",
  },
  idle_expires_at: "2026-12-25T12:30:00Z",
  absolute_expires_at: "2026-12-26T00:00:00Z",
};

function renderAt(path: string) {
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  render(<App router={router} queryClient={createQueryClient()} />);
  return router;
}

afterEach(() => {
  document.cookie = "wi_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/";
});

describe("auth guard", () => {
  it("redirects to first-run setup when no owner exists", async () => {
    stubApi({
      "GET /api/v1/auth/status": () => json({ setup_required: true, authenticated: false }),
    });
    const router = renderAt("/transactions");
    expect(
      await screen.findByRole("heading", { name: "Set up Wealth Intelligence" }),
    ).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/setup");
  });

  it("redirects to login without a session and never renders private pages", async () => {
    stubApi({
      "GET /api/v1/auth/status": () => json({ setup_required: false, authenticated: false }),
    });
    const router = renderAt("/investments");
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/login");
    expect(screen.queryByRole("navigation", { name: "Main" })).not.toBeInTheDocument();
  });
});

describe("login", () => {
  it("logs in and returns to the requested page", async () => {
    let authenticated = false;
    const fetchMock = stubApi({
      "GET /api/v1/auth/status": () => json({ setup_required: false, authenticated }),
      "POST /api/v1/auth/login": () => {
        authenticated = true;
        return json(SESSION);
      },
      "GET /api/v1/health": () => json(HEALTH),
    });
    const router = renderAt("/research");
    await userEvent.type(await screen.findByLabelText("Username"), "owner");
    await userEvent.type(screen.getByLabelText("Password"), "synthetic-passphrase");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Research" })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/research");
    const loginCall = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
    expect(JSON.parse(loginCall?.[1]?.body as string)).toEqual({
      username: "owner",
      password: "synthetic-passphrase",
    });
  });

  it("shows the server error for bad credentials", async () => {
    stubApi({
      "GET /api/v1/auth/status": () => json({ setup_required: false, authenticated: false }),
      "POST /api/v1/auth/login": () =>
        json(
          {
            code: "invalid_credentials",
            message: "The username or password is incorrect.",
            field: null,
            request_id: "r1",
          },
          401,
        ),
    });
    renderAt("/login");
    await userEvent.type(await screen.findByLabelText("Username"), "owner");
    await userEvent.type(screen.getByLabelText("Password"), "wrong");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The username or password is incorrect.",
    );
  });
});

describe("setup", () => {
  it("validates the password locally before calling the API", async () => {
    const fetchMock = stubApi({
      "GET /api/v1/auth/status": () => json({ setup_required: true, authenticated: false }),
    });
    renderAt("/setup");
    await userEvent.type(await screen.findByLabelText("Username"), "owner");
    await userEvent.type(screen.getByLabelText("Password"), "short");
    await userEvent.type(screen.getByLabelText("Confirm password"), "short");
    await userEvent.type(screen.getByLabelText("Workspace name"), "Synthetic");
    await userEvent.click(screen.getByRole("button", { name: "Create owner" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("at least 12 characters");
    expect(fetchMock.mock.calls.every(([, init]) => (init?.method ?? "GET") === "GET")).toBe(true);
  });

  it("creates the owner and enters the app", async () => {
    let done = false;
    const fetchMock = stubApi({
      "GET /api/v1/auth/status": () =>
        json(done ? AUTHED : { setup_required: true, authenticated: false }),
      "POST /api/v1/auth/setup": () => {
        done = true;
        return json(SESSION, 201);
      },
      "GET /api/v1/health": () => json(HEALTH),
    });
    renderAt("/setup");
    await userEvent.type(await screen.findByLabelText("Username"), "owner");
    await userEvent.type(screen.getByLabelText("Password"), "synthetic-passphrase");
    await userEvent.type(screen.getByLabelText("Confirm password"), "synthetic-passphrase");
    await userEvent.type(screen.getByLabelText("Workspace name"), "Synthetic household");
    await userEvent.selectOptions(screen.getByLabelText("Home currency"), "CRC");
    await userEvent.click(screen.getByRole("button", { name: "Create owner" }));
    expect(await screen.findByRole("navigation", { name: "Main" })).toBeInTheDocument();
    const setupCall = fetchMock.mock.calls.find(([url]) => (url as string).endsWith("/auth/setup"));
    expect(JSON.parse(setupCall?.[1]?.body as string)).toMatchObject({
      username: "owner",
      workspace_name: "Synthetic household",
      home_currency: "CRC",
    });
  });
});

describe("logout", () => {
  it("sends the CSRF header and returns to login", async () => {
    document.cookie = "wi_csrf=csrf-synthetic-token; path=/";
    let authenticated = true;
    const fetchMock = stubApi({
      "GET /api/v1/auth/status": () => json({ setup_required: false, authenticated }),
      "GET /api/v1/health": () => json(HEALTH),
      "POST /api/v1/auth/logout": () => {
        authenticated = false;
        return new Response(null, { status: 204 });
      },
    });
    const router = renderAt("/");
    await userEvent.click(await screen.findByRole("button", { name: "Log out" }));
    await waitFor(() => {
      expect(router.state.location.pathname).toBe("/login");
    });
    const logoutCall = fetchMock.mock.calls.find(([url]) =>
      (url as string).endsWith("/auth/logout"),
    );
    expect(logoutCall?.[1]?.headers).toMatchObject({ "X-CSRF-Token": "csrf-synthetic-token" });
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
  });
});
