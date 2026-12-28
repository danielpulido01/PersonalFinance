import { NavLink, Outlet, useNavigate, useSearchParams } from "react-router";
import { useLogout } from "../api/auth";
import { CURRENCY_PARAM, parseReportCurrency } from "../shared/reportCurrency";
import { BrandMark } from "../shared/ui/Mosaic";
import { CurrencySwitch } from "../shared/ui/CurrencySwitch";
import { Icon } from "../shared/ui/Icon";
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
      <a className="skip-link" href="#main">
        Skip to content
      </a>
      <header className="app-rail">
        <span className="app-title">
          <BrandMark />
          Wealth Intelligence
        </span>
        <nav aria-label="Main">
          <ul className="nav-list">
            {NAV_ITEMS.map((item) => (
              <li key={item.to}>
                <NavLink to={`${item.to}${suffix}`} end={item.to === "/"}>
                  <Icon name={item.icon} />
                  {item.label}
                </NavLink>
              </li>
            ))}
          </ul>
        </nav>
        <div className="rail-tools">
          <CurrencySwitch />
          <button type="button" className="logout" onClick={onLogout} disabled={logout.isPending}>
            <Icon name="logout" />
            Log out
          </button>
        </div>
      </header>
      <main id="main" className="app-main" tabIndex={-1}>
        <Outlet />
      </main>
    </div>
  );
}
