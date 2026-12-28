import { useState, type SyntheticEvent } from "react";
import { Navigate, useNavigate } from "react-router";
import { useAuthStatus, useSetup } from "../../api/auth";
import { errorText } from "../../shared/errors";
import { browserTimeZone, TIME_ZONE_ERROR } from "../../shared/timeZones";
import { TimeZoneSelect } from "../../shared/ui/TimeZoneSelect";
import { AuthShell } from "./AuthShell";

export const MIN_PASSWORD_LENGTH = 12;

export function SetupPage() {
  const status = useAuthStatus();
  const setup = useSetup();
  const navigate = useNavigate();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [workspaceName, setWorkspaceName] = useState("");
  const [homeCurrency, setHomeCurrency] = useState<"USD" | "CRC">("USD");
  const [timeZone, setTimeZone] = useState(browserTimeZone);
  const [localError, setLocalError] = useState<string | null>(null);

  if (status.data && !status.data.setup_required) return <Navigate to="/login" replace />;

  function onSubmit(event: SyntheticEvent<HTMLFormElement>) {
    event.preventDefault();
    if (password.length < MIN_PASSWORD_LENGTH) {
      setLocalError(`Use at least ${MIN_PASSWORD_LENGTH} characters.`);
      return;
    }
    if (password !== confirm) {
      setLocalError("Passwords do not match.");
      return;
    }
    setLocalError(null);
    setup.mutate(
      {
        username,
        password,
        workspace_name: workspaceName,
        home_currency: homeCurrency,
        timezone: timeZone,
      },
      {
        onSuccess: () => {
          void navigate("/", { replace: true });
        },
      },
    );
  }

  const serverError = setup.isError
    ? errorText(setup.error, { fallback: "Setup failed.", byField: TIME_ZONE_ERROR })
    : null;

  return (
    <AuthShell
      title="Set up Wealth Intelligence"
      intro="Create the single local owner account. Data stays on this computer."
    >
      <form onSubmit={onSubmit} className="auth-form">
        <label>
          Username
          <input
            name="username"
            autoComplete="username"
            pattern="[A-Za-z0-9._-]+"
            maxLength={64}
            value={username}
            onChange={(e) => {
              setUsername(e.target.value);
            }}
            required
          />
        </label>
        <label>
          Password
          <input
            name="password"
            type="password"
            autoComplete="new-password"
            value={password}
            onChange={(e) => {
              setPassword(e.target.value);
            }}
            required
          />
        </label>
        <label>
          Confirm password
          <input
            name="confirm"
            type="password"
            autoComplete="new-password"
            value={confirm}
            onChange={(e) => {
              setConfirm(e.target.value);
            }}
            required
          />
        </label>
        <label>
          Workspace name
          <input
            name="workspace_name"
            maxLength={100}
            value={workspaceName}
            onChange={(e) => {
              setWorkspaceName(e.target.value);
            }}
            required
          />
        </label>
        <label>
          Home currency
          <select
            name="home_currency"
            value={homeCurrency}
            onChange={(e) => {
              setHomeCurrency(e.target.value as "USD" | "CRC");
            }}
          >
            <option value="USD">USD</option>
            <option value="CRC">CRC</option>
          </select>
        </label>
        <TimeZoneSelect value={timeZone} onChange={setTimeZone} />
        {(localError ?? serverError) && (
          <p role="alert" className="error">
            {localError ?? serverError}
          </p>
        )}
        <button type="submit" className="btn-primary" disabled={setup.isPending}>
          {setup.isPending ? "Creating…" : "Create owner"}
        </button>
      </form>
    </AuthShell>
  );
}
