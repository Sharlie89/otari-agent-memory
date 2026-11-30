import { useState } from "react"

import type {
  MemoryProviderSettingField,
  WorkspaceMemoryProvider,
} from "@/client"
import { Button } from "@/design-system/actions/Button"
import { ErrorBanner } from "@/design-system/feedback/ErrorBanner"
import { InfoBanner } from "@/design-system/feedback/InfoBanner"
import { Field } from "@/design-system/forms/Field"
import { Select } from "@/design-system/forms/Select"
import { Toggle } from "@/design-system/forms/Toggle"
import { SettingRow } from "@/design-system/layout/SettingRow"
import { SettingsGroup } from "@/design-system/layout/SettingsGroup"
import { useSetWorkspaceMemoryProvider } from "@/shared/api/memoryProviders"

import { MemoryProviderSummary } from "./MemoryProviderSummary"
import {
  choiceValue,
  inheritChoice,
  optionChoice,
  parseChoice,
  providerName,
} from "./memoryProviderLabels"

const PROVIDER_LABEL = "Memory provider"

type SettingValue = string | number | boolean
type Draft = Record<string, string | boolean>

function draftOf(current: WorkspaceMemoryProvider): Draft {
  const draft: Draft = {}
  for (const field of current.settings_fields) {
    const value = current.settings[field.name] ?? field.default
    draft[field.name] = typeof value === "boolean" ? value : String(value)
  }
  return draft
}

/** The draft's value as the setting keeps it, or the reason it cannot be. */
function settingValue(
  field: MemoryProviderSettingField,
  raw: string | boolean,
): { value: SettingValue } | { problem: string } {
  if (field.kind === "boolean") return { value: raw === true }
  if (field.kind === "string") return { value: String(raw) }
  const value = Number(String(raw).trim())
  if (String(raw).trim() === "" || !Number.isFinite(value)) {
    return { problem: "A number." }
  }
  if (field.kind === "integer" && !Number.isInteger(value)) {
    return { problem: "A whole number." }
  }
  if (
    (field.minimum !== null && value < field.minimum) ||
    (field.maximum !== null && value > field.maximum)
  ) {
    return { problem: `Between ${field.minimum} and ${field.maximum}.` }
  }
  return { value }
}

/**
 * The memory provider a workspace runs on, chosen here where its organization
 * lets workspaces choose, and that provider's own settings.
 *
 * Inheriting names what the organization's choice is today. A provider's own
 * settings are what it declared a workspace may set; they are saved together,
 * since one value is often only right beside another.
 */
export function WorkspaceMemoryProviderSection({
  workspaceId,
  current,
  canManage,
}: {
  workspaceId: string
  current: WorkspaceMemoryProvider
  canManage: boolean
}) {
  const save = useSetWorkspaceMemoryProvider()
  // Reseeded when the provider the settings belong to changes.
  const [draftFor, setDraftFor] = useState(current.effective.provider_id)
  const [draft, setDraft] = useState<Draft>(() => draftOf(current))
  if (draftFor !== current.effective.provider_id) {
    setDraftFor(current.effective.provider_id)
    setDraft(draftOf(current))
  }

  const isLocked = !canManage || save.isPending
  const chosen = choiceValue(current.mode, current.provider_id)
  const checked = current.settings_fields.map((field) => ({
    field,
    result: settingValue(field, draft[field.name] ?? ""),
  }))
  const isInvalid = checked.some(({ result }) => "problem" in result)
  const isDirty = current.settings_fields.some(
    (field) => draft[field.name] !== draftOf(current)[field.name],
  )

  const saveSettings = () => {
    const settings: Record<string, SettingValue> = {}
    for (const { field, result } of checked) {
      if ("value" in result) settings[field.name] = result.value
    }
    save.mutate({
      workspaceId,
      body: { mode: current.mode, provider_id: current.provider_id, settings },
    })
  }

  return (
    <SettingsGroup
      title={PROVIDER_LABEL}
      description="Where this workspace's memory is kept. The switches below are this workspace's whatever the provider; the ones a provider does not take are left out."
    >
      {current.pinned ? (
        <InfoBanner>
          This workspace was kept on {providerName(current.effective)} when the
          provider above it changed, so the memory it holds stays where it is.
          Choose the organization's choice to move it there.
        </InfoBanner>
      ) : null}
      {current.effective.workspace_choice_ignored ? (
        <InfoBanner>
          This workspace chose a provider of its own, but its organization now
          chooses for every workspace, so the organization's choice applies.
        </InfoBanner>
      ) : null}
      <SettingRow
        label={PROVIDER_LABEL}
        help={
          current.may_choose
            ? "Inherit the organization's provider, or pick one it allows."
            : "This organization chooses the provider for every workspace. Its owners or admins can let workspaces choose."
        }
        control={
          <Select
            label={PROVIDER_LABEL}
            value={chosen}
            onChange={(value) =>
              save.mutate({ workspaceId, body: parseChoice(value) })
            }
            options={[
              inheritChoice(
                "Organization's choice",
                current.organization_provider,
              ),
              // A pinned workspace whose organization chooses for it may keep
              // its pin or inherit, and pick nothing else.
              ...current.options
                .map(optionChoice)
                .map((option) =>
                  current.may_choose || option.value === chosen
                    ? option
                    : { ...option, isDisabled: true },
                ),
            ]}
            isDisabled={isLocked || (!current.may_choose && !current.pinned)}
            shouldReserveMessage={false}
            className="w-full"
          />
        }
      />
      <MemoryProviderSummary provider={current.effective} subject="Runs on" />
      {current.settings_fields.length > 0 ? (
        <form
          aria-label={`${current.effective.name} settings`}
          className="flex flex-col gap-2"
          onSubmit={(event) => {
            event.preventDefault()
            saveSettings()
          }}
        >
          {checked.map(({ field, result }) =>
            field.choices.length > 0 ? (
              <Select
                key={field.name}
                label={field.label}
                value={String(draft[field.name] ?? "")}
                onChange={(next) => setDraft({ ...draft, [field.name]: next })}
                options={field.choices.map((choice) => ({
                  value: choice,
                  label: choice,
                }))}
                description={field.description || undefined}
                isDisabled={isLocked}
              />
            ) : field.kind === "boolean" ? (
              <SettingRow
                key={field.name}
                label={field.label}
                help={field.description}
                control={
                  <Toggle
                    isSelected={draft[field.name] === true}
                    onChange={(next) =>
                      setDraft({ ...draft, [field.name]: next })
                    }
                    label={field.label}
                    isDisabled={isLocked}
                  />
                }
              />
            ) : (
              <Field
                key={field.name}
                label={field.label}
                value={String(draft[field.name] ?? "")}
                onChange={(next) => setDraft({ ...draft, [field.name]: next })}
                description={field.description || undefined}
                inputMode={field.kind === "string" ? undefined : "decimal"}
                isDisabled={isLocked}
                isInvalid={"problem" in result}
                errorMessage={"problem" in result ? result.problem : undefined}
              />
            ),
          )}
          <Button
            type="submit"
            variant="primary"
            className="min-h-11 w-fit md:min-h-9"
            isDisabled={isLocked || isInvalid || !isDirty}
          >
            Save provider settings
          </Button>
        </form>
      ) : null}
      <ErrorBanner error={save.error} />
    </SettingsGroup>
  )
}
