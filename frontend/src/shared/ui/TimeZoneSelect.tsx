import { useMemo } from "react";
import { timeZoneNames } from "../timeZones";

/** The labelled choice of an IANA time zone. */
export function TimeZoneSelect({
  value,
  onChange,
  disabled = false,
}: {
  value: string;
  onChange: (next: string) => void;
  disabled?: boolean;
}) {
  const names = useMemo(() => timeZoneNames(value), [value]);
  return (
    <label>
      Time zone
      <select
        name="timezone"
        value={value}
        disabled={disabled}
        onChange={(e) => {
          onChange(e.target.value);
        }}
      >
        {names.map((name) => (
          <option key={name} value={name}>
            {name.replaceAll("_", " ")}
          </option>
        ))}
      </select>
    </label>
  );
}
