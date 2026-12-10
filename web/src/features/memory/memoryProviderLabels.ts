import type {
  EffectiveMemoryProvider,
  MemoryCapability,
  MemoryProvider,
  MemoryProviderLocality,
  MemoryProviderOption,
  MemoryProviderUnavailableReason,
} from "@/client"
import type { SelectOption } from "@/design-system/forms/Select"

// The words every level's provider picker shares: what a locality, a
// capability and an unavailable provider are called, and how one Select value
// names "inherit", Otari's own memory, or a connected provider.

export const LOCALITY_LABEL: Record<MemoryProviderLocality, string> = {
  local: "Local",
  private: "Private network",
  cloud: "Cloud",
}

export const LOCALITIES: readonly MemoryProviderLocality[] = [
  "local",
  "private",
  "cloud",
]

// Otari's own memory keeps everything in this deployment's database.
export const BUILTIN_LOCALITY_LABEL = "This deployment"

export const CAPABILITY_LABEL: Record<MemoryCapability, string> = {
  member_scope: "Member memory",
  feedback: "Confirm and flag",
  history: "Version history",
  search_filters: "Search filters",
  review: "Own review",
  tombstones: "Forgotten facts stay forgotten",
  consolidation: "Consolidation",
}

export const UNAVAILABLE_TEXT: Record<MemoryProviderUnavailableReason, string> =
  {
    provider_removed: "it was removed",
    provider_disabled: "it was switched off",
    locality_not_allowed: "its locality is not one this organization allows",
    type_not_installed:
      "this deployment can no longer reach a provider of its type",
    credential_unreadable: "its stored key cannot be read",
    not_allowed: "this organization does not let its workspaces choose it",
  }

export const INHERIT = "inherit"
export const BUILTIN = "builtin"
const EXTERNAL_PREFIX = "external:"

export type ProviderChoice =
  | { mode: "inherit" | "builtin"; provider_id: null }
  | { mode: "external"; provider_id: string }

export function choiceValue(mode: string, providerId: string | null): string {
  if (mode === "external" && providerId)
    return `${EXTERNAL_PREFIX}${providerId}`
  return mode === BUILTIN ? BUILTIN : INHERIT
}

export function parseChoice(value: string): ProviderChoice {
  if (value.startsWith(EXTERNAL_PREFIX)) {
    return {
      mode: "external",
      provider_id: value.slice(EXTERNAL_PREFIX.length),
    }
  }
  return { mode: value === BUILTIN ? "builtin" : "inherit", provider_id: null }
}

export function localityLabel(locality: MemoryProviderLocality | null): string {
  return locality === null ? BUILTIN_LOCALITY_LABEL : LOCALITY_LABEL[locality]
}

/**
 * One choice in a provider picker: the option's name, where it keeps memory,
 * and whether the organization connected it itself rather than the deployment.
 */
export function optionChoice(option: MemoryProviderOption): SelectOption {
  const where = localityLabel(option.routing_locality)
  const owned = option.organization_owned
    ? `${where}, connected by this organization`
    : where
  return {
    value: choiceValue(option.kind, option.provider_id),
    label: option.kind === "builtin" ? "Otari memory (built in)" : option.name,
    description: option.allowed
      ? owned
      : `${owned}, not allowed by this organization`,
    isDisabled: !option.allowed,
  }
}

/** The "inherit" choice, naming what it resolves to. */
export function inheritChoice(
  levelAbove: string,
  inherited: EffectiveMemoryProvider | MemoryProviderOption,
): SelectOption {
  return {
    value: INHERIT,
    label: `${levelAbove} (${providerName(inherited)})`,
    description: localityLabel(inherited.routing_locality),
  }
}

export function providerName(
  provider: EffectiveMemoryProvider | MemoryProviderOption,
): string {
  return provider.kind === "builtin" ? "Otari memory" : provider.name
}

export function unavailableSentence(provider: EffectiveMemoryProvider): string {
  const reason = provider.unavailable_reason
  if (reason === null) return ""
  return `Memory is off here: ${providerName(provider)} is selected and ${UNAVAILABLE_TEXT[reason]}. What memory already holds stays with it; choose another provider to go on.`
}

/** How many levels chose a connected provider, as its row says it. */
export function chosenBy(row: MemoryProvider): string {
  if (row.organizations === 0 && row.workspaces === 0) return "Nobody chose it"
  const parts: string[] = []
  if (row.organizations > 0) {
    parts.push(
      `${row.organizations} ${row.organizations === 1 ? "organization" : "organizations"}`,
    )
  }
  if (row.workspaces > 0) {
    parts.push(
      `${row.workspaces} ${row.workspaces === 1 ? "workspace" : "workspaces"}`,
    )
  }
  return parts.join(", ")
}
