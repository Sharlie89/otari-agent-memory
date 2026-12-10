import type {
  EffectiveMemoryProvider,
  MemoryProvider,
  MemoryProviderImpact,
  MemoryProviderOption,
  MemoryProviderType,
  OrganizationMemoryProvider,
  OrganizationOwnedMemoryProviders,
  WorkspaceMemoryProvider,
} from "@/client"

// What the memory provider routes answer, as fixtures. Otari's own memory is
// the default everywhere, and each builder takes what a test changes.

export const BUILTIN_OPTION: MemoryProviderOption = {
  kind: "builtin",
  provider_id: null,
  name: "Otari",
  type: null,
  routing_locality: null,
  capabilities: ["consolidation", "feedback", "history"],
  allowed: true,
  organization_owned: false,
}

export function providerOption(
  overrides: Partial<MemoryProviderOption> = {},
): MemoryProviderOption {
  return {
    kind: "external",
    provider_id: "prov-cloud",
    name: "Cloud memory",
    type: "fake",
    routing_locality: "cloud",
    capabilities: ["search_filters"],
    allowed: true,
    organization_owned: false,
    ...overrides,
  }
}

export function effectiveProvider(
  overrides: Partial<EffectiveMemoryProvider> = {},
): EffectiveMemoryProvider {
  return {
    kind: "builtin",
    provider_id: null,
    name: "Otari",
    type: null,
    routing_locality: null,
    capabilities: [],
    source: "deployment",
    available: true,
    unavailable_reason: null,
    workspace_choice_ignored: false,
    ...overrides,
  }
}

export function organizationMemoryProvider(
  overrides: Partial<OrganizationMemoryProvider> = {},
): OrganizationMemoryProvider {
  return {
    organization_id: "org-1",
    mode: "inherit",
    provider_id: null,
    workspaces_choose_provider: false,
    allowed_localities: null,
    deployment_default: BUILTIN_OPTION,
    options: [BUILTIN_OPTION, providerOption()],
    effective: effectiveProvider(),
    ...overrides,
  }
}

const EVERY_SWITCH = {
  retention_days: true,
  recall_min_similarity: true,
  recall_rerank: true,
  recall_min_relevance: true,
  recall_rerank_skip_similarity: true,
}

export function workspaceMemoryProvider(
  overrides: Partial<WorkspaceMemoryProvider> = {},
): WorkspaceMemoryProvider {
  return {
    workspace_id: "ws-1",
    mode: "inherit",
    provider_id: null,
    may_choose: false,
    pinned: false,
    organization_provider: effectiveProvider(),
    options: [BUILTIN_OPTION, providerOption()],
    effective: effectiveProvider(),
    settings: {},
    settings_fields: [],
    supported_switches: EVERY_SWITCH,
    ...overrides,
  }
}

/** The switches a provider that declares nothing takes: none. */
export const NO_SWITCHES = Object.fromEntries(
  Object.keys(EVERY_SWITCH).map((name) => [name, false]),
)

export function memoryProviderType(
  overrides: Partial<MemoryProviderType> = {},
): MemoryProviderType {
  return {
    type: "fake",
    label: "Fake memory",
    description: "",
    default_capabilities: [],
    settings: [],
    requires_api_base: true,
    requires_api_key: false,
    takes_options: false,
    ...overrides,
  }
}

export function memoryProvider(
  overrides: Partial<MemoryProvider> = {},
): MemoryProvider {
  return {
    id: "prov-cloud",
    name: "Cloud memory",
    type: "fake",
    type_installed: true,
    api_base: "https://memory.example",
    api_key_last4: "9876",
    has_api_key: true,
    routing_locality: "cloud",
    enabled: true,
    is_default: false,
    capabilities: ["search_filters"],
    capabilities_checked_at: "2026-11-28T10:00:00Z",
    options: null,
    pricing: null,
    organizations: 0,
    workspaces: 0,
    created_at: "2026-11-28T10:00:00Z",
    updated_at: "2026-11-28T10:00:00Z",
    ...overrides,
  }
}

export function organizationOwnedMemoryProviders(
  overrides: Partial<OrganizationOwnedMemoryProviders> = {},
): OrganizationOwnedMemoryProviders {
  return {
    data: [],
    types: [memoryProviderType()],
    allowed: true,
    private_hosts_allowed: false,
    ...overrides,
  }
}

export function memoryProviderImpact(
  overrides: Partial<MemoryProviderImpact> = {},
): MemoryProviderImpact {
  return {
    organizations: 1,
    organizations_with_memory: 1,
    workspaces: 3,
    workspaces_with_memory: 2,
    workspaces_stopping: 0,
    groups: [
      {
        from_name: "Otari",
        from_provider_id: null,
        to_name: "Cloud memory",
        to_provider_id: "prov-cloud",
        stops: false,
        workspaces: 3,
        workspaces_with_memory: 2,
      },
    ],
    requires_confirmation: true,
    ...overrides,
  }
}
