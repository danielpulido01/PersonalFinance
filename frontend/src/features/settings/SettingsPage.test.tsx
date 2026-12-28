import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter } from "react-router";
import { describe, expect, it } from "vitest";
import { App } from "../../App";
import { routes } from "../../routes";
import { AUTHED, HEALTH, json, stubApi, type Handler } from "../../test/fetchStub";
import { WORKSPACE } from "../../test/fixtures";
import "../../test/pages";
import { createTestQueryClient } from "../../test/queryClient";
import type { ImportProfile, JobRead, SettingsOverview } from "./api";

// All data below is SYNTHETIC.

const PHRASE = "DELETE ALL PRIVATE DATA";

const JOB: JobRead = {
  id: "00000000-0000-4000-8000-000000000001",
  job_type: "settings.backup",
  state: "queued",
  attempts: 0,
  max_attempts: 1,
  next_run_at: "2026-01-02T00:00:00Z",
  error_code: null,
  created_at: "2026-01-02T00:00:00Z",
  finished_at: null,
};

function overview(keyConfigured = true): SettingsOverview {
  return {
    local_only: {
      environment: "local",
      api_docs_enabled: true,
      secure_cookies: false,
      allowed_origins: ["http://127.0.0.1:8080"],
      telemetry_enabled: false,
      outbound_providers: ["SEC EDGAR"],
    },
    secrets: [
      {
        name: "Backup key",
        env_vars: ["WI_BACKUP_KEY_FILE", "WI_BACKUP_KEY"],
        configured: keyConfigured,
        required_for: "Encrypted backups and restore",
        guidance: "A SEPARATE key from the blob key.",
      },
    ],
    connectors: [
      {
        connector: "statement_imports",
        label: "Statement imports (CSV/XLSX)",
        records: 3,
        last_success_at: "2026-01-01T10:00:00Z",
        latest_data_date: "2025-12-31",
        scope: "private",
      },
      {
        connector: "fred",
        label: "FRED macro series",
        records: 0,
        last_success_at: null,
        latest_data_date: null,
        scope: "public",
      },
    ],
    backup: {
      key_configured: keyConfigured,
      key_error: keyConfigured ? null : "backup_key_missing",
      location_ok: true,
      pg_exec_configured: true,
      last_backup_at: null,
      last_backup_file: null,
      last_job: null,
    },
    retention: {
      raw_retention_days: 90,
      keep_forever: false,
      files_with_raw: 2,
      files_expired: 1,
      next_expiry: "2026-03-01",
      warning: "Deleting raw source files reduces future auditability.",
      last_job: null,
    },
    purge: { confirmation_phrase: PHRASE, remnants: ["Backups elsewhere are not touched."] },
  };
}

const PROFILES: ImportProfile[] = [
  {
    id: "00000000-0000-4000-8000-0000000000aa",
    name: "Synthetic USD card",
    version: 2,
    format: "csv",
    configuration: {} as ImportProfile["configuration"],
    created_at: "2026-01-01T00:00:00Z",
  },
];

function renderSettings(extra: Record<string, Handler> = {}, keyConfigured = true) {
  const fetchMock = stubApi({
    "GET /api/v1/auth/status": () => json(AUTHED),
    "GET /api/v1/health": () => json(HEALTH),
    "GET /api/v1/settings": () => json(overview(keyConfigured)),
    "GET /api/v1/workspace": () =>
      json({
        id: "ws-1",
        name: "Synthetic",
        home_currency: "USD",
        book_currency: "USD",
        timezone: "America/Costa_Rica",
      }),
    "GET /api/v1/import-profiles": () => json(PROFILES),
    ...extra,
  });
  const router = createMemoryRouter(routes, { initialEntries: ["/settings"] });
  render(<App router={router} queryClient={createTestQueryClient()} />);
  return { fetchMock, router };
}

describe("SettingsPage", () => {
  it("shows profiles, freshness, local controls and secret status without values", async () => {
    const { fetchMock } = renderSettings();
    expect(await screen.findByText("Synthetic USD card")).toBeInTheDocument();
    expect(screen.getByText("Statement imports (CSV/XLSX)")).toBeInTheDocument();
    expect(screen.getByText("2025-12-31")).toBeInTheDocument();
    expect(screen.getAllByText("Never").length).toBeGreaterThan(0);
    expect(screen.getByText(/off \(no analytics/)).toBeInTheDocument();
    expect(screen.getByText("Configured")).toBeInTheDocument();
    expect(screen.getByText(/reduces future auditability/)).toBeInTheDocument();
    const profileCall = fetchMock.mock.calls.find(
      ([url]) => typeof url === "string" && url.startsWith("/api/v1/import-profiles"),
    );
    expect(profileCall).toBeDefined();
    // No client-chosen workspace: the server uses the session's.
    const headers = (profileCall?.[1]?.headers ?? {}) as Record<string, string>;
    expect(headers["X-Workspace-ID"]).toBeUndefined();
  });

  it("changes the time zone, and the times on the page follow", async () => {
    let body: unknown;
    renderSettings({
      "PATCH /api/v1/workspace": (init) => {
        body = JSON.parse(init.body as string);
        return json({ ...WORKSPACE, timezone: "Asia/Tokyo" });
      },
    });
    const select = await screen.findByRole("combobox", { name: "Time zone" });
    expect(select).toHaveValue("America/Costa_Rica");
    const save = screen.getByRole("button", { name: "Save time zone" });
    expect(save).toBeDisabled();
    expect(await screen.findByText("2026-01-01 04:00")).toBeInTheDocument();

    await userEvent.selectOptions(select, "Asia/Tokyo");
    await userEvent.click(save);
    expect(await screen.findByText("Time zone saved.")).toBeInTheDocument();
    expect(body).toEqual({ timezone: "Asia/Tokyo" });
    expect(select).toHaveValue("Asia/Tokyo");
    expect(save).toBeDisabled();
    expect(screen.getByText("2026-01-01 19:00")).toBeInTheDocument();
  });

  it("keeps the choice and explains when the server does not know the time zone", async () => {
    renderSettings({
      "PATCH /api/v1/workspace": () =>
        json(
          {
            code: "validation_error",
            message: "The request failed validation.",
            field: "timezone",
            request_id: null,
          },
          422,
        ),
    });
    const select = await screen.findByRole("combobox", { name: "Time zone" });
    await userEvent.selectOptions(select, "Asia/Tokyo");
    await userEvent.click(screen.getByRole("button", { name: "Save time zone" }));
    expect(
      await screen.findByText("The server does not know this time zone. Choose another one."),
    ).toBeInTheDocument();
    expect(select).toHaveValue("Asia/Tokyo");
  });

  it("starts a backup job and shows its status", async () => {
    const { fetchMock } = renderSettings({
      "POST /api/v1/settings/backup": () => json(JOB, 202),
      [`GET /api/v1/jobs/${JOB.id}`]: () => json({ ...JOB, state: "succeeded" }),
    });
    await userEvent.click(await screen.findByRole("button", { name: "Create encrypted backup" }));
    expect(await screen.findByText(/Job succeeded/)).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/settings/backup",
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("disables backups and explains when no backup key is configured", async () => {
    renderSettings({}, false);
    const button = await screen.findByRole("button", { name: "Create encrypted backup" });
    expect(button).toBeDisabled();
    expect(screen.getByText(/separate backup key/)).toBeInTheDocument();
  });

  it("only arms the purge after the exact phrase and a password", async () => {
    let body: unknown = null;
    const { router } = renderSettings({
      "POST /api/v1/settings/purge": (init) => {
        body = JSON.parse(init.body as string);
        return json({
          purged: true,
          rows_deleted: 10,
          jobs_deleted: 1,
          blobs_deleted: 1,
          cache_files_deleted: 0,
          model_files_deleted: 0,
          backups_deleted: 0,
          remnants: [],
        });
      },
    });
    const submit = await screen.findByRole("button", { name: "Permanently delete private data" });
    expect(submit).toBeDisabled();
    const phraseInput = screen.getByLabelText(/to confirm/);
    await userEvent.type(phraseInput, "delete all private data");
    await userEvent.type(screen.getByLabelText(/Password/), "synthetic-pass");
    expect(submit).toBeDisabled(); // case matters
    await userEvent.clear(phraseInput);
    await userEvent.type(phraseInput, PHRASE);
    expect(submit).toBeEnabled();
    await userEvent.click(submit);
    await waitFor(() => {
      expect(router.state.location.pathname).toBe("/setup");
    });
    expect(body).toEqual({
      confirmation: PHRASE,
      password: "synthetic-pass",
      delete_backups: false,
    });
  });

  it("updates the last successful backup when the job finishes", async () => {
    let finished = false;
    renderSettings({
      "POST /api/v1/settings/backup": () => json(JOB, 202),
      [`GET /api/v1/jobs/${JOB.id}`]: () => {
        finished = true;
        return json({ ...JOB, state: "succeeded" });
      },
      "GET /api/v1/settings": () => {
        const body = overview();
        if (finished) body.backup.last_backup_at = "2026-01-02T00:05:00Z";
        return json(body);
      },
    });
    await userEvent.click(await screen.findByRole("button", { name: "Create encrypted backup" }));
    const backup = await screen.findByText(/^Last successful backup:/);
    await waitFor(() => {
      expect(backup).toHaveTextContent("Last successful backup: 2026-01-01 18:05");
    });
  });

  it("shows the server error and its code when the password is wrong, without a new session check", async () => {
    const { fetchMock, router } = renderSettings({
      "POST /api/v1/settings/purge": () =>
        json(
          { code: "invalid_credentials", message: "The password is incorrect.", field: "password" },
          401,
        ),
    });
    const phraseInput = await screen.findByLabelText(/to confirm/);
    await userEvent.type(phraseInput, PHRASE);
    await userEvent.type(screen.getByLabelText(/Password/), "wrong");
    await userEvent.click(screen.getByRole("button", { name: "Permanently delete private data" }));
    expect(
      await screen.findByText("The password is incorrect. (invalid_credentials)"),
    ).toBeInTheDocument();
    // A wrong password is a 401 too, but it says nothing about the session.
    expect(router.state.location.pathname).toBe("/settings");
    expect(fetchMock.mock.calls.filter(([url]) => url === "/api/v1/auth/status")).toHaveLength(1);
  });
});
