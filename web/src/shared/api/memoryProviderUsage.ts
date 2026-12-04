import { useQuery } from "@tanstack/react-query"

import type { MemoryProviderUsage } from "@/client"
import { apiFetch } from "@/shared/api/client"
import { MEMORY_PROVIDER_USAGE } from "@/shared/api/queryKeys"

// The calls Otari made to memory providers it does not run
// (`/organizations/me/usage/memory-providers`). The server derives the scope
// from the caller's membership; `workspace_id` narrows it and never widens it.
// No previous answer stands in while a new one loads, for the reason the
// savings read gives: a figure under the wrong window reads as that window's.

export interface MemoryProviderUsageFilters {
  start_date: string
  end_date?: string
  /** Narrows to one workspace of the caller's scope. */
  workspace_id?: string
}

export function useMemoryProviderUsage(
  filters: MemoryProviderUsageFilters,
  enabled = true,
) {
  return useQuery({
    queryKey: [MEMORY_PROVIDER_USAGE, filters],
    queryFn: () => {
      const params = new URLSearchParams({ start_date: filters.start_date })
      if (filters.end_date) params.set("end_date", filters.end_date)
      if (filters.workspace_id) {
        params.set("workspace_id", filters.workspace_id)
      }
      return apiFetch<MemoryProviderUsage>(
        `/organizations/me/usage/memory-providers?${params.toString()}`,
      )
    },
    enabled,
    staleTime: 30_000,
  })
}
