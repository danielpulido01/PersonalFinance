import { useState, type SyntheticEvent } from "react";
import { Navigate, useLocation, useNavigate } from "react-router";
import { useAuthStatus, useLogin } from "../../api/auth";
import { ApiError } from "../../api/client";
import { AuthShell } from "./AuthShell";

function errorText(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.code === "rate_limited") return "Too many attempts. Wait a few minutes and retry.";
    return error.message;
  }
  return "Login failed.";
}

export function LoginPage() {
  const status = useAuthStatus();
  const login = useLogin();
  const navigate = useNavigate();
  const location = useLocation();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");

  if (status.data?.setup_required) return <Navigate to="/setup" replace />;
  const from = (location.state as { from?: string } | null)?.from ?? "/";
  if (status.data?.authenticated) return <Navigate to={from} replace />;

  function onSubmit(event: SyntheticEvent<HTMLFormElement>) {
    event.preventDefault();
    login.mutate(
      { username, password },
      {
        onSuccess: () => {
          setPassword("");
          void navigate(from, { replace: true });
        },
      },
    );
  }

  return (
    <AuthShell title="Sign in" intro="Your records stay on this computer.">
      <form onSubmit={onSubmit} className="auth-form">
        <label>
          Username
          <input
            name="username"
            autoComplete="username"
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
            autoComplete="current-password"
            value={password}
            onChange={(e) => {
              setPassword(e.target.value);
            }}
            required
          />
        </label>
        {login.isError && (
          <p role="alert" className="error">
            {errorText(login.error)}
          </p>
        )}
        <button type="submit" className="btn-primary" disabled={login.isPending}>
          {login.isPending ? "Signing in…" : "Sign in"}
        </button>
      </form>
    </AuthShell>
  );
}
