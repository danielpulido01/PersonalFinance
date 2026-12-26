import { NavLink, Outlet, useNavigate, useSearchParams } from "react-router";
import { useLogout } from "../api/auth";
import { CURRENCY_PARAM, parseReportCurrency } from "../lib/reportCurrency";
import { CurrencySwitch } from "./CurrencySwitch";
import { NAV_ITEMS } from "./nav";

export function Layout() {
  const logout = useLogout();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  // Carry the chosen report currency across pages (URL only, never localStorage).
  const currency = parseReportCurrency(params.get(CURRENCY_PARAM));
  const suffix = currency ? `?${CURRENCY_PARAM}=${currency}` : "";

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
                <NavLink to={`${item.to}${suffix}`} end={item.to === "/"}>
                  {item.label}
                </NavLink>
              </li>
            ))}
          </ul>
        </nav>
        <CurrencySwitch />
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
