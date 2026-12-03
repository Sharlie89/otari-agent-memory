import { useState } from "react"

import type {
  MemoryExperiment,
  MemoryExperimentActivity,
  MemoryExperimentArm,
  MemoryExperimentDifference,
  WorkspaceMemory,
} from "@/client"
import { Button } from "@/design-system/actions/Button"
import { DataTable } from "@/design-system/data/DataTable"
import { ErrorBanner } from "@/design-system/feedback/ErrorBanner"
import { RadioGroup } from "@/design-system/forms/RadioGroup"
import { Select } from "@/design-system/forms/Select"
import { SettingRow } from "@/design-system/layout/SettingRow"
import { SettingsGroup } from "@/design-system/layout/SettingsGroup"
import { KpiCell } from "@/design-system/metrics/KpiCell"
import { KpiStrip } from "@/design-system/metrics/KpiStrip"
import {
  useMemoryExperiment,
  useStartMemoryExperiment,
  useStopMemoryExperiment,
} from "@/shared/api/memory"

type Kind = "memory_vs_none" | "provider_comparison"

const HOLDOUT_LABEL = "Sessions served without memory"
const HOLDOUT_OPTIONS = [10, 20, 30, 50].map((percent) => ({
  value: String(percent),
  label: `${percent}% of sessions`,
}))
const PROVIDER_HOLDOUT_OPTIONS = [
  { value: "0", label: "None" },
  ...HOLDOUT_OPTIONS.slice(0, 2),
]

const tokens = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 })
const percent = new Intl.NumberFormat("en-US", {
  style: "percent",
  maximumFractionDigits: 1,
  signDisplay: "exceptZero",
})
const share = new Intl.NumberFormat("en-US", { style: "percent" })
const usd = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  maximumSignificantDigits: 3,
})
const when = new Intl.DateTimeFormat("en-US", {
  dateStyle: "medium",
  timeStyle: "short",
})

function interval(
  difference: MemoryExperimentDifference,
  format: (value: number) => string,
): string {
  return `95% interval ${format(difference.low)} to ${format(difference.high)}`
}

function verdict(difference: MemoryExperimentDifference): string {
  if (!difference.conclusive) return "Not conclusive yet"
  return difference.absolute < 0 ? "Memory saves" : "Memory costs more"
}

function providerName(report: MemoryExperiment, id: string | null): string {
  if (id === null) return "Provider"
  const known = [report.current_provider, ...report.available_providers].find(
    (choice) => choice.id === id,
  )
  return known?.label ?? id
}

function CostNote({ report }: { report: MemoryExperiment }) {
  const cost =
    report.mode === "provider_comparison" ? report.provider_cost : report.cost
  const included = report.cost_includes_memory_calls
  return (
    <p className="text-caption">
      Tokens count input and output, cached input once, net of memory's own
      model calls ({tokens.format(report.memory_call_tokens_per_session)} per
      session served by Otari's memory).
      {cost
        ? ` Cost per session changes by ${usd.format(cost.absolute)} (${interval(cost, (value) => usd.format(value))}), ${included ? "net of memory's own model calls" : "without memory's own model calls, which have no price"}.`
        : " Cost is compared once every session's model has a price."}
      {report.cost_includes_provider_calls
        ? ""
        : " A memory provider Otari does not run answered calls with no rate set, so its calls add nothing to the cost; an operator sets one on the provider."}
    </p>
  )
}

function MemoryResults({ report }: { report: MemoryExperiment }) {
  const { control, memory, tokens: tokenDifference } = report
  const needed = report.min_sessions
  const hitRate =
    report.recalls > 0
      ? share.format(report.recalls_with_results / report.recalls)
      : "—"
  return (
    <div className="flex flex-col gap-3">
      <KpiStrip isEmpty={control.sessions + memory.sessions === 0} columns={4}>
        <KpiCell
          label="Sessions"
          value={`${control.sessions} / ${memory.sessions}`}
          subline="without memory / with memory"
        />
        <KpiCell
          label="Tokens per session"
          value={tokens.format(memory.tokens_per_session)}
          subline={`${tokens.format(control.tokens_per_session)} without memory`}
        />
        <KpiCell
          label="Change with memory"
          value={
            tokenDifference?.relative != null
              ? percent.format(tokenDifference.relative)
              : "—"
          }
          subline={
            tokenDifference
              ? `${verdict(tokenDifference)}; ${interval(tokenDifference, (value) => tokens.format(value))}`
              : `Needs ${needed} sessions in each arm`
          }
        />
        <KpiCell
          label="Recall found something"
          value={hitRate}
          subline={`${report.recalls_with_results} of ${report.recalls} turns; ${report.searches} searches by agents`}
        />
      </KpiStrip>
      <CostNote report={report} />
    </div>
  )
}

interface MetricRow {
  id: string
  metric: string
  a: string
  b: string
  control: string
}

function latency(value: number | null | undefined): string {
  return value == null ? "—" : `${tokens.format(value)} ms`
}

function writes(activity: MemoryExperimentActivity | undefined): string {
  if (!activity) return "—"
  return `${activity.writes_accepted} / ${activity.writes_pending} / ${activity.writes_held}`
}

function recalls(activity: MemoryExperimentActivity | undefined): string {
  if (!activity) return "—"
  return `${activity.recall.with_results} of ${activity.recall.calls}`
}

function cost(arm: MemoryExperimentArm | null | undefined): string {
  return arm?.cost_per_session != null ? usd.format(arm.cost_per_session) : "—"
}

function rowsOf(report: MemoryExperiment): MetricRow[] {
  const a = report.activity.find((item) => item.arm === "memory")
  const b = report.activity.find((item) => item.arm === "challenger")
  const { control, memory, challenger } = report
  const none = "—"
  return [
    {
      id: "sessions",
      metric: "Sessions",
      a: String(memory.sessions),
      b: String(challenger?.sessions ?? 0),
      control: String(control.sessions),
    },
    {
      id: "tokens",
      metric: "Tokens per session",
      a: tokens.format(memory.tokens_per_session),
      b: tokens.format(challenger?.tokens_per_session ?? 0),
      control: tokens.format(control.tokens_per_session),
    },
    {
      id: "cost",
      metric: "Cost per session",
      a: cost(memory),
      b: cost(challenger),
      control: cost(control),
    },
    {
      id: "recalls",
      metric: "Recalls that found something",
      a: recalls(a),
      b: recalls(b),
      control: none,
    },
    {
      id: "searches",
      metric: "Searches by agents",
      a: String(a?.search.calls ?? 0),
      b: String(b?.search.calls ?? 0),
      control: none,
    },
    {
      id: "writes",
      metric: "Writes accepted / pending / held",
      a: writes(a),
      b: writes(b),
      control: none,
    },
    {
      id: "fallbacks",
      metric: "Errors and timeouts (went on without memory)",
      a: String(a?.fallbacks ?? 0),
      b: String(b?.fallbacks ?? 0),
      control: none,
    },
    {
      id: "latency",
      metric: "Recall latency, mean / slowest",
      a: `${latency(a?.recall.mean_latency_ms)} / ${latency(a?.recall.max_latency_ms)}`,
      b: `${latency(b?.recall.mean_latency_ms)} / ${latency(b?.recall.max_latency_ms)}`,
      control: none,
    },
  ]
}

function ProviderResults({ report }: { report: MemoryExperiment }) {
  const difference = report.provider_tokens
  const first = providerName(report, report.baseline_provider)
  const second = providerName(report, report.challenger_provider)
  const columns = [
    {
      id: "metric",
      header: "",
      cell: (row: MetricRow) => row.metric,
      isRowHeader: true,
    },
    {
      id: "a",
      header: first,
      cell: (row: MetricRow) => row.a,
      align: "end" as const,
    },
    {
      id: "b",
      header: second,
      cell: (row: MetricRow) => row.b,
      align: "end" as const,
    },
    ...(report.holdout_percent > 0
      ? [
          {
            id: "control",
            header: "Without memory",
            cell: (row: MetricRow) => row.control,
            align: "end" as const,
          },
        ]
      : []),
  ]
  return (
    <div className="flex flex-col gap-3">
      <p className="text-body">
        {difference
          ? `${
              difference.conclusive
                ? difference.absolute < 0
                  ? `${second} uses fewer tokens per session than ${first}`
                  : `${second} uses more tokens per session than ${first}`
                : "Not conclusive yet"
            }: ${difference.relative != null ? percent.format(difference.relative) : tokens.format(difference.absolute)}; ${interval(difference, (value) => tokens.format(value))}.`
          : `No estimate yet: each provider needs ${report.min_sessions} sessions.`}
      </p>
      <DataTable
        ariaLabel="Memory providers compared"
        columns={columns}
        rows={rowsOf(report)}
        getRowKey={(row) => row.id}
        mobileLayout="cards"
      />
      <CostNote report={report} />
    </div>
  )
}

/**
 * The memory experiment: sessions dealt into arms and compared by what each
 * used. Either a share served without memory against the rest, or two memory
 * providers side by side (arm A is the workspace's own, arm B the challenger).
 *
 * Starting deals the sessions afresh; stopping keeps the results on show until
 * another experiment starts, so what runs is fixed while one does. The
 * experiment has routes of its own, so changing it never rewrites the switches.
 */
export function MemoryExperimentPanel({
  workspaceId,
  memory,
  canManage,
  isSaving,
}: {
  workspaceId: string
  memory: WorkspaceMemory
  canManage: boolean
  isSaving: boolean
}) {
  const [kind, setKind] = useState<Kind>("memory_vs_none")
  const [holdout, setHoldout] = useState("20")
  const [providerHoldout, setProviderHoldout] = useState("0")
  const [challenger, setChallenger] = useState<string | undefined>()
  const report = useMemoryExperiment(workspaceId, true)
  const start = useStartMemoryExperiment(workspaceId)
  const stop = useStopMemoryExperiment(workspaceId)
  const running =
    memory.experiment_started_at != null && memory.experiment_ended_at == null
  const comparing = memory.experiment_challenger_provider != null
  const available = report.data?.available_providers ?? []
  const chosen = challenger ?? available[0]?.id
  const locked = !canManage || isSaving || start.isPending || stop.isPending
  const startDisabled =
    locked || !memory.enabled || (kind === "provider_comparison" && !chosen)

  const begin = () =>
    start.mutate(
      kind === "provider_comparison"
        ? {
            holdout_percent: Number(providerHoldout),
            challenger_provider: chosen,
          }
        : { holdout_percent: Number(holdout) },
    )

  const data = report.data
  return (
    <SettingsGroup
      title="Measure what memory saves"
      description="Serve a share of sessions without memory, or serve half of them from a second memory provider, and compare what each session uses. Only requests that name their session take part: Claude Code and Codex do on their own, other clients send Otari-Conversation-Id."
    >
      {running ? (
        <SettingRow
          label={
            comparing ? "Provider comparison running" : "Experiment running"
          }
          help={
            comparing
              ? `Since ${when.format(new Date(memory.experiment_started_at ?? ""))}, serving half of the sessions from ${memory.experiment_challenger_provider}${memory.experiment_holdout_percent > 0 ? ` and ${memory.experiment_holdout_percent}% without memory` : ""}.`
              : `Since ${when.format(new Date(memory.experiment_started_at ?? ""))}, serving ${memory.experiment_holdout_percent}% of sessions without memory.`
          }
          control={
            <Button
              variant="ghost"
              className="min-h-11 md:min-h-9"
              onPress={() => stop.mutate()}
              isDisabled={locked}
            >
              Stop
            </Button>
          }
        />
      ) : (
        <div className="flex flex-col gap-3">
          <RadioGroup
            label="What to compare"
            value={kind}
            onChange={(value) => setKind(value as Kind)}
            isDisabled={locked || !memory.enabled}
            options={[
              {
                value: "memory_vs_none",
                label: "Memory against no memory",
                description: "Measures what memory saves.",
              },
              {
                value: "provider_comparison",
                label: "Two memory providers",
                description:
                  available.length > 0
                    ? "Half of the sessions use the provider this workspace uses now, half the challenger."
                    : (data?.comparison_blocked_message ??
                      "No other memory provider is available to compare."),
                isDisabled: available.length === 0,
              },
            ]}
          />
          <div className="flex flex-col gap-2 md:flex-row md:items-end">
            {kind === "provider_comparison" ? (
              <>
                <Select
                  label="Challenger provider"
                  value={chosen ?? ""}
                  onChange={setChallenger}
                  options={available.map((choice) => ({
                    value: choice.id,
                    label: choice.label,
                  }))}
                  isDisabled={locked || !memory.enabled}
                />
                <Select
                  label={HOLDOUT_LABEL}
                  value={providerHoldout}
                  onChange={setProviderHoldout}
                  options={PROVIDER_HOLDOUT_OPTIONS}
                  description="Also serve this share without memory, as a baseline."
                  isDisabled={locked || !memory.enabled}
                />
              </>
            ) : (
              <Select
                label={HOLDOUT_LABEL}
                value={holdout}
                onChange={setHoldout}
                options={HOLDOUT_OPTIONS}
                description="These sessions get neither memory's tools nor automatic recall."
                isDisabled={locked || !memory.enabled}
              />
            )}
            <Button
              variant="primary"
              className="min-h-11 md:min-h-9 shrink-0"
              onPress={begin}
              isDisabled={startDisabled}
            >
              {memory.experiment_started_at
                ? "Start a new experiment"
                : "Start experiment"}
            </Button>
          </div>
        </div>
      )}
      {memory.experiment_ended_at && !running ? (
        <p className="text-caption">
          Results of the experiment that stopped{" "}
          {when.format(new Date(memory.experiment_ended_at))}.
        </p>
      ) : null}
      {data?.started_at ? (
        data.mode === "provider_comparison" ? (
          <ProviderResults report={data} />
        ) : (
          <MemoryResults report={data} />
        )
      ) : null}
      <ErrorBanner error={report.error ?? start.error ?? stop.error} />
    </SettingsGroup>
  )
}
