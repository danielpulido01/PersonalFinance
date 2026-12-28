import { useState, type SyntheticEvent } from "react";
import { useNavigate } from "react-router";
import { useResetOnAuthChange } from "../../api/auth";
import { queryState } from "../../shared/asyncState";
import { errorText } from "../../shared/errors";
import { Instant } from "../../shared/ui/Instant";
import { QueryContent } from "../../shared/ui/QuerySection";
import { browserTimeZone, TIME_ZONE_ERROR } from "../../shared/timeZones";
import { TimeZoneSelect } from "../../shared/ui/TimeZoneSelect";
import {
  useImportProfiles,
  useJob,
  usePurge,
  useRunRetention,
  useSetTimeZone,
  useSettingsOverview,
  useStartBackup,
  useWorkspace,
  type ConnectorFreshness,
  type JobRead,
  type SettingsOverview,
} from "./api";

function When({ value }: { value: string | null | undefined }) {
  return value ? <Instant value={value} /> : "Never";
}

function JobStatus({ job }: { job: JobRead }) {
  const current = useJob(job);
  return (
    <p className="muted" role="status">
      Job {current.state}
      {current.error_code ? ` (${current.error_code})` : ""}
    </p>
  );
}

function TimeZoneForm({ stored }: { stored: string }) {
  const save = useSetTimeZone();
  // Null until the owner chooses something else than the stored zone.
  const [chosen, setChosen] = useState<string | null>(null);
  const value = chosen ?? stored;
  const browser = browserTimeZone();

  function onSubmit(event: SyntheticEvent<HTMLFormElement>) {
    event.preventDefault();
    save.mutate(value, {
      onSuccess: () => {
        setChosen(null);
      },
    });
  }

  return (
    <form className="stack-form" onSubmit={onSubmit}>
      <TimeZoneSelect
        value={value}
        disabled={save.isPending}
        onChange={(next) => {
          save.reset();
          setChosen(next);
        }}
      />
      {browser !== value && (
        <p className="muted">This browser uses {browser.replaceAll("_", " ")}.</p>
      )}
      <button type="submit" disabled={value === stored || save.isPending}>
        {save.isPending ? "Saving…" : "Save time zone"}
      </button>
      {save.isSuccess && (
        <p role="status" className="success">
          Time zone saved.
        </p>
      )}
      {save.isError && (
        <p role="alert" className="error">
          {errorText(save.error, { showCode: true, byField: TIME_ZONE_ERROR })}
        </p>
      )}
    </form>
  );
}

function TimeZone() {
  const workspace = useWorkspace();
  return (
    <section aria-labelledby="timezone-title" className="research-panel">
      <h2 id="timezone-title">Time zone</h2>
      <p className="muted">
        Decides which day is today in reports, and the clock for times such as an upload.
      </p>
      <QueryContent
        state={queryState(workspace)}
        loading={<p>Loading…</p>}
        errorOptions={{ showCode: true }}
      >
        {(data) => <TimeZoneForm stored={data.timezone} />}
      </QueryContent>
    </section>
  );
}

function ImportProfiles() {
  const profiles = useImportProfiles();
  return (
    <section aria-labelledby="profiles-title" className="research-panel">
      <h2 id="profiles-title">Import profiles</h2>
      <QueryContent
        state={queryState(profiles)}
        loading={<p>Loading…</p>}
        errorOptions={{ showCode: true }}
      >
        {(items) =>
          items.length === 0 ? (
            <p className="muted">No import profiles yet.</p>
          ) : (
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr>
                    <th scope="col">Name</th>
                    <th scope="col">Version</th>
                    <th scope="col">Format</th>
                    <th scope="col">Created</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((p) => (
                    <tr key={p.id}>
                      <td>{p.name}</td>
                      <td>v{p.version}</td>
                      <td>{p.format.toUpperCase()}</td>
                      <td>
                        <When value={p.created_at} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )
        }
      </QueryContent>
    </section>
  );
}

function Connectors({ connectors }: { connectors: ConnectorFreshness[] }) {
  return (
    <section aria-labelledby="freshness-title" className="research-panel">
      <h2 id="freshness-title">Source freshness</h2>
      <div className="table-scroll">
        <table className="data-table">
          <thead>
            <tr>
              <th scope="col">Source</th>
              <th scope="col">Scope</th>
              <th scope="col" className="num">
                Records
              </th>
              <th scope="col">Last success</th>
              <th scope="col">Latest data</th>
            </tr>
          </thead>
          <tbody>
            {connectors.map((c) => (
              <tr key={c.connector}>
                <td>{c.label}</td>
                <td>{c.scope}</td>
                <td className="num">{c.records}</td>
                <td>
                  <When value={c.last_success_at} />
                </td>
                <td>{c.latest_data_date ?? "Unknown"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function LocalAndSecrets({ overview }: { overview: SettingsOverview }) {
  const local = overview.local_only;
  return (
    <section aria-labelledby="local-title" className="research-panel">
      <h2 id="local-title">Local-only controls</h2>
      <ul className="fact-list">
        <li>Environment: {local.environment}</li>
        <li>Telemetry: {local.telemetry_enabled ? "on" : "off (no analytics or cloud logs)"}</li>
        <li>API docs: {local.api_docs_enabled ? "enabled (local development)" : "disabled"}</li>
        <li>Secure cookies: {local.secure_cookies ? "yes" : "no (plain-HTTP loopback)"}</li>
        <li>Allowed browser origins: {local.allowed_origins.join(", ") || "none"}</li>
        <li>
          Outbound public providers:{" "}
          {local.outbound_providers.length
            ? local.outbound_providers.join(", ")
            : "none configured"}
        </li>
      </ul>
      <h3>Secret configuration</h3>
      <p className="muted">
        Secrets live in the untracked <code>.env</code> file or key files outside the data and
        backup directories. They are never shown here or sent to the browser.
      </p>
      <div className="table-scroll">
        <table className="data-table">
          <thead>
            <tr>
              <th scope="col">Secret</th>
              <th scope="col">Status</th>
              <th scope="col">Environment variables</th>
              <th scope="col">Guidance</th>
            </tr>
          </thead>
          <tbody>
            {overview.secrets.map((s) => (
              <tr key={s.name}>
                <td>
                  {s.name}
                  <div className="muted">{s.required_for}</div>
                </td>
                <td>
                  <span className={`badge ${s.configured ? "badge-ok" : "badge-missing"}`}>
                    {s.configured ? "Configured" : "Not configured"}
                  </span>
                </td>
                <td>
                  <code>{s.env_vars.join(" / ")}</code>
                </td>
                <td>{s.guidance}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function Backups({ overview }: { overview: SettingsOverview }) {
  const backup = useStartBackup();
  const retention = useRunRetention();
  const status = overview.backup;
  const job = backup.data ?? status.last_job ?? null;
  const ready = status.key_configured && status.location_ok;
  return (
    <section aria-labelledby="backup-title" className="research-panel">
      <h2 id="backup-title">Backups and retention</h2>
      <p>
        Last successful backup: <When value={status.last_backup_at} />
        {status.last_backup_file ? ` (${status.last_backup_file})` : ""}
      </p>
      {!status.key_configured && (
        <p role="alert" className="error">
          Backups need a separate backup key ({status.key_error ?? "missing"}): set
          WI_BACKUP_KEY_FILE and WI_BACKUP_DIR (outside any web root).
        </p>
      )}
      {!status.location_ok && (
        <p role="alert" className="error">
          The backup directory overlaps a data directory.
        </p>
      )}
      <button
        type="button"
        disabled={!ready || backup.isPending}
        onClick={() => {
          backup.mutate();
        }}
      >
        {backup.isPending ? "Starting…" : "Create encrypted backup"}
      </button>
      {backup.isError && (
        <p role="alert" className="error">
          {errorText(backup.error, { showCode: true })}
        </p>
      )}
      {job && <JobStatus job={job} />}
      <p className="muted">
        Restore with <code>scripts/restore.py</code> into a fresh database; keep the backup key
        somewhere other than the backup.
      </p>

      <h3>Raw source retention</h3>
      <p>
        {overview.retention.keep_forever
          ? "Raw statements are kept forever."
          : `Raw statements are deleted ${String(overview.retention.raw_retention_days)} days after import.`}{" "}
        {overview.retention.files_with_raw} file(s) with raw data,{" "}
        {overview.retention.files_expired} expired. Next expiry:{" "}
        {overview.retention.next_expiry ?? "none scheduled"}.
      </p>
      <p className="muted">{overview.retention.warning}</p>
      <button
        type="button"
        disabled={retention.isPending}
        onClick={() => {
          retention.mutate();
        }}
      >
        Run retention now
      </button>
      {retention.isError && (
        <p role="alert" className="error">
          {errorText(retention.error, { showCode: true })}
        </p>
      )}
      {retention.data && <JobStatus job={retention.data} />}
    </section>
  );
}

function Purge({ overview }: { overview: SettingsOverview }) {
  const purge = usePurge();
  const reset = useResetOnAuthChange();
  const navigate = useNavigate();
  const [phrase, setPhrase] = useState("");
  const [password, setPassword] = useState("");
  const [deleteBackups, setDeleteBackups] = useState(false);
  const expected = overview.purge.confirmation_phrase;
  const armed = phrase === expected && password.length > 0;

  function onSubmit(event: SyntheticEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!armed) return;
    purge.mutate(
      { confirmation: phrase, password, delete_backups: deleteBackups },
      {
        onSuccess: () => {
          setPassword("");
          void reset().then(() => navigate("/setup", { replace: true }));
        },
      },
    );
  }

  return (
    <section aria-labelledby="purge-title" className="research-panel danger-zone">
      <h2 id="purge-title">Delete all private data</h2>
      <p>
        Irreversibly deletes every private record (ledger, imports, portfolio, owner account),
        encrypted source files, private caches and model artifacts. Public research data is kept.
      </p>
      <details>
        <summary>What a purge cannot remove</summary>
        <ul>
          {overview.purge.remnants.map((r) => (
            <li key={r}>{r}</li>
          ))}
        </ul>
      </details>
      <form className="stack-form" onSubmit={onSubmit}>
        <label>
          Type <strong>{expected}</strong> to confirm{" "}
          <input
            value={phrase}
            autoComplete="off"
            onChange={(e) => {
              setPhrase(e.target.value);
            }}
          />
        </label>
        <label>
          Password{" "}
          <input
            type="password"
            value={password}
            autoComplete="current-password"
            onChange={(e) => {
              setPassword(e.target.value);
            }}
          />
        </label>
        <label>
          <input
            type="checkbox"
            checked={deleteBackups}
            onChange={(e) => {
              setDeleteBackups(e.target.checked);
            }}
          />{" "}
          Also delete backup archives in the backup directory
        </label>
        <button type="submit" className="btn-danger" disabled={!armed || purge.isPending}>
          {purge.isPending ? "Purging…" : "Permanently delete private data"}
        </button>
      </form>
      {purge.isError && (
        <p role="alert" className="error">
          {errorText(purge.error, { showCode: true })}
        </p>
      )}
    </section>
  );
}

export function SettingsPage() {
  const overview = useSettingsOverview();
  return (
    <div>
      <header className="page-head">
        <h1>Settings</h1>
      </header>
      {overview.isPending && <p>Loading…</p>}
      {overview.isError && (
        <p role="alert" className="error">
          {errorText(overview.error, { showCode: true })}
        </p>
      )}
      <TimeZone />
      <ImportProfiles />
      {overview.data && (
        <>
          <Connectors connectors={overview.data.connectors} />
          <LocalAndSecrets overview={overview.data} />
          <Backups overview={overview.data} />
          <Purge overview={overview.data} />
        </>
      )}
    </div>
  );
}
