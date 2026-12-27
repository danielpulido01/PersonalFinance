import type { ReactNode } from "react";
import { BrandMark, MosaicFloor } from "../../components/Mosaic";

/** Sign-in and setup frame: the form beside a mosaic floor with a few tiles still to be laid. */
export function AuthShell({
  title,
  intro,
  children,
}: {
  title: string;
  intro: string;
  children: ReactNode;
}) {
  return (
    <main className="auth-page">
      <div className="auth-panel">
        <p className="auth-brand">
          <BrandMark />
          Wealth Intelligence
        </p>
        <h1>{title}</h1>
        <p className="lede">{intro}</p>
        {children}
      </div>
      <div className="auth-floor">
        <MosaicFloor />
      </div>
    </main>
  );
}
