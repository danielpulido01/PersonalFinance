import { REPORT_CURRENCIES, useReportCurrency } from "../lib/reportCurrency";

/** Global USD/CRC report-currency switch (state kept in the URL, never in localStorage). */
export function CurrencySwitch() {
  const { currency, setCurrency } = useReportCurrency();
  return (
    <div role="group" aria-label="Report currency" className="currency-switch">
      {REPORT_CURRENCIES.map((c) => (
        <button
          key={c}
          type="button"
          aria-pressed={currency === c}
          className={currency === c ? "selected" : undefined}
          onClick={() => {
            setCurrency(c);
          }}
        >
          {c}
        </button>
      ))}
    </div>
  );
}
