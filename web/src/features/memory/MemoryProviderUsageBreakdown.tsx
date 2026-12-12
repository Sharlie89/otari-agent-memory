import type {
  MemoryProviderCallCounts,
  MemoryProviderOperation,
  MemoryProviderUsage,
} from "@/client"
import { DataTable } from "@/design-system/data/DataTable"
import { KpiCell } from "@/design-system/metrics/KpiCell"
import { KpiStrip } from "@/design-system/metrics/KpiStrip"
import {
  formatCost,
  formatCount,
  formatLatency,
  formatSpend,
} from "@/shared/helpers/format"

const OPERATION_LABELS: Record<MemoryProviderOperation, string> = {
  recall: "Recall",
  search: "Search",
  get: "Get",
  add: "Write",
  forget: "Forget",
  confirm: "Confirm",
  flag: "Flag",
  erase: "Erase",
}

interface OperationRow {
  id: string
  provider: string
  operation: string
  counts: MemoryProviderCallCounts
}

/** What the calls cost, or why there is no figure: never a guessed one. */
export function providerCallCost(counts: MemoryProviderCallCounts): string {
  return counts.cost == null ? "—" : formatSpend(counts.cost)
}

/** Which calls the cost covers, in words. */
export function pricedLine(counts: MemoryProviderCallCounts): string {
  if (counts.priced_calls === 0) {
    return counts.calls === 0 ? "No calls" : "No rate set"
  }
  if (counts.unpriced_calls === 0) {
    return `${formatCount(counts.priced_calls)} calls priced`
  }
  return `${formatCount(counts.unpriced_calls)} calls have no rate`
}

function failed(counts: MemoryProviderCallCounts): string {
  const timeouts = counts.outcomes.timeout ?? 0
  const overBudget = counts.outcomes.over_budget ?? 0
  const parts = [
    ...(timeouts > 0 ? [`${formatCount(timeouts)} timed out`] : []),
    ...(overBudget > 0 ? [`${formatCount(overBudget)} over budget`] : []),
  ]
  return parts.length > 0
    ? `${formatCount(counts.failures)} (${parts.join(", ")})`
    : formatCount(counts.failures)
}

function rowsOf(usage: MemoryProviderUsage): OperationRow[] {
  return usage.providers.flatMap((provider) =>
    provider.operations.map((operation) => ({
      id: `${provider.provider_id ?? provider.provider_name}:${operation.operation}`,
      provider: provider.provider_name,
      operation: OPERATION_LABELS[operation.operation],
      counts: operation,
    })),
  )
}

const COLUMNS = [
  {
    id: "provider",
    header: "Provider",
    cell: (row: OperationRow) => row.provider,
    isRowHeader: true,
  },
  {
    id: "operation",
    header: "Operation",
    cell: (row: OperationRow) => row.operation,
  },
  {
    id: "calls",
    header: "Calls",
    cell: (row: OperationRow) => formatCount(row.counts.calls),
    align: "end" as const,
  },
  {
    id: "failed",
    header: "Failed",
    cell: (row: OperationRow) => failed(row.counts),
    align: "end" as const,
  },
  {
    id: "latency",
    header: "Mean / slowest",
    cell: (row: OperationRow) =>
      `${formatLatency(row.counts.mean_latency_ms) ?? "—"} / ${formatLatency(row.counts.max_latency_ms) ?? "—"}`,
    align: "end" as const,
  },
  {
    id: "cost",
    header: "Cost",
    cell: (row: OperationRow) =>
      row.counts.cost == null ? "—" : formatCost(row.counts.cost),
    align: "end" as const,
  },
]

/**
 * The calls Otari made to memory providers it does not run: four figures over
 * the window, then each provider's operations. A cost shows only where the
 * operator set the provider a rate; with none the figure is a dash and says
 * so, rather than a zero that reads as free.
 */
export function MemoryProviderUsageBreakdown({
  usage,
  ariaLabel,
}: {
  usage: MemoryProviderUsage
  ariaLabel: string
}) {
  const { totals } = usage
  return (
    <div className="flex flex-col gap-4">
      <KpiStrip isEmpty={totals.calls === 0} columns={4}>
        <KpiCell
          label="Calls"
          value={formatCount(totals.calls)}
          subline={`To ${formatCount(usage.providers.length)} ${usage.providers.length === 1 ? "provider" : "providers"}`}
        />
        <KpiCell
          label="Failed"
          value={formatCount(totals.failures)}
          severity={
            totals.failures > 0
              ? { status: "warn", word: "failures" }
              : undefined
          }
          subline="Went on without memory"
        />
        <KpiCell
          label="Mean latency"
          value={formatLatency(totals.mean_latency_ms) ?? "—"}
          subline={`Slowest ${formatLatency(totals.max_latency_ms) ?? "—"}`}
        />
        <KpiCell
          label="Cost"
          value={providerCallCost(totals)}
          subline={pricedLine(totals)}
        />
      </KpiStrip>
      <DataTable
        ariaLabel={ariaLabel}
        columns={COLUMNS}
        rows={rowsOf(usage)}
        getRowKey={(row) => row.id}
        mobileLayout="cards"
      />
    </div>
  )
}
