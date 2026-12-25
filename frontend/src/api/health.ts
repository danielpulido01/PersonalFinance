import { useQuery } from "@tanstack/react-query";
import { api } from "./client";
import type { components } from "./schema";

export type Health = components["schemas"]["HealthResponse"];

export function useHealth() {
  return useQuery({ queryKey: ["health"], queryFn: () => api.get<Health>("/health") });
}
