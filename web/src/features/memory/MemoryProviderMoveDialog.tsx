import { useState } from "react"

import type { MemoryProviderImpact, MemoryProviderMoves } from "@/client"
import { ConfirmDialog } from "@/design-system/feedback/ConfirmDialog"
import { RadioGroup } from "@/design-system/forms/RadioGroup"

const HOW_LABEL = "Which workspaces move"

function count(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`
}

function providerLabel(name: string): string {
  return name === "Otari" ? "Otari memory" : name
}

/** One sentence per group: who moves where, and how many hold memory. */
function groupSentence(group: MemoryProviderImpact["groups"][number]): string {
  const who = count(group.workspaces, "workspace", "workspaces")
  const holding =
    group.workspaces_with_memory > 0
      ? `, ${group.workspaces_with_memory} holding memory`
      : ""
  if (group.stops) {
    return `${who} on ${providerLabel(group.from_name)} would have no memory: ${providerLabel(group.to_name)} cannot serve them${holding}.`
  }
  return `${who} from ${providerLabel(group.from_name)} to ${providerLabel(group.to_name)}${holding}.`
}

/**
 * Says what a change of memory provider moves before it is applied, and how:
 * every workspace, or only those holding no memory yet, the others kept where
 * they are. What a workspace holds stays with the provider it was written to,
 * which is why keeping them is the choice offered first wherever one holds any.
 *
 * Remounted per change (a `key` at the call site), so the choice starts from
 * the impact it is about.
 */
export function MemoryProviderMoveDialog({
  impact,
  heading,
  isOpen,
  isPending,
  error,
  onCancel,
  onConfirm,
}: {
  impact: MemoryProviderImpact
  heading: string
  isOpen: boolean
  isPending: boolean
  error: unknown
  onCancel: () => void
  onConfirm: (moves: MemoryProviderMoves) => void
}) {
  const holding = impact.workspaces_with_memory
  const [moves, setMoves] = useState<MemoryProviderMoves>(
    holding > 0 ? "keep_existing" : "all",
  )

  return (
    <ConfirmDialog
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) onCancel()
      }}
      heading={heading}
      body={
        <div className="flex flex-col gap-3">
          <p>
            {impact.workspaces > 0
              ? `${count(impact.workspaces, "workspace", "workspaces")} in ${count(impact.organizations, "organization", "organizations")} would switch memory provider, ${holding} of them already holding memory. What a workspace holds stays with the provider it was written to; it does not move.`
              : `${count(impact.organizations, "organization", "organizations")} would switch memory provider. No workspace has set up memory yet, so nothing it holds is left behind.`}
          </p>
          {impact.groups.length > 0 ? (
            <ul
              aria-label="What moves"
              className="flex list-disc flex-col gap-1 pl-5"
            >
              {impact.groups.map((group) => (
                <li
                  key={`${group.from_provider_id}-${group.to_provider_id}-${group.stops}`}
                >
                  {groupSentence(group)}
                </li>
              ))}
            </ul>
          ) : null}
          {holding > 0 ? (
            <RadioGroup
              label={HOW_LABEL}
              value={moves}
              onChange={(value) => setMoves(value as MemoryProviderMoves)}
              options={[
                {
                  value: "keep_existing",
                  label: "Only workspaces with no memory yet",
                  description: `Keeps the ${count(holding, "workspace", "workspaces")} holding memory on the provider they use now, pinned there until their managers choose again.`,
                },
                {
                  value: "all",
                  label: "Every workspace",
                  description:
                    "Those holding memory start from an empty memory on the new provider; what they hold stays behind.",
                },
              ]}
            />
          ) : null}
        </div>
      }
      confirmLabel="Apply the change"
      confirmVariant="primary"
      isPending={isPending}
      error={error}
      onConfirm={() => onConfirm(moves)}
    />
  )
}
