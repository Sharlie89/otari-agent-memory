import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"

import type { OrganizationMemoryProvider } from "@/client"
import { OrganizationMemoryProviderSection } from "@/features/memory/OrganizationMemoryProviderSection"
import { API_ROOT } from "@/shared/api/client"
import {
  effectiveProvider,
  organizationMemoryProvider,
  providerOption,
} from "@/tests/memoryProviders"
import { pickOption, selectTrigger } from "@/tests/select"

const URL = `${API_ROOT}/organizations/me/memory/provider`

function mockApi(served: OrganizationMemoryProvider): unknown[] {
  const sent: unknown[] = []
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    expect(String(input)).toBe(URL)
    const body = init?.body ? JSON.parse(String(init.body)) : undefined
    if (body !== undefined) sent.push(body)
    return new Response(JSON.stringify({ ...served, ...body }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })
  })
  return sent
}

async function renderSection(served: OrganizationMemoryProvider) {
  const sent = mockApi(served)
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  render(
    <QueryClientProvider client={client}>
      <OrganizationMemoryProviderSection />
    </QueryClientProvider>,
  )
  await screen.findByRole("switch", { name: "Let workspaces choose" })
  return sent
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe("OrganizationMemoryProviderSection", () => {
  it("names what inheriting gives and where it keeps memory", async () => {
    await renderSection(organizationMemoryProvider())

    expect(selectTrigger("Memory provider")).toHaveTextContent(
      "Deployment default (Otari memory)",
    )
    expect(
      screen.getByText(
        (_, element) =>
          element?.textContent ===
            "Workspaces use Otari memory, the deployment's default." &&
          element.tagName === "SPAN",
      ),
    ).toBeInTheDocument()
    expect(screen.getByText("This deployment")).toBeInTheDocument()
  })

  it("chooses a connected provider with every other setting as it was", async () => {
    const sent = await renderSection(organizationMemoryProvider())

    await pickOption(userEvent.setup(), "Memory provider", "Cloud memory")

    await waitFor(() =>
      expect(sent).toEqual([
        {
          mode: "external",
          provider_id: "prov-cloud",
          workspaces_choose_provider: false,
          allowed_localities: null,
        },
      ]),
    )
  })

  it("keeps a provider its localities leave out listed and not choosable", async () => {
    await renderSection(
      organizationMemoryProvider({
        allowed_localities: ["local"],
        options: [providerOption({ allowed: false })],
      }),
    )
    const user = userEvent.setup()

    await user.click(selectTrigger("Memory provider"))

    expect(
      await screen.findByRole("option", { name: /Cloud memory/ }),
    ).toHaveAttribute("aria-disabled", "true")
  })

  it("narrows the localities, and spells every one as no restriction", async () => {
    const sent = await renderSection(organizationMemoryProvider())

    await userEvent.click(screen.getByRole("checkbox", { name: "Cloud" }))

    await waitFor(() =>
      expect(sent).toEqual([
        expect.objectContaining({ allowed_localities: ["local", "private"] }),
      ]),
    )
  })

  it("keeps the last allowed locality from being cleared", async () => {
    await renderSection(
      organizationMemoryProvider({ allowed_localities: ["local"] }),
    )

    expect(screen.getByRole("checkbox", { name: "Local" })).toBeDisabled()
    expect(screen.getByRole("checkbox", { name: "Cloud" })).not.toBeChecked()
  })

  it("says why memory is off when the selected provider cannot serve", async () => {
    await renderSection(
      organizationMemoryProvider({
        effective: effectiveProvider({
          kind: "external",
          name: "Cloud memory",
          routing_locality: "cloud",
          available: false,
          unavailable_reason: "provider_disabled",
        }),
      }),
    )

    expect(
      screen.getByText(
        /Cloud memory is selected and the operator switched it off/,
      ),
    ).toBeInTheDocument()
  })
})
