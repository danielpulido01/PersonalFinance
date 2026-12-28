import { useState, type SyntheticEvent } from "react";
import { queryState } from "../../shared/asyncState";
import { errorText } from "../../shared/errors";
import { QueryContent } from "../../shared/ui/QuerySection";
import {
  useAccounts,
  useCreateAccount,
  useImportProfiles,
  useUploadImport,
  type ImportCreated,
} from "./api";

/** Client-side guard only; the API enforces the real size/format limits. */
const ACCEPT =
  ".csv,.xlsx,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";

const SUBTYPES: Record<"asset" | "liability", { value: string; label: string }[]> = {
  asset: [
    { value: "checking", label: "Checking" },
    { value: "savings", label: "Savings" },
    { value: "cash", label: "Cash" },
    { value: "broker_cash", label: "Broker cash" },
  ],
  liability: [
    { value: "credit_card", label: "Credit card" },
    { value: "loan", label: "Loan" },
  ],
};

/** Minimal account form (label alias, type, currency). Opening balances live elsewhere. */
function AccountForm({
  onCreated,
  onCancel,
}: {
  onCreated: (id: string) => void;
  onCancel: () => void;
}) {
  const create = useCreateAccount();
  const [label, setLabel] = useState("");
  const [type, setType] = useState<"asset" | "liability">("asset");
  const [subtype, setSubtype] = useState("checking");
  const [currency, setCurrency] = useState("USD");

  function onSubmit(e: SyntheticEvent<HTMLFormElement>) {
    e.preventDefault();
    create.mutate(
      { label: label.trim(), type: type, subtype, currency },
      {
        onSuccess: (account) => {
          onCreated(account.id);
        },
      },
    );
  }

  return (
    <form className="sub-form" aria-label="New account" onSubmit={onSubmit}>
      <label>
        Account alias
        <input
          value={label}
          onChange={(e) => {
            setLabel(e.target.value);
          }}
          required
          maxLength={100}
          placeholder="e.g. Synthetic checking"
        />
      </label>
      <label>
        Type
        <select
          value={type}
          onChange={(e) => {
            const next = e.target.value as "asset" | "liability";
            setType(next);
            setSubtype(SUBTYPES[next][0]?.value ?? "");
          }}
        >
          <option value="asset">Asset</option>
          <option value="liability">Liability</option>
        </select>
      </label>
      <label>
        Subtype
        <select
          value={subtype}
          onChange={(e) => {
            setSubtype(e.target.value);
          }}
        >
          {SUBTYPES[type].map((s) => (
            <option key={s.value} value={s.value}>
              {s.label}
            </option>
          ))}
        </select>
      </label>
      <label>
        Currency
        <select
          value={currency}
          onChange={(e) => {
            setCurrency(e.target.value);
          }}
        >
          <option value="USD">USD</option>
          <option value="CRC">CRC</option>
        </select>
      </label>
      <p className="muted">Use an alias only; never enter an account or card number.</p>
      {/* TODO(WI-08): opening balance / statement anchor input. */}
      <button
        type="submit"
        className="btn-primary"
        disabled={create.isPending || label.trim() === ""}
      >
        Create account
      </button>
      <button type="button" onClick={onCancel}>
        Cancel
      </button>
      {create.isError && (
        <p role="alert" className="error">
          {errorText(create.error)}
        </p>
      )}
    </form>
  );
}

/** Wizard steps 1-2: choose account and import profile, then upload the statement file. */
export function NewImportForm({ onUploaded }: { onUploaded: (created: ImportCreated) => void }) {
  const accounts = useAccounts();
  const profiles = useImportProfiles();
  const upload = useUploadImport();
  const [accountId, setAccountId] = useState("");
  const [profileId, setProfileId] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [addingAccount, setAddingAccount] = useState(false);

  const statementAccounts = (accounts.data ?? []).filter(
    (a) => a.type === "asset" || a.type === "liability",
  );

  function onSubmit(e: SyntheticEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!file || !accountId || !profileId) return;
    upload.mutate({ file, accountId, profileId }, { onSuccess: onUploaded });
  }

  return (
    <section className="import-panel" aria-labelledby="new-import-heading">
      <h2 id="new-import-heading">New import</h2>
      <ol className="wizard-steps">
        <li>Choose the account and import profile</li>
        <li>Upload the statement file</li>
        <li>Review rows, errors and duplicates</li>
        <li>Approve explicitly (nothing is posted before that)</li>
      </ol>

      <div className="import-columns">
        <div>
          <h3>1. Account</h3>
          <QueryContent
            state={queryState(accounts)}
            loading={<p className="muted">Loading accounts…</p>}
            errorPrefix="Could not load accounts"
          >
            {() =>
              statementAccounts.length === 0 ? (
                !addingAccount && (
                  <p className="muted">No accounts yet. Create one to import into.</p>
                )
              ) : (
                <label>
                  Account
                  <select
                    value={accountId}
                    onChange={(e) => {
                      setAccountId(e.target.value);
                    }}
                  >
                    <option value="">Select an account…</option>
                    {statementAccounts.map((a) => (
                      <option key={a.id} value={a.id}>
                        {a.label} ({a.currency ?? "no currency"})
                      </option>
                    ))}
                  </select>
                </label>
              )
            }
          </QueryContent>
          {addingAccount ? (
            <AccountForm
              onCreated={(id) => {
                setAccountId(id);
                setAddingAccount(false);
              }}
              onCancel={() => {
                setAddingAccount(false);
              }}
            />
          ) : (
            <button
              type="button"
              onClick={() => {
                setAddingAccount(true);
              }}
            >
              New account
            </button>
          )}
        </div>

        <form aria-label="Upload statement" onSubmit={onSubmit}>
          <h3>2. Import profile and file</h3>
          <QueryContent
            state={queryState(profiles)}
            loading={<p className="muted">Loading profiles…</p>}
            errorPrefix="Could not load import profiles"
          >
            {(items) =>
              items.length === 0 ? (
                // TODO(WI-24): import profile editor in Settings; profiles are created via the API today.
                <p className="muted">No import profiles yet. Create one through the API first.</p>
              ) : (
                <label>
                  Import profile
                  <select
                    value={profileId}
                    onChange={(e) => {
                      setProfileId(e.target.value);
                    }}
                  >
                    <option value="">Select a profile…</option>
                    {items.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name} v{p.version} ({p.format.toUpperCase()})
                      </option>
                    ))}
                  </select>
                </label>
              )
            }
          </QueryContent>
          <label>
            Statement file
            <input
              type="file"
              accept={ACCEPT}
              onChange={(e) => {
                setFile(e.target.files?.[0] ?? null);
              }}
            />
          </label>
          <button
            type="submit"
            className="btn-primary"
            disabled={upload.isPending || !file || !accountId || !profileId}
          >
            {upload.isPending ? "Uploading…" : "Upload"}
          </button>
          {upload.isError && (
            <p role="alert" className="error">
              Upload failed: {errorText(upload.error)}
            </p>
          )}
        </form>
      </div>
    </section>
  );
}
