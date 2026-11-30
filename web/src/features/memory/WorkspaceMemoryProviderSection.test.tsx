import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"

import type { WorkspaceMemoryProvider } from "@/client"
import { WorkspaceMemoryProviderSection } from "@/features/memory/WorkspaceMemoryProviderSection"
import { API_ROOT } from "@/shared/api/client"
import {
  effectiveProvider,
  NO_SWITCHES,
  workspaceMemoryProvider,
} from "@/tests/memoryProviders"
import { pickOption, selectTrigger } from "@/tests/select"

const WORKSPACE = "ws-1"
const URL = `${API_ROOT}/workspaces/${WORKSPACE}/memory/provider`

const ON_CLOUD = effectiveProvider({
  kind: "external",
  provider_id: "prov-cloud",
  name: "Cloud memory",
  type: "fake",
  routing_locality: "cloud",
  source: "workspace",
  capabilities: ["search_filters"],
})

function mockApi(served: WorkspaceMemoryProvider): unknown[] {
  const sent: unknown[] = []
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    expect(String(input)).toBe(URL)
    const body = init?.body ? JSON.parse(String(init.body)) : undefined
    if (body !== undefined) sent.push(body)
    return new Response(JSON.stringify(served), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })
  })
  return sent
}

function renderSection(current: WorkspaceMemoryProvider, canManage = true) {
  const sent = mockApi(current)
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  render(
    <QueryClientProvider client={client}>
      <WorkspaceMemoryProviderSection
        workspaceId={WORKSPACE}
        current={current}
        canManage={canManage}
      />
    </QueryClientProvider>,
  )
  return sent
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe("WorkspaceMemoryProviderSection", () => {
  it("shows the organization's choice and keeps the picker shut while the organization chooses", () => {
    renderSection(workspaceMemoryProvider())

    const picker = selectTrigger("Memory provider")
    expect(picker).toHaveTextContent("Organization's choice (Otari memory)")
    expect(picker).toBeDisabled()
    expect(
      screen.getByText(
        /This organization chooses the provider for every workspace/,
      ),
    ).toBeInTheDocument()
  })

  it("picks a provider of its own where the organization lets it", async () => {
    const sent = renderSection(workspaceMemoryProvider({ may_choose: true }))

    await pickOption(userEvent.setup(), "Memory provider", "Cloud memory")

    await waitFor(() =>
      expect(sent).toEqual([{ mode: "external", provider_id: "prov-cloud" }]),
    )
  })

  it("says when a choice of its own no longer applies", () => {
    renderSection(
      workspaceMemoryProvider({
        mode: "external",
        provider_id: "prov-cloud",
        effective: effectiveProvider({ workspace_choice_ignored: true }),
      }),
    )

    expect(
      screen.getByText(/now chooses for every workspace/),
    ).toBeInTheDocument()
  })

  it("saves the provider's own settings as the kinds it declared", async () => {
    const sent = renderSection(
      workspaceMemoryProvider({
        mode: "external",
        provider_id: "prov-cloud",
        may_choose: true,
        effective: ON_CLOUD,
        settings: { top_k: 5, namespace: "" },
        settings_fields: [
          {
            name: "top_k",
            label: "Results",
            kind: "integer",
            default: 5,
            description: "",
            minimum: 1,
            maximum: 50,
            choices: [],
          },
          {
            name: "namespace",
            label: "Namespace",
            kind: "string",
            default: "",
            description: "",
            minimum: null,
            maximum: null,
            choices: [],
          },
        ],
        supported_switches: NO_SWITCHES,
      }),
    )
    const user = userEvent.setup()
    const save = screen.getByRole("button", { name: "Save provider settings" })
    expect(save).toBeDisabled()

    const results = screen.getByLabelText("Results")
    await user.clear(results)
    await user.type(results, "99")
    expect(await screen.findByText("Between 1 and 50.")).toBeInTheDocument()
    expect(save).toBeDisabled()

    await user.clear(results)
    await user.type(results, "12")
    await user.type(screen.getByLabelText("Namespace"), "team")
    await user.click(save)

    await waitFor(() =>
      expect(sent).toEqual([
        {
          mode: "external",
          provider_id: "prov-cloud",
          settings: { top_k: 12, namespace: "team" },
        },
      ]),
    )
  })

  it("lists what a connected provider can do, and where it keeps memory", () => {
    renderSection(workspaceMemoryProvider({ effective: ON_CLOUD }))

    expect(
      screen.getByRole("list", { name: "What it can do" }),
    ).toHaveTextContent("Search filters")
    expect(screen.getByText("Cloud")).toBeInTheDocument()
  })

  it("says a pinned workspace stays where its memory is, and lets it keep the pin or inherit, nothing else", async () => {
    const sent = renderSection(
      workspaceMemoryProvider({
        mode: "builtin",
        pinned: true,
        effective: effectiveProvider({ source: "workspace" }),
        organization_provider: ON_CLOUD,
      }),
    )
    const user = userEvent.setup()

    expect(
      screen.getByText(/This workspace was kept on Otari memory/),
    ).toBeInTheDocument()
    const picker = selectTrigger("Memory provider")
    expect(picker).toBeEnabled()
    await user.click(picker)
    expect(
      await screen.findByRole("option", { name: /^Cloud memory/ }),
    ).toHaveAttribute("aria-disabled", "true")
    await user.click(
      screen.getByRole("option", { name: /Organization's choice/ }),
    )

    await waitFor(() =>
      expect(sent).toEqual([{ mode: "inherit", provider_id: null }]),
    )
  })

  it("offers a setting that takes only some values as a choice among them", async () => {
    const sent = renderSection(
      workspaceMemoryProvider({
        effective: ON_CLOUD,
        settings: { search_method: "hybrid" },
        settings_fields: [
          {
            name: "search_method",
            label: "Search method",
            kind: "string",
            default: "hybrid",
            description: "",
            minimum: null,
            maximum: null,
            choices: ["keyword", "vector", "hybrid"],
          },
        ],
      }),
    )
    const user = userEvent.setup()

    await pickOption(user, "Search method", "vector")
    await user.click(
      screen.getByRole("button", { name: "Save provider settings" }),
    )

    await waitFor(() =>
      expect(sent).toEqual([
        {
          mode: "inherit",
          provider_id: null,
          settings: { search_method: "vector" },
        },
      ]),
    )
  })
})
