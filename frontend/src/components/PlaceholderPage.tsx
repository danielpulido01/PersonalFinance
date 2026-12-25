import type { ReactNode } from "react";

export function PlaceholderPage({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <section aria-labelledby="page-title">
      <h1 id="page-title">{title}</h1>
      {children ?? <p>Coming soon.</p>}
    </section>
  );
}
