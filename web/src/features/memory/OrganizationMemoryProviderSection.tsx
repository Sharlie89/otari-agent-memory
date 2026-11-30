import { useState } from "react"

import type {
  MemoryProviderImpact,
  MemoryProviderLocality,
  OrganizationMemoryProvider,
  UpdateOrganizationMemoryProviderRequest,
} from "@/client"
import { ErrorBanner } from "@/design-system/feedback/ErrorBanner"
import { Checkbox } from "@/design-system/forms/Checkbox"
import { Select } from "@/design-system/forms/Select"
import { Toggle } from "@/design-system/forms/Toggle"
import { SettingRow } from "@/design-system/layout/SettingRow"
import { SettingsGroup } from "@/design-system/layout/SettingsGroup"
import {
  useOrganizationMemoryProvider,
  useOrganizationMemoryProviderImpact,
  useSetOrganizationMemoryProvider,
} from "@/shared/api/memoryProviders"

import { MemoryProviderMoveDialog } from "./MemoryProviderMoveDialog"
import { MemoryProviderSummary } from "./MemoryProviderSummary"
import {
  choiceValue,
  inheritChoice,
  LOCALITIES,
  LOCALITY_LABEL,
  optionChoice,
  parseChoice,
} from "./memoryProviderLabels"

const PROVIDER_LABEL = "Memory provider"
const CHOOSE_LABEL = "Let workspaces choose"
const LOCALITIES_LABEL = "Allowed localities"

function request(
  current: OrganizationMemoryProvider,
): UpdateOrganizationMemoryProviderRequest {
  return {
    mode: current.mode,
    provider_id: current.provider_id,
    workspaces_choose_provider: current.workspaces_choose_provider,
    allowed_localities: current.allowed_localities,
  }
}

/**
 * Which memory provider the organization's workspaces use, whether a workspace
 * may pick its own, and where a provider may keep memory to serve them.
 *
 * Beside the organization's memory switch, for its owners and admins. Every
 * control applies as it is changed, as the switch does, unless the change
 * would move workspaces to another provider: then its impact is shown first,
 * and the change waits for a confirmation that says which workspaces move.
 * Inheriting names what the deployment's default is today, so nobody has to
 * look it up; a provider the organization's localities leave out stays listed
 * and cannot be chosen.
 */
export function OrganizationMemoryProviderSection() {
  const provider = useOrganizationMemoryProvider(true)
  const save = useSetOrganizationMemoryProvider()
  const preview = useOrganizationMemoryProviderImpact()
  // The change waiting for its confirmation, and what it would move.
  const [pending, setPending] = useState<{
    body: UpdateOrganizationMemoryProviderRequest
    impact: MemoryProviderImpact
  }>()

  if (!provider.data) {
    return provider.error ? <ErrorBanner error={provider.error} /> : null
  }
  const current = provider.data
  const isLocked = save.isPending || preview.isPending
  const change = (patch: Partial<UpdateOrganizationMemoryProviderRequest>) => {
    const body = { ...request(current), ...patch }
    preview.mutate(body, {
      onSuccess: (impact) => {
        if (impact.requires_confirmation) setPending({ body, impact })
        else save.mutate(body)
      },
    })
  }
  const cancel = () => {
    setPending(undefined)
    save.reset()
  }
  const allowed = current.allowed_localities ?? LOCALITIES
  const toggleLocality = (locality: MemoryProviderLocality, on: boolean) => {
    const next = LOCALITIES.filter((each) =>
      each === locality ? on : allowed.includes(each),
    )
    // Every locality is the same as no restriction, which the API spells null.
    change({
      allowed_localities: next.length === LOCALITIES.length ? null : next,
    })
  }

  return (
    <SettingsGroup
      title={PROVIDER_LABEL}
      description="Where this organization's agent memory is kept: Otari's own memory, or a memory service this deployment connected. What memory already holds stays where it was written when the provider changes."
    >
      <SettingRow
        label={PROVIDER_LABEL}
        help="Workspaces use this provider unless they may choose and pick another."
        control={
          <Select
            label={PROVIDER_LABEL}
            value={choiceValue(current.mode, current.provider_id)}
            onChange={(value) => change(parseChoice(value))}
            options={[
              inheritChoice("Deployment default", current.deployment_default),
              ...current.options.map(optionChoice),
            ]}
            isDisabled={isLocked}
            shouldReserveMessage={false}
            className="w-full"
          />
        }
      />
      <MemoryProviderSummary
        provider={current.effective}
        subject="Workspaces use"
      />
      <SettingRow
        label={CHOOSE_LABEL}
        help="Each workspace's owners and admins may then pick a provider of their own among those allowed here."
        control={
          <Toggle
            isSelected={current.workspaces_choose_provider}
            onChange={(next) => change({ workspaces_choose_provider: next })}
            label={CHOOSE_LABEL}
            isDisabled={isLocked}
          />
        }
      />
      <SettingRow
        label={LOCALITIES_LABEL}
        help="Only a provider that keeps memory in one of these serves this organization. Otari's own memory keeps it in this deployment and is always allowed."
        control={
          <fieldset
            aria-label={LOCALITIES_LABEL}
            className="flex flex-col gap-1"
          >
            {LOCALITIES.map((locality) => {
              const isOn = allowed.includes(locality)
              return (
                <Checkbox
                  key={locality}
                  isSelected={isOn}
                  // At least one stays: allowing none would leave nothing to choose.
                  isDisabled={isLocked || (isOn && allowed.length === 1)}
                  onChange={(on) => toggleLocality(locality, on)}
                  hasTouchTarget
                >
                  {LOCALITY_LABEL[locality]}
                </Checkbox>
              )
            })}
          </fieldset>
        }
      />
      <ErrorBanner error={pending ? null : (save.error ?? preview.error)} />
      {pending ? (
        <MemoryProviderMoveDialog
          key={JSON.stringify(pending.body)}
          impact={pending.impact}
          heading="Change this organization's memory provider?"
          isOpen
          isPending={save.isPending}
          error={save.error}
          onCancel={cancel}
          onConfirm={(moves) =>
            save.mutate(
              { ...pending.body, moves },
              { onSuccess: () => setPending(undefined) },
            )
          }
        />
      ) : null}
    </SettingsGroup>
  )
}
