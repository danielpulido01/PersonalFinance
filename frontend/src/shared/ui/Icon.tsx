/** One icon set: 20px grid, 1.6 stroke, round joins. Decorative; the label carries the meaning. */
const PATHS = {
  overview: "M3 3h6v8H3zM11 3h6v5h-6zM11 10h6v7h-6zM3 13h6v4H3z",
  transactions: "M3 7h13M12.5 3.5 16 7l-3.5 3.5M17 13H4M7.5 9.5 4 13l3.5 3.5",
  imports: "M10 3v9M6.5 8.5 10 12l3.5-3.5M3 13v4h14v-4",
  investments: "M3 17h14M5 14V9M10 14V4M15 14v-7",
  research: "M8.5 14a5.5 5.5 0 1 0 0-11 5.5 5.5 0 0 0 0 11ZM12.5 12.5 17 17",
  settings: "M3 6h7M14 6h3M3 14h3M10 14h7M12 4v4M8 12v4",
  logout: "M8 3H3v14h5M12.5 6.5 16 10l-3.5 3.5M16 10H7",
  warning: "M10 3 18 17H2zM10 8.5v4M10 14.7v.1",
  critical: "M6.7 2.5h6.6l4.2 4.2v6.6l-4.2 4.2H6.7l-4.2-4.2V6.7zM10 6.5v4.5M10 13.5v.1",
  check: "M4 10.5 8 14.5 16 5.5",
  close: "M5 5l10 10M15 5 5 15",
} as const;

export type IconName = keyof typeof PATHS;

export function Icon({ name }: { name: IconName }) {
  return (
    <svg className="icon" viewBox="0 0 20 20" width="20" height="20" aria-hidden="true">
      <path d={PATHS[name]} />
    </svg>
  );
}
