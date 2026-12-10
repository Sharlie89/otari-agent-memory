import { useState } from "react"

import type {
  MemoryProvider,
  MemoryProviderLocality,
  MemoryProviderType,
  UpdateOrganizationOwnedMemoryProviderRequest,
} from "@/client"
import { FormDialog } from "@/design-system/feedback/FormDialog"
import { Field } from "@/design-system/forms/Field"
import { SecretField } from "@/design-system/forms/SecretField"
import { Select } from "@/design-system/forms/Select"
import { TextArea } from "@/design-system/forms/TextArea"
import { useDirtySnapshot } from "@/design-system/forms/useDirtySnapshot"
import {
  useAddMemoryProvider,
  useAddOrganizationMemoryProvider,
  useUpdateMemoryProvider,
  useUpdateOrganizationMemoryProvider,
} from "@/shared/api/memoryProviders"

import { LOCALITIES, LOCALITY_LABEL } from "./memoryProviderLabels"
import { parsedPricing, pricingDraft } from "./memoryProviderPricing"

interface Draft {
  name: string
  type: string
  apiBase: string
  apiKey: string
  locality: MemoryProviderLocality | ""
  /** The type's options as JSON text; empty for none. */
  options: string
  /** USD for one call, empty for no rate. */
  perCall: string
  /** Operations priced apart, as `recall=0.002, add=0.01`. */
  perOperation: string
}

type DraftErrors = Partial<Record<keyof Draft, string>>

const LOCALITY_HELP: Record<MemoryProviderLocality, string> = {
  local: "On the same machine or cluster as this gateway.",
  private: "On a network this organization controls.",
  cloud: "On a service on the public internet.",
}

function draftFrom(
  provider: MemoryProvider | undefined,
  types: readonly MemoryProviderType[],
): Draft {
  return {
    name: provider?.name ?? "",
    type: provider?.type ?? types[0]?.type ?? "",
    apiBase: provider?.api_base ?? "",
    apiKey: "",
    locality: provider?.routing_locality ?? "",
    options: provider?.options ? JSON.stringify(provider.options, null, 2) : "",
    ...pricingDraft(provider?.pricing),
  }
}

/** The options a draft names, null for none, or undefined where the text is not a JSON object. */
function parsedOptions(
  text: string,
): Record<string, unknown> | null | undefined {
  if (text.trim() === "") return null
  try {
    const parsed: unknown = JSON.parse(text)
    return parsed !== null &&
      typeof parsed === "object" &&
      !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : undefined
  } catch {
    return undefined
  }
}

function check(
  draft: Draft,
  type: MemoryProviderType | undefined,
  provider: MemoryProvider | undefined,
): DraftErrors {
  const errors: DraftErrors = {}
  if (draft.name.trim() === "") errors.name = "Give it a name."
  if (!provider && !type) errors.type = "Pick a type."
  if (type?.requires_api_base && draft.apiBase.trim() === "") {
    errors.apiBase = `${type.label} needs an address.`
  } else if (
    draft.apiBase.trim() !== "" &&
    !/^https?:\/\//i.test(draft.apiBase.trim())
  ) {
    errors.apiBase = "An http(s) address."
  }
  const keepsKey =
    provider?.has_api_key && draft.apiBase.trim() === (provider.api_base ?? "")
  if (type?.requires_api_key && draft.apiKey === "" && !keepsKey) {
    errors.apiKey = `${type.label} needs a key.`
  }
  if (draft.locality === "") errors.locality = "Say where it keeps memory."
  if (type?.takes_options && parsedOptions(draft.options) === undefined) {
    errors.options = "Options are one JSON object."
  }
  const pricing = parsedPricing(draft)
  if ("error" in pricing) errors[pricing.field] = pricing.error
  return errors
}

/** Who a provider is connected for: the whole deployment, or one organization. */
export type MemoryProviderOwner = "deployment" | "organization"

/**
 * Connect a memory provider, or change one: its name, address, key, and where
 * it keeps what agents give it. Its type is fixed once connected, and what it
 * can do is asked of it, never typed in here; a type that takes options, as an
 * MCP server mapped by hand, reads its capabilities from them.
 *
 * The operator connects one for the deployment; an organization's owners and
 * admins connect one only it sees, whose address must be public unless the
 * deployment allows private hosts. Making a deployment's provider the default
 * is a row action of its own, since that moves every organization that inherits
 * and is confirmed against its impact; an organization's is never the default.
 *
 * The stored key is never shown: on edit the key box names its last four
 * characters and keeps the key when left blank, as long as the address stays
 * the same.
 */
export function MemoryProviderForm({
  provider,
  types,
  isOpen,
  onClose,
  owner = "deployment",
  privateHostsAllowed = true,
}: {
  /** The provider to edit; absent connects a new one. */
  provider?: MemoryProvider
  types: readonly MemoryProviderType[]
  isOpen: boolean
  onClose: () => void
  owner?: MemoryProviderOwner
  /** Whether the address may be private, loopback or link-local. */
  privateHostsAllowed?: boolean
}) {
  const isOrganizations = owner === "organization"
  const addForDeployment = useAddMemoryProvider()
  const updateForDeployment = useUpdateMemoryProvider()
  const addForOrganization = useAddOrganizationMemoryProvider()
  const updateForOrganization = useUpdateOrganizationMemoryProvider()
  const add = isOrganizations ? addForOrganization : addForDeployment
  const update = isOrganizations ? updateForOrganization : updateForDeployment
  const write = provider ? update : add
  const [draft, setDraft] = useState<Draft>(() => draftFrom(provider, types))
  const [errors, setErrors] = useState<DraftErrors>({})
  const { isDirty } = useDirtySnapshot(draft)
  const type = types.find((each) => each.type === draft.type)

  const edit = (change: Partial<Draft>) => {
    setDraft((current) => ({ ...current, ...change }))
    setErrors({})
    if (write.isError) write.reset()
  }

  const submit = () => {
    const found = check(draft, type, provider)
    setErrors(found)
    if (Object.keys(found).length > 0 || draft.locality === "") return
    const apiBase = draft.apiBase.trim() === "" ? null : draft.apiBase.trim()
    const options = type?.takes_options ? parsedOptions(draft.options) : null
    const priced = parsedPricing(draft)
    const pricing = "pricing" in priced ? priced.pricing : null
    if (provider) {
      const body: UpdateOrganizationOwnedMemoryProviderRequest = {
        name: draft.name.trim(),
        routing_locality: draft.locality,
      }
      if (apiBase !== provider.api_base) body.api_base = apiBase
      if (draft.apiKey !== "") body.api_key = draft.apiKey
      if (
        type?.takes_options &&
        JSON.stringify(options ?? null) !== JSON.stringify(provider.options)
      ) {
        body.options = options ?? null
      }
      if (
        JSON.stringify(pricing) !== JSON.stringify(provider.pricing ?? null)
      ) {
        body.pricing = pricing
      }
      update.mutate({ id: provider.id, body }, { onSuccess: onClose })
      return
    }
    const created = {
      name: draft.name.trim(),
      type: draft.type,
      api_base: apiBase,
      api_key: draft.apiKey === "" ? null : draft.apiKey,
      routing_locality: draft.locality,
      ...(options ? { options } : {}),
      ...(pricing ? { pricing } : {}),
      enabled: true,
    }
    if (isOrganizations) {
      addForOrganization.mutate(created, { onSuccess: onClose })
    } else {
      addForDeployment.mutate(
        { ...created, is_default: false },
        { onSuccess: onClose },
      )
    }
  }

  const connectDescription = isOrganizations
    ? "Only this organization and its workspaces see it. Otari asks the provider what it can do once it is connected; choose it under Memory provider."
    : "Otari asks the provider what it can do once it is connected. Organizations choose it on their Memory page."
  const addressHelp = type?.requires_api_base
    ? "Where the provider answers."
    : "Optional for this type."

  const keyPlaceholder =
    provider?.has_api_key && provider.api_key_last4
      ? `Leave blank to keep ••••${provider.api_key_last4}`
      : provider?.has_api_key
        ? "Leave blank to keep the stored key"
        : ""

  return (
    <FormDialog
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
      title={provider ? `Edit ${provider.name}` : "Connect a memory provider"}
      description={provider ? undefined : connectDescription}
      submitLabel={provider ? "Save" : "Connect"}
      onSubmit={submit}
      isPending={write.isPending}
      isDirty={isDirty}
      error={write.error}
    >
      <Field
        label="Name"
        value={draft.name}
        onChange={(name) => edit({ name })}
        placeholder="Team memory"
        description={
          isOrganizations
            ? "How this organization and its workspaces see it."
            : "How organizations and workspaces see it."
        }
        isInvalid={errors.name !== undefined}
        errorMessage={errors.name}
        autoFocus
      />
      {provider ? null : (
        <Select
          label="Type"
          value={draft.type}
          onChange={(value) => edit({ type: value })}
          options={types.map((each) => ({
            value: each.type,
            label: each.label,
            description: each.description || undefined,
          }))}
          isInvalid={errors.type !== undefined}
          errorMessage={errors.type}
        />
      )}
      <Field
        label="Address"
        value={draft.apiBase}
        onChange={(apiBase) => edit({ apiBase })}
        placeholder="https://memory.example.com"
        description={
          isOrganizations && !privateHostsAllowed
            ? `${addressHelp} It must reach a public address: a private, loopback or link-local one is refused.`
            : addressHelp
        }
        isInvalid={errors.apiBase !== undefined}
        errorMessage={errors.apiBase}
      />
      <SecretField
        label="API key"
        value={draft.apiKey}
        onChange={(apiKey) => edit({ apiKey })}
        placeholder={keyPlaceholder}
        description="Stored encrypted and never shown again."
        isInvalid={errors.apiKey !== undefined}
        errorMessage={errors.apiKey}
      />
      <Select
        label="Where it keeps memory"
        value={draft.locality}
        onChange={(value) =>
          edit({ locality: value as MemoryProviderLocality })
        }
        options={LOCALITIES.map((locality) => ({
          value: locality,
          label: LOCALITY_LABEL[locality],
          description: LOCALITY_HELP[locality],
        }))}
        placeholder="Pick a locality"
        description="Organizations can keep their workspaces to some localities, so say where it really runs."
        isInvalid={errors.locality !== undefined}
        errorMessage={errors.locality}
      />
      {type?.takes_options ? (
        <TextArea
          label="Options"
          value={draft.options}
          onChange={(options) => edit({ options })}
          rows={6}
          placeholder='{"mapping": {"search": {"tool": "search_memory", ...}}}'
          description="One JSON object, stored as written and not secret: the key goes in API key, never in a mapping. Leave it empty for a server that offers Otari's memory tools; map another server's tools here."
          isInvalid={errors.options !== undefined}
          errorMessage={errors.options}
        />
      ) : null}
      <Field
        label="Price per call (USD)"
        value={draft.perCall}
        onChange={(perCall) => edit({ perCall })}
        placeholder="0.001"
        description="What the provider charges for one call, so its usage shows a cost. Leave it empty and calls are counted and timed, never priced."
        isInvalid={errors.perCall !== undefined}
        errorMessage={errors.perCall}
      />
      <Field
        label="Price by operation (USD)"
        value={draft.perOperation}
        onChange={(perOperation) => edit({ perOperation })}
        placeholder="recall=0.002, add=0.01"
        description="Operations the provider prices apart, in place of the price per call: recall, search, get, add, forget, confirm, flag, erase."
        isInvalid={errors.perOperation !== undefined}
        errorMessage={errors.perOperation}
      />
    </FormDialog>
  )
}
