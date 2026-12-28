import type { SettingsOverview } from "./api";

// All data below is SYNTHETIC.

export const PHRASE = "DELETE ALL PRIVATE DATA";

export function settingsOverview(keyConfigured = true): SettingsOverview {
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
