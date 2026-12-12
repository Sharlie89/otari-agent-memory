import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { render, screen, within } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import type { MemoryProviderCallCounts, MemoryProviderUsage } from "@/client"

import { WorkspaceMemoryProviderUsage } from "@/features/memory/WorkspaceMemoryProviderUsage"
import { API_ROOT } from "@/shared/api/client"

const WORKSPACE = "ws-1"

function counts(
  overrides: Partial<MemoryProviderCallCounts> = {},
): MemoryProviderCallCounts {
  return {
    calls: 0,
    outcomes: {},
    failures: 0,
    mean_latency_ms: null,
    max_latency_ms: null,
    cost: null,
    priced_calls: 0,
    unpriced_calls: 0,
    ...overrides,
  }
}

function usage(
  overrides: Partial<MemoryProviderUsage> = {},
): MemoryProviderUsage {
  return {
    start_date: "2026-11-03T00:00:00Z",
    end_date: "2026-12-03T00:00:00Z",
    totals: counts(),
    providers: [],
    ...overrides,
  }
}

function renderSection(answer: MemoryProviderUsage, onExternal: boolean) {
  const urls: string[] = []
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    urls.push(String(input))
    return new Response(JSON.stringify(answer), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })
  })
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <WorkspaceMemoryProviderUsage
        workspaceId={WORKSPACE}
        onExternalProvider={onExternal}
      />
    </QueryClientProvider>,
  )
  return urls
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe("WorkspaceMemoryProviderUsage", () => {
  it("reads this workspace's calls and shows each operation, with no cost where there is no rate", async () => {
    const recall = counts({
      calls: 12,
      outcomes: { ok: 9, timeout: 2, over_budget: 1 },
      failures: 3,
      mean_latency_ms: 240,
      max_latency_ms: 3000,
      unpriced_calls: 9,
    })
    const urls = renderSection(
      usage({
        totals: recall,
        providers: [
          {
            ...recall,
            provider_id: "prov-1",
            provider_name: "Team memory",
            provider_type: "otari-protocol",
            operations: [{ ...recall, operation: "recall" }],
          },
        ],
      }),
      true,
    )

    const table = await screen.findByRole("grid", {
      name: "This workspace's calls to memory providers",
    })
    const row = within(table).getByRole("row", { name: /Team memory/ })
    expect(within(row).getByText("Recall")).toBeInTheDocument()
    expect(
      within(row).getByText("3 (2 timed out, 1 over budget)"),
    ).toBeInTheDocument()
    expect(screen.getByText("No rate set")).toBeInTheDocument()
    expect(urls[0]).toContain(
      `${API_ROOT}/organizations/me/usage/memory-providers?`,
    )
    expect(urls[0]).toContain(`workspace_id=${WORKSPACE}`)
  })

  it("stays out of the way of a workspace on Otari's own memory that never called a provider", async () => {
    const urls = renderSection(usage(), false)

    await vi.waitFor(() => expect(urls).toHaveLength(1))
    expect(
      screen.queryByRole("heading", { name: "Memory provider usage" }),
    ).not.toBeInTheDocument()
  })

  it("prices what has a rate", async () => {
    const priced = counts({
      calls: 4,
      outcomes: { ok: 4 },
      cost: 0.02,
      priced_calls: 4,
    })
    renderSection(
      usage({
        totals: priced,
        providers: [
          {
            ...priced,
            provider_id: "prov-1",
            provider_name: "Team memory",
            provider_type: "otari-protocol",
            operations: [{ ...priced, operation: "add" }],
          },
        ],
      }),
      true,
    )

    expect(await screen.findByText("4 calls priced")).toBeInTheDocument()
    expect(screen.getAllByText("$0.02").length).toBeGreaterThan(0)
  })
})
