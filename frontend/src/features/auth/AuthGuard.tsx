import { createPath, Navigate, Outlet, useLocation } from "react-router";
import { useAuthStatus } from "../../api/auth";

/** Renders child routes only for an authenticated owner; otherwise sends to setup or login. */
export function AuthGuard() {
  const status = useAuthStatus();
  const location = useLocation();

  if (status.isPending) return <p className="auth-loading">Checking session…</p>;
  if (status.isError) {
    return (
      <p role="alert" className="auth-error">
        The API could not be reached. {status.error.message}
      </p>
    );
  }
  if (status.data.setup_required) return <Navigate to="/setup" replace />;
  if (!status.data.authenticated) {
    return <Navigate to="/login" replace state={{ from: createPath(location) }} />;
  }
  return <Outlet />;
}
