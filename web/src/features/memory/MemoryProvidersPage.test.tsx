import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"

import type {
  MemoryProvider,
  MemoryProviderImpact,
  MemoryProviderType,
} from "@/client"
import { MemoryProvidersPage } from "@/features/memory/MemoryProvidersPage"
import { API_ROOT } from "@/shared/api/client"
import { DeploymentProvider } from "@/shared/hooks/useDeployment"
import { bootstrap } from "@/tests/fixtures"
import {
  memoryProvider,
  memoryProviderImpact,
  memoryProviderType,
} from "@/tests/memoryProviders"
import { renderWithRouter } from "@/tests/router"
import { pressRowAction } from "@/tests/rowMenu"
import { pickOption } from "@/tests/select"

interface Request {
  url: string
  method: string
  body: unknown
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  })
}

function mockApi(
  opts: {
    granted?: boolean
    rows?: MemoryProvider[]
    types?: MemoryProviderType[]
    testAnswer?: unknown
    impact?: MemoryProviderImpact
  } = {},
) {
  const granted = opts.granted ?? true
  const rows = opts.rows ?? [memoryProvider()]
  const types = opts.types ?? [memoryProviderType()]
  const requests: Request[] = []

  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const url = String(input)
    const method = (init?.method ?? "GET").toUpperCase()
    const body = init?.body ? JSON.parse(String(init.body)) : undefined
    requests.push({ url, method, body })

    if (url.includes(`${API_ROOT}/admin/access`)) {
      return jsonResponse({ granted })
    }
    if (url.includes(`${API_ROOT}/memory/providers`)) {
      if (url.endsWith("/default/impact")) {
        return jsonResponse(opts.impact ?? memoryProviderImpact())
      }
      if (url.endsWith("/test")) {
        return jsonResponse(
          opts.testAnswer ?? { ok: true, capabilities: [], message: null },
        )
      }
      if (method === "GET") return jsonResponse({ data: rows, types })
      if (method === "DELETE") return new Response(null, { status: 204 })
      return jsonResponse(
        memoryProvider({ ...(body as object) }),
        method === "POST" ? 201 : 200,
      )
    }
    return jsonResponse({ detail: `unmocked ${method} ${url}` }, 500)
  })
  return requests
}

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return renderWithRouter(
    <DeploymentProvider value={bootstrap()}>
      <QueryClientProvider client={client}>
        <MemoryProvidersPage />
      </QueryClientProvider>
    </DeploymentProvider>,
    { url: "/admin/memory-providers" },
  )
}

const writes = (requests: Request[]) =>
  requests.filter(
    (request) =>
      request.url.includes("/memory/providers") &&
      request.method !== "GET" &&
      !request.url.endsWith("/impact"),
  )

afterEach(() => {
  vi.restoreAllMocks()
})

describe("MemoryProvidersPage", () => {
  it("lists each provider by name, locality, address, key and what it can do", async () => {
    mockApi({
      rows: [memoryProvider({ is_default: true, organizations: 2 })],
    })
    await renderPage()

    const table = await screen.findByRole("grid", { name: "Memory providers" })
    const row = await within(table).findByRole("row", { name: /Cloud memory/ })
    expect(within(row).getByText("Default")).toBeInTheDocument()
    expect(within(row).getByText("Cloud")).toBeInTheDocument()
    expect(within(row).getByText("https://memory.example")).toBeInTheDocument()
    expect(within(row).getByText("Search filters")).toBeInTheDocument()
    expect(within(row).getByText("2 organizations")).toBeInTheDocument()
    expect(
      screen.getByText(/Organizations that inherit use the default provider/),
    ).toBeInTheDocument()
  })

  it("refuses a caller who does not operate the deployment without asking for the list", async () => {
    const requests = mockApi({ granted: false })
    await renderPage()

    expect(
      await screen.findByText("Memory providers are not available to you"),
    ).toBeInTheDocument()
    expect(
      requests.filter((request) => request.url.includes("/memory/providers")),
    ).toEqual([])
  })

  it("says every workspace uses Otari's own memory while nothing is connected", async () => {
    mockApi({ rows: [], types: [] })
    await renderPage()

    expect(
      await screen.findByText(
        /This build has no memory provider types to connect/,
      ),
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Connect provider" }),
    ).toBeNull()
  })

  it("connects a provider with the locality its operator declares", async () => {
    const requests = mockApi({ rows: [] })
    await renderPage()
    const user = userEvent.setup()

    await user.click(
      (await screen.findAllByRole("button", { name: "Connect provider" }))[0],
    )
    const dialog = await screen.findByRole("dialog", {
      name: "Connect a memory provider",
    })
    await user.type(within(dialog).getByLabelText("Name"), " Team memory ")
    await user.type(
      within(dialog).getByLabelText("Address"),
      "https://memory.example",
    )
    await user.type(within(dialog).getByLabelText("API key"), "mem-key-1234")
    await user.click(within(dialog).getByRole("button", { name: "Connect" }))
    expect(
      await within(dialog).findByText("Say where it keeps memory."),
    ).toBeInTheDocument()
    await pickOption(user, "Where it keeps memory", "Private network", dialog)
    await user.click(within(dialog).getByRole("button", { name: "Connect" }))

    await waitFor(() =>
      expect(writes(requests)).toEqual([
        {
          url: `${API_ROOT}/memory/providers`,
          method: "POST",
          body: {
            name: "Team memory",
            type: "fake",
            api_base: "https://memory.example",
            api_key: "mem-key-1234",
            routing_locality: "private",
            enabled: true,
            is_default: false,
          },
        },
      ]),
    )
  })

  it("sends the options of a type that takes them once they read as one JSON object", async () => {
    const requests = mockApi({
      rows: [],
      types: [
        memoryProviderType({
          type: "mcp",
          label: "MCP memory server",
          takes_options: true,
        }),
      ],
    })
    await renderPage()
    const user = userEvent.setup()

    await user.click(
      (await screen.findAllByRole("button", { name: "Connect provider" }))[0],
    )
    const dialog = await screen.findByRole("dialog", {
      name: "Connect a memory provider",
    })
    await user.type(within(dialog).getByLabelText("Name"), "Graph memory")
    await user.type(
      within(dialog).getByLabelText("Address"),
      "https://memory.example/mcp",
    )
    await pickOption(user, "Where it keeps memory", "Private network", dialog)
    const options = within(dialog).getByLabelText("Options")
    await user.type(options, "not json")
    await user.click(within(dialog).getByRole("button", { name: "Connect" }))
    expect(
      await within(dialog).findByText("Options are one JSON object."),
    ).toBeInTheDocument()
    expect(writes(requests)).toEqual([])

    await user.clear(options)
    await user.type(options, '{{"auth_header": "X-Api-Key"}')
    await user.click(within(dialog).getByRole("button", { name: "Connect" }))

    await waitFor(() =>
      expect(writes(requests)).toEqual([
        {
          url: `${API_ROOT}/memory/providers`,
          method: "POST",
          body: {
            name: "Graph memory",
            type: "mcp",
            api_base: "https://memory.example/mcp",
            api_key: null,
            routing_locality: "private",
            options: { auth_header: "X-Api-Key" },
            enabled: true,
            is_default: false,
          },
        },
      ]),
    )
  })

  it("switches a provider off through a patch of its own row", async () => {
    const requests = mockApi()
    await renderPage()

    await userEvent.click(
      await screen.findByRole("switch", { name: "Serve with Cloud memory" }),
    )

    await waitFor(() =>
      expect(writes(requests)).toEqual([
        {
          url: `${API_ROOT}/memory/providers/prov-cloud`,
          method: "PATCH",
          body: { enabled: false },
        },
      ]),
    )
  })

  it("tests a provider's connection and says what came of it", async () => {
    const requests = mockApi({
      testAnswer: {
        ok: false,
        capabilities: [],
        message: "The provider did not answer in time.",
      },
    })
    await renderPage()
    const user = userEvent.setup()
    await screen.findByRole("grid", { name: "Memory providers" })

    await pressRowAction(user, "Test Cloud memory")

    expect(
      await screen.findByText("The provider did not answer in time."),
    ).toBeInTheDocument()
    expect(writes(requests).map((request) => request.url)).toEqual([
      `${API_ROOT}/memory/providers/prov-cloud/test`,
    ])
  })

  it("edits a provider, keeping its key and its address out of the patch when untouched", async () => {
    const requests = mockApi()
    await renderPage()
    const user = userEvent.setup()
    await screen.findByRole("grid", { name: "Memory providers" })

    await pressRowAction(user, "Edit Cloud memory")
    const dialog = await screen.findByRole("dialog", {
      name: "Edit Cloud memory",
    })
    expect(within(dialog).getByLabelText("API key")).toHaveAttribute(
      "placeholder",
      "Leave blank to keep ••••9876",
    )
    await user.clear(within(dialog).getByLabelText("Name"))
    await user.type(within(dialog).getByLabelText("Name"), "Team memory")
    await user.click(within(dialog).getByRole("button", { name: "Save" }))

    await waitFor(() =>
      expect(writes(requests)).toEqual([
        {
          url: `${API_ROOT}/memory/providers/prov-cloud`,
          method: "PATCH",
          body: {
            name: "Team memory",
            routing_locality: "cloud",
          },
        },
      ]),
    )
  })

  it("makes a provider the default only once the move it causes is confirmed", async () => {
    const requests = mockApi()
    await renderPage()
    const user = userEvent.setup()
    await screen.findByRole("grid", { name: "Memory providers" })

    await pressRowAction(user, "Make Cloud memory the default")

    const dialog = await screen.findByRole("alertdialog", {
      name: "Make Cloud memory the default?",
    })
    expect(
      within(dialog).getByText(/3 workspaces in 1 organization would switch/),
    ).toBeInTheDocument()
    expect(writes(requests)).toEqual([])
    await user.click(
      within(dialog).getByRole("radio", { name: /Every workspace/ }),
    )
    await user.click(
      within(dialog).getByRole("button", { name: "Apply the change" }),
    )

    await waitFor(() =>
      expect(writes(requests)).toEqual([
        {
          url: `${API_ROOT}/memory/providers/prov-cloud`,
          method: "PATCH",
          body: { is_default: true, moves: "all" },
        },
      ]),
    )
    expect(
      requests.find((request) => request.url.endsWith("/default/impact"))?.body,
    ).toEqual({ provider_id: "prov-cloud" })
  })

  it("changes the default at once where it moves nothing", async () => {
    const requests = mockApi({
      rows: [memoryProvider({ is_default: true })],
      impact: memoryProviderImpact({
        organizations: 0,
        workspaces: 0,
        workspaces_with_memory: 0,
        groups: [],
        requires_confirmation: false,
      }),
    })
    await renderPage()
    const user = userEvent.setup()
    await screen.findByRole("grid", { name: "Memory providers" })

    await pressRowAction(user, "Stop using Cloud memory as the default")

    await waitFor(() =>
      expect(writes(requests)).toEqual([
        {
          url: `${API_ROOT}/memory/providers/prov-cloud`,
          method: "PATCH",
          body: { is_default: false },
        },
      ]),
    )
    expect(
      requests.find((request) => request.url.endsWith("/default/impact"))?.body,
    ).toEqual({ provider_id: null })
  })
})
