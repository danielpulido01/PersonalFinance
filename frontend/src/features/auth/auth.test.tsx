import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../../App";
import { routes } from "../../routes";
import { AUTHED, HEALTH, json, stubApi } from "../../test/fetchStub";
import "../../test/pages";
import { createTestQueryClient } from "../../test/queryClient";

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
  render(<App router={router} queryClient={createTestQueryClient()} />);
  return router;
}

afterEach(() => {
  vi.restoreAllMocks();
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
  it("returns to the full address that was asked for", async () => {
    let authenticated = false;
    stubApi({
      "GET /api/v1/auth/status": () => json({ setup_required: false, authenticated }),
      "POST /api/v1/auth/login": () => {
        authenticated = true;
        return json(SESSION);
      },
    });
    const router = renderAt("/investments?start=2026-01-01&end=2026-03-31&currency=CRC#main");
    await userEvent.type(await screen.findByLabelText("Username"), "owner");
    await userEvent.type(screen.getByLabelText("Password"), "synthetic-passphrase");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(
      await screen.findByRole("heading", { level: 1, name: "Investments" }),
    ).toBeInTheDocument();
    expect(router.state.location).toMatchObject({
      pathname: "/investments",
      search: "?start=2026-01-01&end=2026-03-31&currency=CRC",
      hash: "#main",
    });
  });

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

  it("has its own text for too many attempts", async () => {
    stubApi({
      "GET /api/v1/auth/status": () => json({ setup_required: false, authenticated: false }),
      "POST /api/v1/auth/login": () =>
        json(
          {
            code: "rate_limited",
            message: "Synthetic server text.",
            field: null,
            request_id: null,
          },
          429,
        ),
    });
    renderAt("/login");
    await userEvent.type(await screen.findByLabelText("Username"), "owner");
    await userEvent.type(screen.getByLabelText("Password"), "synthetic-passphrase");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /^Too many attempts. Wait a few minutes and retry.$/,
    );
  });
});

function setBrowserTimeZone(timeZone: string) {
  const options = new Intl.DateTimeFormat().resolvedOptions();
  vi.spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions").mockReturnValue({
    ...options,
    timeZone,
  });
}

async function submitSetup() {
  await userEvent.type(await screen.findByLabelText("Username"), "owner");
  await userEvent.type(screen.getByLabelText("Password"), "synthetic-passphrase");
  await userEvent.type(screen.getByLabelText("Confirm password"), "synthetic-passphrase");
  await userEvent.type(screen.getByLabelText("Workspace name"), "Synthetic household");
  await userEvent.click(screen.getByRole("button", { name: "Create owner" }));
}

describe("setup", () => {
  it("proposes the time zone of the browser and sends the one chosen", async () => {
    setBrowserTimeZone("America/Costa_Rica");
    let body: unknown;
    stubApi({
      "GET /api/v1/auth/status": () => json({ setup_required: true, authenticated: false }),
      "POST /api/v1/auth/setup": (init) => {
        body = JSON.parse(init.body as string);
        return json(
          {
            code: "validation_error",
            message: "The request failed validation.",
            field: "timezone",
            request_id: null,
          },
          422,
        );
      },
    });
    renderAt("/setup");
    const select = await screen.findByLabelText("Time zone");
    expect(select).toHaveValue("America/Costa_Rica");
    await submitSetup();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The server does not know this time zone. Choose another one.",
    );
    expect(body).toMatchObject({ timezone: "America/Costa_Rica" });

    await userEvent.selectOptions(select, "UTC");
    await userEvent.click(screen.getByRole("button", { name: "Create owner" }));
    await waitFor(() => {
      expect(body).toMatchObject({ timezone: "UTC" });
    });
  });

  it("proposes UTC when the browser does not know its time zone", async () => {
    setBrowserTimeZone("Etc/Unknown");
    stubApi({
      "GET /api/v1/auth/status": () => json({ setup_required: true, authenticated: false }),
    });
    renderAt("/setup");
    expect(await screen.findByLabelText("Time zone")).toHaveValue("UTC");
  });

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

describe("expired session", () => {
  const expired = () =>
    json(
      {
        code: "unauthorized",
        message: "Authentication is required.",
        field: null,
        request_id: null,
      },
      401,
    );
  const REVIEW_PAGE = { items: [], next_cursor: null };

  function stubExpiring() {
    let authenticated = true;
    const guarded = (body: unknown) => () => (authenticated ? json(body) : expired());
    const fetchMock = stubApi({
      "GET /api/v1/auth/status": () => json({ setup_required: false, authenticated }),
      "GET /api/v1/workspace": guarded(SESSION.workspace),
      "GET /api/v1/transactions/review": guarded(REVIEW_PAGE),
      "GET /api/v1/categories": guarded([]),
      "GET /api/v1/accounts": guarded([]),
      "GET /api/v1/research/watchlist": guarded([]),
      "GET /api/v1/research/macro/CPIAUCSL": expired,
      "GET /api/v1/research/macro/FEDFUNDS": expired,
      "GET /api/v1/research/macro/DGS10": expired,
      "POST /api/v1/transactions/review/apply-suggestions": guarded({ applied: [], skipped: 0 }),
    });
    const statusChecks = () =>
      fetchMock.mock.calls.filter(([url]) => (url as string).endsWith("/auth/status")).length;
    return {
      statusChecks,
      expire: () => {
        authenticated = false;
      },
    };
  }

  it("leads to login when a page can no longer load its data", async () => {
    const session = stubExpiring();
    const router = renderAt("/transactions");
    expect(await screen.findByText(/No transactions match/)).toBeInTheDocument();
    session.expire();
    await userEvent.click(screen.getByRole("link", { name: "Research" }));
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/login");
    expect(router.state.location.state).toEqual({ from: "/research" });
  });

  it("leads to login when an action is refused", async () => {
    const session = stubExpiring();
    const router = renderAt("/transactions");
    expect(await screen.findByText(/No transactions match/)).toBeInTheDocument();
    session.expire();
    await userEvent.click(screen.getByRole("button", { name: "Accept all suggestions" }));
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/login");
  });

  it("checks the session once for several refused requests, and does not loop", async () => {
    // The page is refused although the session check still says it is valid.
    const session = stubExpiring();
    renderAt("/research");
    await screen.findByRole("heading", { level: 1, name: "Research" });
    await waitFor(() => {
      expect(session.statusChecks()).toBe(2);
    });
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(session.statusChecks()).toBe(2);
  });
});
