import { NavLink, Outlet, useNavigate } from "react-router";
import { useLogout } from "../api/auth";
import { NAV_ITEMS } from "./nav";

export function Layout() {
  const logout = useLogout();
  const navigate = useNavigate();

  function onLogout() {
    logout.mutate(undefined, { onSettled: () => void navigate("/login", { replace: true }) });
  }

  return (
    <div className="app-shell">
      <header className="app-header">
        <span className="app-title">Wealth Intelligence</span>
        <nav aria-label="Main">
          <ul className="nav-list">
            {NAV_ITEMS.map((item) => (
              <li key={item.to}>
                <NavLink to={item.to} end={item.to === "/"}>
                  {item.label}
                </NavLink>
              </li>
            ))}
          </ul>
        </nav>
        <button type="button" className="logout" onClick={onLogout} disabled={logout.isPending}>
          Log out
        </button>
      </header>
      <main className="app-main">
        <Outlet />
      </main>
    </div>
  );
}
