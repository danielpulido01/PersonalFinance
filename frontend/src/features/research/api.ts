import { useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import type {
  AskRequest,
  SearchResearchFilingsForm,
  WatchlistAdd,
} from "../../api/generated/api.schemas";
import {
  addResearchWatchlistIssuer,
  askResearchQuestion,
  getGetMacroSeriesQueryOptions,
  getGetResearchChunkQueryOptions,
  getGetResearchIssuerFactsQueryOptions,
  getListResearchWatchlistQueryKey,
  getListResearchWatchlistQueryOptions,
  getSearchResearchFilingsQueryOptions,
  indexResearchIssuerFilings,
  syncResearchIssuer,
} from "../../api/generated/research";

export type {
  AnnualValueRead as AnnualValue,
  Calculation as ResearchCalculation,
  ChunkResponse as ChunkDetail,
  Claim as ResearchClaim,
  Evidence as ResearchEvidence,
  IssuerFactsResponse as IssuerFacts,
  MacroObservationsResponse as MacroObservations,
  ResearchAnswer,
  ResearchRunResponse as ResearchRun,
  SearchHitRead as SearchHit,
  SearchResponse,
  WatchlistItem,
} from "../../api/generated/api.schemas";

/** The initial FRED series of the research view (blueprint 5.4). */
export const MACRO_SERIES = ["CPIAUCSL", "FEDFUNDS", "DGS10"] as const;

/** Everything under `/research`. */
const RESEARCH_KEY = ["research"];

export function useWatchlist() {
  return useQuery(getListResearchWatchlistQueryOptions());
}

export function useAddToWatchlist() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: WatchlistAdd) => addResearchWatchlistIssuer(body),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: getListResearchWatchlistQueryKey() }),
  });
}

export function useSyncIssuer() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (cik: string) => syncResearchIssuer(cik),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: RESEARCH_KEY }),
  });
}

export function useIndexFilings() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (cik: string) =>
      indexResearchIssuerFilings(cik, { forms: ["10-K", "10-Q"], limit: 2 }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: RESEARCH_KEY }),
  });
}

/** Annual facts of every synced issuer (issuers never synced are skipped). */
export function useIssuerFacts(ciks: string[]) {
  return useQueries({
    queries: ciks.map((cik) => getGetResearchIssuerFactsQueryOptions(cik)),
  });
}

export function useMacroSeries() {
  return useQueries({
    queries: MACRO_SERIES.map((id) => getGetMacroSeriesQueryOptions(id)),
  });
}

export interface SearchParams {
  q: string;
  cik?: string;
  /** Empty: any form. */
  form?: NonNullable<SearchResearchFilingsForm> | "";
  as_of?: string;
}

export function useFilingSearch(params: SearchParams | null, cursor: string | null) {
  return useQuery(
    getSearchResearchFilingsQueryOptions(
      {
        q: params?.q ?? "",
        cik: params?.cik || null,
        form: params?.form || null,
        as_of: params?.as_of || null,
        limit: 10,
        cursor,
      },
      { query: { enabled: params !== null } },
    ),
  );
}

export function useChunk(chunkId: string) {
  return useQuery(getGetResearchChunkQueryOptions(chunkId));
}

/** Ask a grounded, public-only research question (POST /research/ask). */
export function useAskResearch() {
  return useMutation({
    mutationFn: (body: AskRequest) => askResearchQuestion(body),
  });
}
