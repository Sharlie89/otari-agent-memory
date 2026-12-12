import type { EffectiveMemoryProvider } from "@/client"
import { InfoBanner } from "@/design-system/feedback/InfoBanner"
import { Chip } from "@/design-system/indicators/Chip"

import { MemoryProviderLocality } from "./MemoryProviderLocality"
import {
  CAPABILITY_LABEL,
  providerName,
  unavailableSentence,
} from "./memoryProviderLabels"

const SOURCE: Record<EffectiveMemoryProvider["source"], string> = {
  deployment: "the deployment's default",
  organization: "chosen by the organization",
  workspace: "chosen for this workspace",
}

/**
 * The provider a level's memory runs on: its name, where it keeps memory, which
 * level chose it, and what it can do. When it cannot serve, says so and why,
 * since memory is then off rather than moved to another provider.
 */
export function MemoryProviderSummary({
  provider,
  subject,
}: {
  provider: EffectiveMemoryProvider
  /** Who runs on it, as the sentence starts: "Workspaces use", "Runs on". */
  subject: string
}) {
  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2 text-body">
        <span>
          {subject} <strong>{providerName(provider)}</strong>,{" "}
          {SOURCE[provider.source]}.
        </span>
        <MemoryProviderLocality locality={provider.routing_locality} />
      </div>
      {provider.kind === "external" && provider.capabilities.length > 0 ? (
        <ul aria-label="What it can do" className="flex flex-wrap gap-1">
          {provider.capabilities.map((capability) => (
            <li key={capability}>
              <Chip>{CAPABILITY_LABEL[capability]}</Chip>
            </li>
          ))}
        </ul>
      ) : null}
      {provider.available ? null : (
        <InfoBanner tone="warning">{unavailableSentence(provider)}</InfoBanner>
      )}
    </div>
  )
}
