import type { MemoryProviderLocality as Locality } from "@/client"
import { Chip, type ChipTone } from "@/design-system/indicators/Chip"

import { localityLabel } from "./memoryProviderLabels"

const TONE: Record<Locality, ChipTone> = {
  local: "success",
  private: "info",
  cloud: "neutral",
}

/**
 * Where a memory provider keeps what agents give it, as its operator declared:
 * this deployment for Otari's own memory (null), else local, a private network
 * or the cloud. The label is the value, so a chip rather than a status mark.
 */
export function MemoryProviderLocality({
  locality,
}: {
  locality: Locality | null
}) {
  return (
    <Chip tone={locality === null ? "accent" : TONE[locality]}>
      {localityLabel(locality)}
    </Chip>
  )
}
