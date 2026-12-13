import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"

import type { OrganizationOwnedMemoryProviders } from "@/client"
import { OrganizationOwnedMemoryProvidersSection } from "@/features/memory/OrganizationOwnedMemoryProvidersSection"
import { API_ROOT } from "@/shared/api/client"
import {
  memoryProvider,
  organizationOwnedMemoryProviders,
} from "@/tests/memoryProviders"
import { findRowMenuItem, pressRowAction } from "@/tests/rowMenu"
import { pickOption } from "@/tests/select"

interface Request {
  url: string
  method: string
  body: unknown
}

const OWNED = `${API_ROOT}/organizations/me/memory/providers`

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  })
}

function mockApi(listed: OrganizationOwnedMemoryProviders) {
  const requests: Request[] = []
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const url = String(input)
    const method = (init?.method ?? "GET").toUpperCase()
    const body = init?.body ? JSON.parse(String(init.body)) : undefined
    requests.push({ url, method, body })
    if (!url.startsWith(OWNED)) {
      return jsonResponse({ detail: `unmocked ${method} ${url}` }, 500)
    }
    if (method === "GET") return jsonResponse(listed)
    if (method === "DELETE") return new Response(null, { status: 204 })
    return jsonResponse(
      memoryProvider({ ...(body as object) }),
      method === "POST" ? 201 : 200,
    )
  })
  return requests
}

function renderSection() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  render(
    <QueryClientProvider client={client}>
      <OrganizationOwnedMemoryProvidersSection />
    </QueryClientProvider>,
  )
}

const writes = (requests: Request[]) =>
  requests.filter((request) => request.method !== "GET")

afterEach(() => {
  vi.restoreAllMocks()
})

describe("OrganizationOwnedMemoryProvidersSection", () => {
  it("lists the organization's own providers and who chose each", async () => {
    mockApi(
      organizationOwnedMemoryProviders({
        data: [memoryProvider({ name: "Our memory service", workspaces: 2 })],
      }),
    )
    renderSection()

    const table = await screen.findByRole("grid", { name: "Your providers" })
    const row = within(table).getByRole("row", { name: /Our memory service/ })
    expect(within(row).getByText("2 workspaces")).toBeInTheDocument()
    expect(within(row).getByText("https://memory.example")).toBeInTheDocument()
  })

  it("connects one for the organization alone, never as the default, and says its address must be public", async () => {
    const requests = mockApi(organizationOwnedMemoryProviders())
    renderSection()
    const user = userEvent.setup()

    await user.click(
      await screen.findByRole("button", { name: "Connect provider" }),
    )
    const dialog = await screen.findByRole("dialog", {
      name: "Connect a memory provider",
    })
    expect(
      within(dialog).getByText(/Only this organization and its workspaces/),
    ).toBeInTheDocument()
    expect(
      within(dialog).getByText(/It must reach a public address/),
    ).toBeInTheDocument()
    await user.type(within(dialog).getByLabelText("Name"), "Our memory")
    await user.type(
      within(dialog).getByLabelText("Address"),
      "https://memory.acme.example",
    )
    await pickOption(user, "Where it keeps memory", "Cloud", dialog)
    await user.click(within(dialog).getByRole("button", { name: "Connect" }))

    await waitFor(() =>
      expect(writes(requests)).toEqual([
        {
          url: OWNED,
          method: "POST",
          body: {
            name: "Our memory",
            type: "fake",
            api_base: "https://memory.acme.example",
            api_key: null,
            routing_locality: "cloud",
            enabled: true,
          },
        },
      ]),
    )
  })

  it("does not ask for a public address where the deployment allows private hosts", async () => {
    mockApi(organizationOwnedMemoryProviders({ private_hosts_allowed: true }))
    renderSection()
    const user = userEvent.setup()

    await user.click(
      await screen.findByRole("button", { name: "Connect provider" }),
    )
    const dialog = await screen.findByRole("dialog", {
      name: "Connect a memory provider",
    })
    expect(within(dialog).queryByText(/must reach a public address/)).toBeNull()
  })

  it("while the deployment does not allow them, connects nothing more and still removes one", async () => {
    const requests = mockApi(
      organizationOwnedMemoryProviders({
        allowed: false,
        data: [memoryProvider({ id: "own-1", name: "Our memory service" })],
      }),
    )
    renderSection()
    const user = userEvent.setup()

    expect(
      await screen.findByText(/does not let organizations connect/),
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Connect provider" }),
    ).toBeNull()
    expect(
      screen.getByRole("switch", { name: "Serve with Our memory service" }),
    ).toBeDisabled()
    expect(await findRowMenuItem(user, "Edit Our memory service")).toBeNull()
    await pressRowAction(user, "Remove Our memory service")
    await user.click(
      await screen.findByRole("button", { name: "Remove provider" }),
    )

    await waitFor(() =>
      expect(writes(requests)).toEqual([
        { url: `${OWNED}/own-1`, method: "DELETE", body: undefined },
      ]),
    )
  })
})
