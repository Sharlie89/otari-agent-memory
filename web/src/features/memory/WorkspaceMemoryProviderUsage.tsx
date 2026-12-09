import { ErrorBanner } from "@/design-system/feedback/ErrorBanner"
import { SettingsGroup } from "@/design-system/layout/SettingsGroup"
import { DEFAULT_PERIOD, usageRange, windowOf } from "@/features/spend/period"
import { usePageClock } from "@/features/spend/usePageClock"
import { useMemoryProviderUsage } from "@/shared/api/memoryProviderUsage"
import { MemoryProviderUsageBreakdown } from "./MemoryProviderUsageBreakdown"

/**
 * This workspace's calls to memory providers Otari does not run, over the last
 * 30 days. Shown while the workspace runs on such a provider, or once it has
 * called one, so a workspace that moved back to Otari's own memory still sees
 * what it was asked.
 */
export function WorkspaceMemoryProviderUsage({
  workspaceId,
  onExternalProvider,
}: {
  workspaceId: string
  onExternalProvider: boolean
}) {
  const [now] = usePageClock()
  const usage = useMemoryProviderUsage({
    ...usageRange(windowOf(DEFAULT_PERIOD, now)),
    workspace_id: workspaceId,
  })
  const data = usage.data
  if (!onExternalProvider && (data === undefined || data.totals.calls === 0)) {
    return null
  }
  return (
    <SettingsGroup
      title="Memory provider usage"
      description="Calls this workspace's memory made to a provider Otari does not run in the last 30 days: what came of them, how long they took, and what they cost where the operator set the provider a rate."
    >
      {data ? (
        <MemoryProviderUsageBreakdown
          usage={data}
          ariaLabel="This workspace's calls to memory providers"
        />
      ) : null}
      <ErrorBanner error={usage.error} />
    </SettingsGroup>
  )
}
