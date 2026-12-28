import { useState, type SyntheticEvent } from "react";
import {
  useAskResearch,
  type ResearchAnswer,
  type ResearchCalculation,
  type ResearchClaim,
  type ResearchEvidence,
  type WatchlistItem,
} from "./api";
import { errorText } from "../../shared/errors";
import { formatDecimal } from "../../shared/format/money";
import { isSecUrl } from "./format";

/**
 * Question box + grounded answer. Every claim lists the IDs of the public sources (and
 * deterministic calculations) it rests on; each citation expands to its provenance. Filing
 * text and model output are rendered only as escaped React text, never as HTML.
 */

const MODE_LABEL: Record<ResearchAnswer["mode"], string> = {
  model: "Model answer (validated against cited sources)",
  template: "Deterministic answer from structured facts",
  evidence: "Cited evidence only (no generated answer)",
  abstention: "No answer (abstained)",
};

function isFredUrl(url: string): boolean {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" && parsed.hostname === "fred.stlouisfed.org";
  } catch {
    return false;
  }
}

function SourceUrl({ url }: { url: string | null | undefined }) {
  if (!url) return null;
  if (!isSecUrl(url) && !isFredUrl(url)) return <span className="muted">{url}</span>;
  return (
    <a href={url} target="_blank" rel="noopener noreferrer">
      Source
    </a>
  );
}

function EvidenceDetail({ ev }: { ev: ResearchEvidence }) {
  if (ev.kind === "macro_observation") {
    return (
      <dl className="citation-detail">
        <dt>Series</dt>
        <dd>{ev.series_id}</dd>
        <dt>Observation date</dt>
        <dd>{ev.observation_date}</dd>
        <dt>Vintage (realtime start)</dt>
        <dd>{ev.vintage_date}</dd>
        <dt>Value</dt>
        <dd>
          {ev.value === null || ev.value === undefined ? "missing" : formatDecimal(ev.value)}{" "}
          {ev.unit ?? ""}
        </dd>
        <dd>
          <SourceUrl url={ev.source_url} />
        </dd>
      </dl>
    );
  }
  return (
    <dl className="citation-detail">
      <dt>Issuer</dt>
      <dd>
        {ev.issuer_name ?? "Unknown issuer"} {ev.cik ? `(CIK ${ev.cik})` : ""}
      </dd>
      <dt>Filing</dt>
      <dd>
        {ev.form} · accession {ev.accession} · filed {ev.filed_date}
      </dd>
      {ev.kind === "fact" ? (
        <>
          <dt>Fact</dt>
          <dd>
            {ev.tag} · period {ev.period_start} to {ev.period_end} ·{" "}
            {ev.value === null || ev.value === undefined ? "missing" : formatDecimal(ev.value)}{" "}
            {ev.unit ?? ""}
          </dd>
        </>
      ) : (
        <>
          <dt>Section</dt>
          <dd>
            {ev.section_title ?? ev.section ?? "Front matter"}
            {ev.quote_start !== null && ev.quote_start !== undefined
              ? ` · characters ${String(ev.quote_start)}–${String(ev.quote_end ?? "")}`
              : ""}
          </dd>
          {ev.quote ? <blockquote className="excerpt">{ev.quote}</blockquote> : null}
        </>
      )}
      <dd>
        <SourceUrl url={ev.source_url} />
      </dd>
    </dl>
  );
}

function Citation({ ev }: { ev: ResearchEvidence }) {
  const [open, setOpen] = useState(false);
  return (
    <li className="citation">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => {
          setOpen((v) => !v);
        }}
      >
        [{ev.source_id}] {ev.title}
      </button>
      {open && <EvidenceDetail ev={ev} />}
    </li>
  );
}

function CalculationLine({ calc }: { calc: ResearchCalculation }) {
  return (
    <li>
      [{calc.calculation_id}] {calc.description}: {calc.formula} = {formatDecimal(calc.result)}{" "}
      {calc.unit}
    </li>
  );
}

function ClaimItem({
  claim,
  sources,
  calcs,
}: {
  claim: ResearchClaim;
  sources: Map<string, ResearchEvidence>;
  calcs: Map<string, ResearchCalculation>;
}) {
  return (
    <li className="claim">
      <p>{claim.text}</p>
      <p className="muted">
        Sources: {claim.source_ids.join(", ")}
        {claim.calculation_ids?.length
          ? ` · Calculations: ${claim.calculation_ids.join(", ")}`
          : ""}
      </p>
      <ul className="citations" aria-label={`Citations for ${claim.claim_id}`}>
        {claim.source_ids.map((id) => {
          const ev = sources.get(id);
          return ev ? <Citation key={id} ev={ev} /> : <li key={id}>Unknown source {id}</li>;
        })}
      </ul>
      {claim.calculation_ids?.length ? (
        <ul className="calculations">
          {claim.calculation_ids.map((id) => {
            const calc = calcs.get(id);
            return calc ? <CalculationLine key={id} calc={calc} /> : null;
          })}
        </ul>
      ) : null}
    </li>
  );
}

export function AnswerView({ answer }: { answer: ResearchAnswer }) {
  const sources = new Map(answer.evidence.map((e) => [e.source_id, e]));
  const calcs = new Map(answer.calculations.map((c) => [c.calculation_id, c]));
  return (
    <div className="research-answer" aria-label="Research answer">
      <p>
        <span className="badge">{MODE_LABEL[answer.mode]}</span> · as of {answer.as_of_date}
      </p>
      {answer.status === "abstained" && (
        <p role="status" className="abstention">
          <strong>No answer.</strong>{" "}
          {answer.abstention_reason ?? "The question cannot be answered from public evidence."}
        </p>
      )}
      {answer.claims.length > 0 && (
        <ol className="claims" aria-label="Claims">
          {answer.claims.map((claim) => (
            <ClaimItem key={claim.claim_id} claim={claim} sources={sources} calcs={calcs} />
          ))}
        </ol>
      )}
      {answer.mode === "evidence" && (
        <>
          <p>No generated answer. The most relevant cited passages:</p>
          <ul className="citations" aria-label="Cited evidence">
            {answer.evidence.map((ev) => (
              <Citation key={ev.source_id} ev={ev} />
            ))}
          </ul>
        </>
      )}
      {answer.limitations.length > 0 && (
        <section aria-label="Limitations">
          <h3>Limitations</h3>
          <ul>
            {answer.limitations.map((item, i) => (
              <li key={i}>{item}</li>
            ))}
          </ul>
        </section>
      )}
      {answer.model.rejected_reason && (
        <p className="muted">Model not used: {answer.model.rejected_reason}</p>
      )}
    </div>
  );
}

export function AskResearch({ issuers }: { issuers: WatchlistItem[] }) {
  const [question, setQuestion] = useState("");
  const [cik, setCik] = useState("");
  const [asOf, setAsOf] = useState("");
  const ask = useAskResearch();

  function onSubmit(event: SyntheticEvent<HTMLFormElement>) {
    event.preventDefault();
    const q = question.trim();
    if (q.length < 3) return;
    ask.mutate({
      question: q,
      scope: "public_research",
      use_model: true,
      ...(cik ? { cik } : {}),
      ...(asOf ? { as_of: asOf } : {}),
    });
  }

  return (
    <section aria-labelledby="ask-title" className="research-panel panel-ask">
      <h2 id="ask-title">Ask a research question</h2>
      <p className="muted">
        Answers use only public SEC and FRED data with citations. Numbers come from reported facts
        and deterministic calculations; when the evidence is insufficient the assistant abstains.
      </p>
      <form onSubmit={onSubmit} className="inline-form ask-form" aria-label="Ask form">
        <label>
          Research question{" "}
          <textarea
            value={question}
            maxLength={500}
            rows={2}
            onChange={(e) => {
              setQuestion(e.target.value);
            }}
          />
        </label>{" "}
        <label>
          About issuer{" "}
          <select
            value={cik}
            onChange={(e) => {
              setCik(e.target.value);
            }}
          >
            <option value="">Detect from question</option>
            {issuers.map((i) => (
              <option key={i.cik} value={i.cik}>
                {i.name ?? i.ticker ?? i.cik}
              </option>
            ))}
          </select>
        </label>{" "}
        <label>
          Answer as of{" "}
          <input
            type="date"
            value={asOf}
            onChange={(e) => {
              setAsOf(e.target.value);
            }}
          />
        </label>{" "}
        <button type="submit" className="btn-primary" disabled={ask.isPending}>
          Ask
        </button>
      </form>
      {ask.isPending && <p>Retrieving evidence…</p>}
      {ask.isError && (
        <p role="alert" className="error">
          {errorText(ask.error)}
        </p>
      )}
      {ask.data && <AnswerView answer={ask.data.answer} />}
    </section>
  );
}
