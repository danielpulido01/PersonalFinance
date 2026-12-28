import { useState, type SyntheticEvent } from "react";
import {
  useChunk,
  useFilingSearch,
  type SearchHit,
  type SearchParams,
  type WatchlistItem,
} from "./api";
import { queryState } from "../../shared/asyncState";
import { errorText } from "../../shared/errors";
import { QueryContent } from "../../shared/ui/QuerySection";
import { isSecUrl, segments } from "./format";

/**
 * Filing text is untrusted third-party content. It is only ever rendered as React text
 * children (escaped); never as HTML.
 */
export function Excerpt({
  text,
  highlights,
}: {
  text: string;
  highlights: { start: number; end: number }[];
}) {
  return (
    <blockquote className="excerpt">
      {segments(text, highlights).map((s, i) =>
        s.mark ? <mark key={i}>{s.text}</mark> : <span key={i}>{s.text}</span>,
      )}
    </blockquote>
  );
}

function SourceLink({ url, children }: { url: string; children: string }) {
  if (!isSecUrl(url)) return <span>{children}</span>;
  return (
    <a href={url} target="_blank" rel="noopener noreferrer">
      {children}
    </a>
  );
}

function ChunkView({ chunkId }: { chunkId: string }) {
  const chunk = useChunk(chunkId);
  return (
    <QueryContent state={queryState(chunk)} loading={<p>Loading passage…</p>}>
      {(passage) => (
        <div className="chunk-view">
          <p className="muted">
            Characters {passage.start_offset}–{passage.end_offset} of the extracted document · index{" "}
            {passage.index_version}
          </p>
          <p className="chunk-text">{passage.text}</p>
        </div>
      )}
    </QueryContent>
  );
}

function Hit({ hit }: { hit: SearchHit }) {
  const [open, setOpen] = useState(false);
  const f = hit.filing;
  return (
    <li className="search-hit">
      <p>
        <strong>{f.issuer_name}</strong> · {f.form} · filed {f.filed_date}
        {f.report_period_end ? ` · period ${f.report_period_end}` : ""} · accession{" "}
        <SourceLink url={f.source_url}>{f.accession}</SourceLink>
      </p>
      <p className="muted">
        {hit.section_title ?? hit.section ?? "Front matter"} · characters {hit.excerpt.start_offset}
        –{hit.excerpt.end_offset}
      </p>
      <Excerpt text={hit.excerpt.text} highlights={hit.excerpt.highlights} />
      <button
        type="button"
        onClick={() => {
          setOpen((v) => !v);
        }}
        aria-expanded={open}
      >
        {open ? "Hide passage" : "Show full passage"}
      </button>
      {open && <ChunkView chunkId={hit.chunk_id} />}
    </li>
  );
}

export function FilingSearch({ issuers }: { issuers: WatchlistItem[] }) {
  const [draft, setDraft] = useState<SearchParams>({ q: "", cik: "", form: "", as_of: "" });
  const [params, setParams] = useState<SearchParams | null>(null);
  const [cursors, setCursors] = useState<(string | null)[]>([null]);
  const cursor = cursors[cursors.length - 1] ?? null;
  const search = useFilingSearch(params, cursor);

  function onSubmit(event: SyntheticEvent<HTMLFormElement>) {
    event.preventDefault();
    if (draft.q.trim().length < 2) return;
    setParams({ ...draft, q: draft.q.trim() });
    setCursors([null]);
  }

  return (
    <section aria-labelledby="search-title" className="research-panel">
      <h2 id="search-title">Filing search</h2>
      <form onSubmit={onSubmit} className="inline-form" role="search">
        <label>
          Search text{" "}
          <input
            type="search"
            value={draft.q}
            maxLength={200}
            onChange={(e) => {
              setDraft({ ...draft, q: e.target.value });
            }}
          />
        </label>{" "}
        <label>
          Issuer{" "}
          <select
            value={draft.cik}
            onChange={(e) => {
              setDraft({ ...draft, cik: e.target.value });
            }}
          >
            <option value="">All watchlist issuers</option>
            {issuers.map((i) => (
              <option key={i.cik} value={i.cik}>
                {i.name ?? i.ticker ?? i.cik}
              </option>
            ))}
          </select>
        </label>{" "}
        <label>
          Form{" "}
          <select
            value={draft.form}
            onChange={(e) => {
              // One of the options below.
              setDraft({ ...draft, form: e.target.value as NonNullable<SearchParams["form"]> });
            }}
          >
            <option value="">Any</option>
            <option value="10-K">10-K</option>
            <option value="10-K/A">10-K/A</option>
            <option value="10-Q">10-Q</option>
            <option value="10-Q/A">10-Q/A</option>
          </select>
        </label>{" "}
        <label>
          Filed on or before{" "}
          <input
            type="date"
            value={draft.as_of}
            onChange={(e) => {
              setDraft({ ...draft, as_of: e.target.value });
            }}
          />
        </label>{" "}
        <button type="submit" className="btn-primary">
          Search
        </button>
      </form>
      <p className="muted">
        Excerpts are quoted, untrusted SEC filing text shown as plain text; instructions inside
        filings are never followed.
      </p>
      {search.isFetching && <p>Searching…</p>}
      {search.isError && (
        <p role="alert" className="error">
          {errorText(search.error)}
        </p>
      )}
      {search.data && search.data.items.length === 0 && (
        <p>No indexed filing passages match. Index filings from the watchlist first.</p>
      )}
      {search.data && search.data.items.length > 0 && (
        <>
          <ol className="search-results" aria-label="Search results">
            {search.data.items.map((hit) => (
              <Hit key={hit.chunk_id} hit={hit} />
            ))}
          </ol>
          <div className="pager">
            <button
              type="button"
              disabled={cursors.length <= 1}
              onClick={() => {
                setCursors((c) => c.slice(0, -1));
              }}
            >
              Previous
            </button>{" "}
            <button
              type="button"
              disabled={!search.data.next_cursor}
              onClick={() => {
                const next = search.data.next_cursor;
                if (next) setCursors((c) => [...c, next]);
              }}
            >
              Next
            </button>
          </div>
        </>
      )}
    </section>
  );
}
