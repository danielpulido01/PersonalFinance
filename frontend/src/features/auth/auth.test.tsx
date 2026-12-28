import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse, type HttpHandler } from "msw/http";
import { delay } from "msw/utils/delay";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { components } from "../../api/schema";
import { AUTHED, SIGNED_OUT, WORKSPACE } from "../../test/fixtures";
import { APP_HANDLERS } from "../../test/handlers";
import { renderApp } from "../../test/renderApp";
import { allRequests, apiError, bodiesTo, mockApi, requestsTo } from "../../test/server";

const SESSION: components["schemas"]["SessionResponse"] = {
  username: "owner",
  workspace: WORKSPACE,
  idle_expires_at: "2026-12-25T12:30:00Z",
  absolute_expires_at: "2026-12-26T00:00:00Z",
};

const PAGE_DATA = [
  "/api/v1/accounts",
  "/api/v1/finance/cash-flow",
  "/api/v1/finance/net-worth",
  "/api/v1/portfolio/holdings",
  "/api/v1/portfolio/performance",
  "/api/v1/research/macro/:series",
  "/api/v1/research/watchlist",
];

/** What the session check says; `extra` handlers win. The pages behind it get no data. */
function mockSession(status: () => typeof AUTHED, ...extra: HttpHandler[]) {
  mockApi(
    ...extra,
    http.get("/api/v1/auth/status", () => HttpResponse.json(status())),
    ...APP_HANDLERS,
    ...PAGE_DATA.map((path) => http.get(path, () => apiError(503, "unavailable"))),
  );
}

const SETUP = { setup_required: true, authenticated: false };

afterEach(() => {
  vi.restoreAllMocks();
  document.cookie = "wi_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/";
});

describe("auth guard", () => {
  it("redirects to first-run setup when no owner exists", async () => {
    mockSession(() => SETUP);
    const router = renderApp("/transactions");
    expect(
      await screen.findByRole("heading", { name: "Set up Wealth Intelligence" }),
    ).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/setup");
  });

  it("redirects to login without a session and never renders private pages", async () => {
    mockSession(() => SIGNED_OUT);
    const router = renderApp("/investments");
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/login");
    expect(screen.queryByRole("navigation", { name: "Main" })).not.toBeInTheDocument();
  });
});

describe("login", () => {
  it("returns to the full address that was asked for", async () => {
    let authenticated = false;
    mockSession(
      () => ({ ...AUTHED, authenticated }),
      http.post("/api/v1/auth/login", () => {
        authenticated = true;
        return HttpResponse.json(SESSION);
      }),
    );
    const router = renderApp("/investments?start=2026-01-01&end=2026-03-31&currency=CRC#main");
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
    mockSession(
      () => ({ ...AUTHED, authenticated }),
      http.post("/api/v1/auth/login", () => {
        authenticated = true;
        return HttpResponse.json(SESSION);
      }),
    );
    const router = renderApp("/research");
    await userEvent.type(await screen.findByLabelText("Username"), "owner");
    await userEvent.type(screen.getByLabelText("Password"), "synthetic-passphrase");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Research" })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/research");
    expect(await bodiesTo("POST /api/v1/auth/login")).toEqual([
      { username: "owner", password: "synthetic-passphrase" },
    ]);
  });

  it("shows the server error for bad credentials", async () => {
    mockSession(
      () => SIGNED_OUT,
      http.post("/api/v1/auth/login", () =>
        apiError(401, "invalid_credentials", "The username or password is incorrect."),
      ),
    );
    renderApp("/login");
    await userEvent.type(await screen.findByLabelText("Username"), "owner");
    await userEvent.type(screen.getByLabelText("Password"), "wrong");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The username or password is incorrect.",
    );
  });

  it("has its own text for too many attempts", async () => {
    mockSession(
      () => SIGNED_OUT,
      http.post("/api/v1/auth/login", () =>
        apiError(429, "rate_limited", "Synthetic server text."),
      ),
    );
    renderApp("/login");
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
    mockSession(
      () => SETUP,
      http.post("/api/v1/auth/setup", async ({ request }) => {
        body = await request.json();
        return apiError(422, "validation_error", "The request failed validation.", "timezone");
      }),
    );
    renderApp("/setup");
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
    mockSession(() => SETUP);
    renderApp("/setup");
    expect(await screen.findByLabelText("Time zone")).toHaveValue("UTC");
  });

  it("validates the password locally before calling the API", async () => {
    mockSession(() => SETUP);
    renderApp("/setup");
    await userEvent.type(await screen.findByLabelText("Username"), "owner");
    await userEvent.type(screen.getByLabelText("Password"), "short");
    await userEvent.type(screen.getByLabelText("Confirm password"), "short");
    await userEvent.type(screen.getByLabelText("Workspace name"), "Synthetic");
    await userEvent.click(screen.getByRole("button", { name: "Create owner" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("at least 12 characters");
    expect(allRequests().every((request) => request.method === "GET")).toBe(true);
  });

  it("creates the owner and enters the app", async () => {
    let done = false;
    mockSession(
      () => (done ? AUTHED : SETUP),
      http.post("/api/v1/auth/setup", () => {
        done = true;
        return HttpResponse.json(SESSION, { status: 201 });
      }),
    );
    renderApp("/setup");
    await userEvent.type(await screen.findByLabelText("Username"), "owner");
    await userEvent.type(screen.getByLabelText("Password"), "synthetic-passphrase");
    await userEvent.type(screen.getByLabelText("Confirm password"), "synthetic-passphrase");
    await userEvent.type(screen.getByLabelText("Workspace name"), "Synthetic household");
    await userEvent.selectOptions(screen.getByLabelText("Home currency"), "CRC");
    await userEvent.click(screen.getByRole("button", { name: "Create owner" }));
    expect(await screen.findByRole("navigation", { name: "Main" })).toBeInTheDocument();
    const [setup] = await bodiesTo("POST /api/v1/auth/setup");
    expect(setup).toMatchObject({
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
    mockSession(
      () => ({ ...AUTHED, authenticated }),
      http.post("/api/v1/auth/logout", () => {
        authenticated = false;
        return new Response(null, { status: 204 });
      }),
    );
    const router = renderApp("/");
    await userEvent.click(await screen.findByRole("button", { name: "Log out" }));
    await waitFor(() => {
      expect(router.state.location.pathname).toBe("/login");
    });
    const [logout] = requestsTo("POST /api/v1/auth/logout");
    expect(logout?.headers.get("X-CSRF-Token")).toBe("csrf-synthetic-token");
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
  });
});

describe("expired session", () => {
  const expired = () => apiError(401, "unauthorized", "Authentication is required.");
  const REVIEW_PAGE = { items: [], next_cursor: null };

  function stubExpiring() {
    let authenticated = true;
    const guarded = (body: object) => () => (authenticated ? HttpResponse.json(body) : expired());
    mockSession(
      () => ({ ...AUTHED, authenticated }),
      http.get("/api/v1/workspace", guarded(SESSION.workspace)),
      http.get("/api/v1/transactions/review", guarded(REVIEW_PAGE)),
      http.get("/api/v1/categories", guarded([])),
      http.get("/api/v1/accounts", guarded([])),
      http.get("/api/v1/research/watchlist", guarded([])),
      http.get("/api/v1/research/macro/CPIAUCSL", expired),
      http.get("/api/v1/research/macro/FEDFUNDS", expired),
      http.get("/api/v1/research/macro/DGS10", expired),
      http.post(
        "/api/v1/transactions/review/apply-suggestions",
        guarded({ applied: [], skipped: 0 }),
      ),
    );
    const statusChecks = () => requestsTo("GET /api/v1/auth/status").length;
    return {
      statusChecks,
      expire: () => {
        authenticated = false;
      },
    };
  }

  it("leads to login when a page can no longer load its data", async () => {
    const session = stubExpiring();
    const router = renderApp("/transactions");
    expect(await screen.findByText(/No transactions match/)).toBeInTheDocument();
    session.expire();
    await userEvent.click(screen.getByRole("link", { name: "Research" }));
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/login");
    expect(router.state.location.state).toEqual({ from: "/research" });
  });

  it("leads to login when an action is refused", async () => {
    const session = stubExpiring();
    const router = renderApp("/transactions");
    expect(await screen.findByText(/No transactions match/)).toBeInTheDocument();
    session.expire();
    await userEvent.click(screen.getByRole("button", { name: "Accept all suggestions" }));
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/login");
  });

  it("checks the session once for several refused requests, and does not loop", async () => {
    // The page is refused although the session check still says it is valid.
    const session = stubExpiring();
    mockApi(
      http.get("/api/v1/auth/status", async () => {
        // Long enough for the other refusals of the page to arrive during the check.
        await delay(50);
        return HttpResponse.json(AUTHED);
      }),
    );
    renderApp("/research");
    await screen.findByRole("heading", { level: 1, name: "Research" });
    await waitFor(() => {
      expect(session.statusChecks()).toBe(2);
    });
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(session.statusChecks()).toBe(2);
  });
});
