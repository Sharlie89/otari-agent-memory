import { EmptyState } from "@/design-system/feedback/EmptyState"
import { ErrorBanner } from "@/design-system/feedback/ErrorBanner"
import { PageLoading } from "@/design-system/feedback/PageLoading"
import { useViewWorkspace } from "@/features/observe/viewWorkspace"
import {
  DEFAULT_PERIOD,
  periodFromUrl,
  usageRange,
  windowOf,
  windowWords,
} from "@/features/spend/period"
import { SpendPeriodPicker } from "@/features/spend/SpendPeriodPicker"
import { usePageClock } from "@/features/spend/usePageClock"
import { useMemoryProviderUsage } from "@/shared/api/memoryProviderUsage"
import { useUrlState } from "@/shared/helpers/urlState"
import { useSelectedWorkspace } from "@/shared/hooks/SelectedWorkspace"
import { MemoryProviderUsageBreakdown } from "./MemoryProviderUsageBreakdown"

const URL_DEFAULTS = { period: DEFAULT_PERIOD }

const WORKSPACE_UNREAD = new Error(
  "Your workspaces could not be read, so the calls cannot be shown. Reload the page to try again.",
)

/**
 * What memory providers Otari does not run were asked, and what that cost: a
 * view of Sessions, so the title above it is the layout's. The server decides
 * which workspaces the caller reads, within the view's workspace.
 */
export function MemoryProviderUsagePage() {
  // One clock for the page's life, so its window and query key hold still.
  const [now, refreshClock] = usePageClock()
  const { get, patch } = useUrlState(URL_DEFAULTS)
  const workspaceId = useViewWorkspace()
  const { isUnknown: isWorkspaceUnknown } = useSelectedWorkspace()
  const period = periodFromUrl(get("period"))
  const window = windowOf(period, now)
  const usage = useMemoryProviderUsage(
    { ...usageRange(window), workspace_id: workspaceId || undefined },
    // Waits for the selected workspace: without it the read is wider than the page says.
    workspaceId !== null,
  )

  const intro = (
    <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
      <p className="max-w-[38.75rem] text-sm text-muted">
        Every call Otari made to a memory provider it does not run, with what
        came of it and how long it took. A cost shows where the operator set the
        provider a rate.
      </p>
      <div className="flex shrink-0 flex-wrap items-center gap-3">
        <SpendPeriodPicker
          value={period}
          onChange={(next) => {
            refreshClock()
            patch({ period: next })
          }}
        />
      </div>
    </div>
  )

  if (workspaceId === null && isWorkspaceUnknown) {
    return (
      <div className="flex flex-col gap-6">
        {intro}
        <ErrorBanner error={WORKSPACE_UNREAD} />
      </div>
    )
  }
  const data = usage.data
  if (usage.isPending && !data) {
    return (
      <div className="flex flex-col gap-6">
        {intro}
        <PageLoading />
      </div>
    )
  }
  if (!data) {
    return (
      <div className="flex flex-col gap-6">
        {intro}
        <ErrorBanner error={usage.error} />
      </div>
    )
  }
  return (
    <div className="flex flex-col gap-6">
      {intro}
      <ErrorBanner error={usage.error} />
      {data.totals.calls === 0 ? (
        <EmptyState
          title={`No calls to a memory provider ${windowWords(window)}`}
          description="A workspace whose memory is kept by a provider the deployment connected shows its calls here. Otari's own memory makes none: what it costs is its own model calls, under Requests."
        />
      ) : (
        <MemoryProviderUsageBreakdown
          usage={data}
          ariaLabel="Calls to memory providers"
        />
      )}
    </div>
  )
}
