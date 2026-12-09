import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"
import type { MemoryExperiment, WorkspaceMemory } from "@/client"

import { MemoryExperimentPanel } from "@/features/memory/MemoryExperimentPanel"
import { API_ROOT } from "@/shared/api/client"

const WORKSPACE = "ws-1"
const STARTED = "2026-11-11T09:00:00Z"
const URL = `${API_ROOT}/workspaces/${WORKSPACE}/memory/experiment`

function memory(overrides: Partial<WorkspaceMemory> = {}): WorkspaceMemory {
  return {
    workspace_id: WORKSPACE,
    deployment_enabled: true,
    organization_enabled: true,
    enabled: true,
    workspace_scope_enabled: true,
    write_policy: "auto",
    offer_to_every_request: false,
    hide_external: false,
    retention_days: null,
    deployment_retention_days: 180,
    tombstone_days: 90,
    auto_recall: true,
    recall_min_similarity: 0.65,
    recall_max_entries: 3,
    recall_rerank: false,
    recall_min_relevance: 0.8,
    recall_rerank_skip_similarity: null,
    rerank_available: false,
    experiment_holdout_percent: 0,
    experiment_started_at: null,
    experiment_ended_at: null,
    experiment_baseline_provider: null,
    experiment_challenger_provider: null,
    entries: {},
    proposals_waiting: 0,
    proposals_held: 0,
    ...overrides,
  }
}

const arm = (sessions: number, tokens: number) => ({
  sessions,
  requests_per_session: 4,
  tokens_per_session: tokens,
  median_tokens_per_session: tokens,
  input_tokens_per_session: tokens - 100,
  output_tokens_per_session: 100,
  cache_read_tokens_per_session: 0,
  cost_per_session: null,
})

const operation = (calls: number, withResults = 0) => ({
  calls,
  with_results: withResults,
  errors: 0,
  timeouts: 0,
  mean_latency_ms: calls > 0 ? 12 : null,
  max_latency_ms: calls > 0 ? 40 : null,
})

const activity = (
  arm: "memory" | "challenger",
  provider: string,
  recalls: number,
) => ({
  arm,
  provider,
  recall: operation(recalls, recalls),
  search: operation(0),
  add: operation(0),
  writes_accepted: 0,
  writes_pending: 0,
  writes_held: 0,
  fallbacks: 0,
})

function report(overrides: Partial<MemoryExperiment> = {}): MemoryExperiment {
  return {
    workspace_id: WORKSPACE,
    mode: "memory_vs_none",
    holdout_percent: 20,
    started_at: STARTED,
    ended_at: null,
    baseline_provider: null,
    challenger_provider: null,
    min_sessions: 20,
    control: arm(3, 50_000),
    memory: arm(9, 41_000),
    challenger: null,
    tokens: null,
    cost: null,
    provider_tokens: null,
    provider_cost: null,
    memory_calls: {},
    memory_call_tokens_per_session: 120,
    cost_includes_provider_calls: true,
    memory_call_cost_per_session: null,
    cost_includes_memory_calls: false,
    recalls: 10,
    recalls_with_results: 4,
    searches: 2,
    activity: [],
    current_provider: { id: "otari", label: "Otari memory" },
    available_providers: [],
    comparison_blocked: "no_other_provider",
    comparison_blocked_message:
      "No other memory provider is connected for this workspace to compare with.",
    ...overrides,
  }
}

function renderPanel(served: WorkspaceMemory, answer: MemoryExperiment) {
  const calls: { method: string; body: unknown }[] = []
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    expect(String(input)).toBe(URL)
    calls.push({
      method: init?.method ?? "GET",
      body: init?.body ? JSON.parse(String(init.body)) : undefined,
    })
    return new Response(JSON.stringify(answer), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })
  })
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  render(
    <QueryClientProvider client={client}>
      <MemoryExperimentPanel
        workspaceId={WORKSPACE}
        memory={served}
        canManage
        isSaving={false}
      />
    </QueryClientProvider>,
  )
  return calls
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe("MemoryExperimentPanel", () => {
  it("starts memory against none with the share chosen, on the experiment's own route", async () => {
    const calls = renderPanel(
      memory(),
      report({ started_at: null, mode: null, holdout_percent: 0 }),
    )

    await userEvent.click(
      screen.getByRole("button", { name: "Start experiment" }),
    )

    expect(calls).toContainEqual({
      method: "PUT",
      body: { holdout_percent: 20 },
    })
  })

  it("shows a running experiment's arms, says how many sessions it still needs, and stops it", async () => {
    const calls = renderPanel(
      memory({
        experiment_holdout_percent: 20,
        experiment_started_at: STARTED,
      }),
      report(),
    )

    expect(await screen.findByText("3 / 9")).toBeInTheDocument()
    expect(
      screen.getByText("Needs 20 sessions in each arm"),
    ).toBeInTheDocument()
    expect(screen.getByText("40%")).toBeInTheDocument()

    await userEvent.click(screen.getByRole("button", { name: "Stop" }))
    expect(calls).toContainEqual({ method: "DELETE", body: undefined })
  })

  it("says memory saves once the interval leaves out no change", async () => {
    renderPanel(
      memory({
        experiment_started_at: STARTED,
        experiment_ended_at: "2026-11-18T09:00:00Z",
      }),
      report({
        ended_at: "2026-11-18T09:00:00Z",
        tokens: {
          absolute: -9_000,
          relative: -0.18,
          low: -12_000,
          high: -6_000,
          conclusive: true,
        },
      }),
    )

    expect(await screen.findByText("-18%")).toBeInTheDocument()
    expect(screen.getByText(/^Memory saves;/)).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Start a new experiment" }),
    ).toBeInTheDocument()
  })

  it("says why a provider comparison cannot start where the organization does not let workspaces choose", async () => {
    renderPanel(
      memory(),
      report({
        started_at: null,
        mode: null,
        holdout_percent: 0,
        comparison_blocked: "workspaces_may_not_choose",
        comparison_blocked_message:
          "This workspace's organization does not let workspaces choose a memory provider, so there is none to compare with.",
      }),
    )

    const option = await screen.findByRole("radio", {
      name: /Two memory providers/,
    })
    expect(option).toBeDisabled()
    expect(
      await screen.findByText(
        /does not let workspaces choose a memory provider/,
      ),
    ).toBeInTheDocument()
  })

  it("offers a provider comparison only where a second provider is offered", async () => {
    renderPanel(
      memory(),
      report({ started_at: null, mode: null, holdout_percent: 0 }),
    )

    const option = await screen.findByRole("radio", {
      name: /Two memory providers/,
    })
    expect(option).toBeDisabled()
    expect(
      await screen.findByText(/No other memory provider is connected/),
    ).toBeInTheDocument()
  })

  it("starts a provider comparison against the challenger chosen", async () => {
    const calls = renderPanel(
      memory(),
      report({
        started_at: null,
        mode: null,
        holdout_percent: 0,
        available_providers: [{ id: "everos", label: "EverOS" }],
        comparison_blocked: null,
        comparison_blocked_message: null,
      }),
    )

    await userEvent.click(
      await screen.findByRole("radio", { name: /Two memory providers/ }),
    )
    await userEvent.click(
      screen.getByRole("button", { name: "Start experiment" }),
    )

    expect(calls).toContainEqual({
      method: "PUT",
      body: { holdout_percent: 0, challenger_provider: "everos" },
    })
  })

  it("shows both providers side by side with what each did, and who is ahead", async () => {
    renderPanel(
      memory({
        experiment_started_at: STARTED,
        experiment_baseline_provider: "otari",
        experiment_challenger_provider: "everos",
      }),
      report({
        mode: "provider_comparison",
        holdout_percent: 0,
        baseline_provider: "otari",
        challenger_provider: "everos",
        control: arm(0, 0),
        memory: arm(24, 41_000),
        challenger: arm(22, 36_000),
        provider_tokens: {
          absolute: -5_000,
          relative: -0.12,
          low: -8_000,
          high: -2_000,
          conclusive: true,
        },
        available_providers: [{ id: "everos", label: "EverOS" }],
        activity: [
          activity("memory", "otari", 30),
          { ...activity("challenger", "everos", 25), fallbacks: 3 },
        ],
      }),
    )

    expect(
      await screen.findByText(
        /EverOS uses fewer tokens per session than Otari memory/,
      ),
    ).toBeInTheDocument()
    expect(
      screen.getByRole("grid", { name: "Memory providers compared" }),
    ).toBeInTheDocument()
    expect(screen.getByText("24")).toBeInTheDocument()
    expect(screen.getByText("22")).toBeInTheDocument()
    expect(screen.getByText("30 of 30")).toBeInTheDocument()
    expect(screen.getByText("25 of 25")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Stop" })).toBeInTheDocument()
  })
})
