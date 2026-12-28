import type { DateRange, RangePreset } from "../dateRange";

/** From/to date inputs with preset buttons. Clearing a date input leaves the range as it is. */
export function DateRangeFilter({
  range,
  onChange,
  presets,
  presetsLabel,
  endLabel = "To",
  label,
}: {
  range: DateRange;
  onChange: (next: DateRange) => void;
  presets: readonly RangePreset[];
  presetsLabel: string;
  endLabel?: string;
  /** Accessible name of the form. */
  label?: string;
}) {
  return (
    <form
      className="inline-form range-filter"
      aria-label={label}
      onSubmit={(e) => {
        e.preventDefault();
      }}
    >
      <label>
        From{" "}
        <input
          type="date"
          value={range.start}
          onChange={(e) => {
            if (e.target.value) onChange({ ...range, start: e.target.value });
          }}
        />
      </label>
      <label>
        {endLabel}{" "}
        <input
          type="date"
          value={range.end}
          onChange={(e) => {
            if (e.target.value) onChange({ ...range, end: e.target.value });
          }}
        />
      </label>
      <div role="group" aria-label={presetsLabel} className="presets">
        {presets.map((p) => (
          <button
            key={p.label}
            type="button"
            aria-pressed={p.range.start === range.start && p.range.end === range.end}
            onClick={() => {
              onChange(p.range);
            }}
          >
            {p.label}
          </button>
        ))}
      </div>
    </form>
  );
}
