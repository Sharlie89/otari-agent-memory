import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { render, screen } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"

import { OrganizationMemoryPage } from "@/features/memory/OrganizationMemoryPage"
import { API_ROOT } from "@/shared/api/client"

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  })
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe("OrganizationMemoryPage", () => {
  it("holds the organization's memory switch", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      expect(String(input)).toBe(`${API_ROOT}/organizations/me/memory`)
      return jsonResponse({
        organization_id: "org-1",
        deployment_enabled: true,
        enabled: true,
      })
    })
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    render(
      <QueryClientProvider client={client}>
        <OrganizationMemoryPage />
      </QueryClientProvider>,
    )

    expect(
      screen.getByRole("heading", { level: 1, name: "Memory" }),
    ).toBeInTheDocument()
    expect(
      await screen.findByRole("switch", { name: "Agent memory" }),
    ).toBeInTheDocument()
  })
})
