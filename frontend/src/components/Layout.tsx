import { NavLink, Outlet } from "react-router";
import { NAV_ITEMS } from "./nav";


export function Layout() {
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
      </header>
      <main className="app-main">
        <Outlet />
      </main>
    </div>
  );
}
