import { useState, type SyntheticEvent } from "react";
import {
  useAddToWatchlist,
  useIndexFilings,
  useSyncIssuer,
  useWatchlist,
  type WatchlistItem,
} from "./api";
import { queryState } from "../../shared/asyncState";
import { errorText } from "../../shared/errors";
import { Instant } from "../../shared/ui/Instant";
import { QueryContent } from "../../shared/ui/QuerySection";

function IssuerRow({ item }: { item: WatchlistItem }) {
  const sync = useSyncIssuer();
  const index = useIndexFilings();
  const label = item.name ?? item.label ?? item.ticker ?? item.cik;
  return (
    <tr>
      <td>{label}</td>
      <td>{item.ticker ?? "—"}</td>
      <td>{item.cik}</td>
      <td>{item.last_synced_at ? <Instant value={item.last_synced_at} dateOnly /> : "Never"}</td>
      <td>
        <button
          type="button"
          onClick={() => {
            sync.mutate(item.cik);
          }}
          disabled={sync.isPending}
        >
          {sync.isPending ? "Syncing…" : "Sync SEC data"}
        </button>{" "}
        <button
          type="button"
          onClick={() => {
            index.mutate(item.cik);
          }}
          disabled={index.isPending || !item.last_synced_at}
          title={item.last_synced_at ? undefined : "Sync the issuer first"}
        >
          {index.isPending ? "Indexing…" : "Index latest 10-K/10-Q"}
        </button>
        {sync.isError && (
          <p role="alert" className="error">
            {errorText(sync.error)}
          </p>
        )}
        {index.isError && (
          <p role="alert" className="error">
            {errorText(index.error)}
          </p>
        )}
        {index.data && (
          <p className="muted">
            {index.data.results
              .map(
                (r) => `${r.form} ${r.filed_date}: ${r.status}${r.reason ? ` (${r.reason})` : ""}`,
              )
              .join("; ")}
          </p>
        )}
      </td>
    </tr>
  );
}

export function Watchlist() {
  const watchlist = useWatchlist();
  const add = useAddToWatchlist();
  const [identifier, setIdentifier] = useState("");

  function onSubmit(event: SyntheticEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = identifier.trim();
    if (!value) return;
    const body = /^(CIK)?\d+$/i.test(value) ? { cik: value } : { ticker: value };
    add.mutate(body, {
      onSuccess: () => {
        setIdentifier("");
      },
    });
  }

  return (
    <section aria-labelledby="watchlist-title" className="research-panel">
      <h2 id="watchlist-title">Watchlist</h2>
      <form onSubmit={onSubmit} className="inline-form">
        <label>
          CIK or ticker{" "}
          <input
            value={identifier}
            onChange={(e) => {
              setIdentifier(e.target.value);
            }}
            maxLength={16}
          />
        </label>{" "}
        <button type="submit" disabled={add.isPending}>
          Add issuer
        </button>
      </form>
      {add.isError && (
        <p role="alert" className="error">
          {errorText(add.error)}
        </p>
      )}
      <QueryContent state={queryState(watchlist)} loading={<p>Loading watchlist…</p>}>
        {(items) =>
          items.length === 0 ? (
            <p>No issuers yet. Add one by CIK or ticker.</p>
          ) : (
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr>
                    <th scope="col">Issuer</th>
                    <th scope="col">Ticker</th>
                    <th scope="col">CIK</th>
                    <th scope="col">Last synced</th>
                    <th scope="col">Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((item) => (
                    <IssuerRow key={item.cik} item={item} />
                  ))}
                </tbody>
              </table>
            </div>
          )
        }
      </QueryContent>
    </section>
  );
}
