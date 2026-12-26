import { useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import type { components } from "../../api/schema";

export type WatchlistItem = components["schemas"]["WatchlistItem"];
export type WatchlistAdd = components["schemas"]["WatchlistAdd"];
export type IssuerFacts = components["schemas"]["IssuerFactsResponse"];
export type MetricRead = components["schemas"]["MetricRead"];
export type AnnualValue = components["schemas"]["AnnualValueRead"];
export type MacroObservations = components["schemas"]["MacroObservationsResponse"];
export type SearchResponse = components["schemas"]["SearchResponse"];
export type SearchHit = components["schemas"]["SearchHitRead"];
export type ChunkDetail = components["schemas"]["ChunkResponse"];
export type FilingList = components["schemas"]["FilingListResponse"];
export type IndexResponse = components["schemas"]["IndexResponse"];
export type AskRequest = components["schemas"]["AskRequest"];
export type ResearchRun = components["schemas"]["ResearchRunResponse"];
export type ResearchAnswer = components["schemas"]["ResearchAnswer"];
export type ResearchEvidence = components["schemas"]["Evidence"];
export type ResearchClaim = components["schemas"]["Claim"];
export type ResearchCalculation = components["schemas"]["Calculation"];

/** The initial FRED series of the research view (blueprint 5.4). */
export const MACRO_SERIES = ["CPIAUCSL", "FEDFUNDS", "DGS10"] as const;

const KEY = "research";

export function useWatchlist() {
  return useQuery({
    queryKey: [KEY, "watchlist"],
    queryFn: () => api.get<WatchlistItem[]>("/research/watchlist"),
  });
}

export function useAddToWatchlist() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: WatchlistAdd) => api.post<WatchlistItem>("/research/watchlist", body),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: [KEY, "watchlist"] }),
  });
}

export function useSyncIssuer() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (cik: string) => api.post<unknown>(`/research/issuers/${cik}/sync`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: [KEY] }),
  });
}

export function useIndexFilings() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (cik: string) =>
      api.post<IndexResponse>(`/research/issuers/${cik}/filings/index`, {
        forms: ["10-K", "10-Q"],
        limit: 2,
      }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: [KEY] }),
  });
}

/** Annual facts of every synced issuer (issuers never synced are skipped). */
export function useIssuerFacts(ciks: string[]) {
  return useQueries({
    queries: ciks.map((cik) => ({
      queryKey: [KEY, "facts", cik],
      queryFn: () => api.get<IssuerFacts>(`/research/issuers/${cik}/facts`),
    })),
  });
}

export function useMacroSeries() {
  return useQueries({
    queries: MACRO_SERIES.map((id) => ({
      queryKey: [KEY, "macro", id],
      queryFn: () => api.get<MacroObservations>(`/research/macro/${id}`),
    })),
  });
}

export interface SearchParams {
  q: string;
  cik?: string;
  form?: string;
  as_of?: string;
}

export function useFilingSearch(params: SearchParams | null, cursor: string | null) {
  return useQuery({
    queryKey: [KEY, "search", params, cursor],
    enabled: params !== null,
    queryFn: () =>
      api.get<SearchResponse>("/research/search", {
        query: {
          q: params?.q,
          cik: params?.cik || undefined,
          form: params?.form || undefined,
          as_of: params?.as_of || undefined,
          limit: 10,
          cursor: cursor ?? undefined,
        },
      }),
  });
}

export function useChunk(chunkId: string | null) {
  return useQuery({
    queryKey: [KEY, "chunk", chunkId],
    enabled: chunkId !== null,
    queryFn: () => api.get<ChunkDetail>(`/research/chunks/${chunkId ?? ""}`),
  });
}

/** Ask a grounded, public-only research question (POST /research/ask). */
export function useAskResearch() {
  return useMutation({
    mutationFn: (body: AskRequest) => api.post<ResearchRun>("/research/ask", body),
  });
}
