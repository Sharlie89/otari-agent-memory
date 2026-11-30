import { useState } from "react"
import { FiActivity, FiEdit2, FiStar, FiTrash2 } from "react-icons/fi"

import type { MemoryProvider, MemoryProviderImpact } from "@/client"
import { Button } from "@/design-system/actions/Button"
import { RowAction, RowActionRow } from "@/design-system/actions/RowAction"
import { DataTable, type DataTableColumn } from "@/design-system/data/DataTable"
import { ConfirmDialog } from "@/design-system/feedback/ConfirmDialog"
import { EmptyState } from "@/design-system/feedback/EmptyState"
import { ErrorBanner } from "@/design-system/feedback/ErrorBanner"
import { InfoBanner } from "@/design-system/feedback/InfoBanner"
import { PageLoading } from "@/design-system/feedback/PageLoading"
import { Toggle } from "@/design-system/forms/Toggle"
import { Badge } from "@/design-system/indicators/Badge"
import { PageIntro } from "@/design-system/layout/PageIntro"
import { TableScrollFrame } from "@/design-system/layout/TableScrollFrame"
import { ApiError } from "@/shared/api/client"
import { useDeploymentAdminAccess } from "@/shared/api/deployment"
import {
  useDeleteMemoryProvider,
  useMemoryProviderDefaultImpact,
  useMemoryProviders,
  useTestMemoryProvider,
  useUpdateMemoryProvider,
} from "@/shared/api/memoryProviders"

import { MemoryProviderForm } from "./MemoryProviderForm"
import { MemoryProviderLocality } from "./MemoryProviderLocality"
import { MemoryProviderMoveDialog } from "./MemoryProviderMoveDialog"
import { CAPABILITY_LABEL } from "./memoryProviderLabels"

// Memory providers: other companies' memory services this deployment connects,
// which organizations and then workspaces may choose in place of Otari's own
// memory. Otari's own is always there and is the default until a connected
// provider is made the default.
//
// Operator-only, and the API refuses anyone else with a 404, so the page asks
// the deployment admin gate first, as Subagent router does, and words a
// refusal as the page not being theirs rather than as an error.

const TITLE = "Memory providers"

function usedBy(row: MemoryProvider): string {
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

export function MemoryProvidersPage() {
  const access = useDeploymentAdminAccess()
  const isGranted = access.data === true
  const providers = useMemoryProviders(isGranted)
  const update = useUpdateMemoryProvider()
  const remove = useDeleteMemoryProvider()
  const test = useTestMemoryProvider()
  const preview = useMemoryProviderDefaultImpact()
  // A default change waiting for its confirmation: the provider, whether it
  // becomes the default or stops being it, and what that would move.
  const [defaultChange, setDefaultChange] = useState<{
    row: MemoryProvider
    makeDefault: boolean
    impact: MemoryProviderImpact
  }>()

  // Every inheriting level moves with the default, so it is previewed first
  // and applied at once only where it moves nothing.
  const changeDefault = (row: MemoryProvider, makeDefault: boolean) => {
    preview.mutate(makeDefault ? row.id : null, {
      onSuccess: (impact) => {
        if (impact.requires_confirmation) {
          setDefaultChange({ row, makeDefault, impact })
        } else {
          update.mutate({ id: row.id, body: { is_default: makeDefault } })
        }
      },
    })
  }

  const [isAdding, setIsAdding] = useState(false)
  const [addOpenCount, setAddOpenCount] = useState(0)
  const [editingId, setEditingId] = useState("")
  const [pendingRemoveId, setPendingRemoveId] = useState("")

  const openAdd = () => {
    setEditingId("")
    setAddOpenCount((n) => n + 1)
    setIsAdding(true)
  }

  if (access.isLoading) {
    return <PageLoading label="Loading the memory providers…" />
  }
  if (access.isError) {
    return (
      <div className="flex flex-col">
        <PageIntro title={TITLE} />
        <ErrorBanner error={access.error} />
      </div>
    )
  }
  const isListRefused =
    providers.error instanceof ApiError && providers.error.status === 404
  if (!isGranted || isListRefused) {
    return (
      <div className="flex flex-col">
        <PageIntro title={TITLE} />
        <EmptyState
          title="Memory providers are not available to you"
          description="Connecting a memory service is for this deployment's operators. Ask one of them if you need access here."
        />
      </div>
    )
  }

  const rows = providers.data?.data ?? []
  const types = providers.data?.types ?? []
  const editing = rows.find((row) => row.id === editingId)
  const pendingRemove = rows.find((row) => row.id === pendingRemoveId)
  const canConnect = types.length > 0
  const hasDefault = rows.some((row) => row.is_default)
  const isEmpty = !providers.error && !providers.isPending && rows.length === 0

  const columns: DataTableColumn<MemoryProvider>[] = [
    {
      id: "name",
      header: "Name",
      isRowHeader: true,
      cell: (row) => (
        <span className="flex flex-col gap-1">
          <span>{row.name}</span>
          {row.is_default ? <Badge tone="muted">Default</Badge> : null}
          {row.type_installed ? null : (
            <Badge tone="warn">Type not in this build</Badge>
          )}
        </span>
      ),
    },
    {
      id: "type",
      header: "Type",
      cell: (row) =>
        types.find((each) => each.type === row.type)?.label ?? row.type,
    },
    {
      id: "locality",
      header: "Keeps memory",
      cell: (row) => <MemoryProviderLocality locality={row.routing_locality} />,
    },
    {
      id: "api_base",
      header: "Address",
      cell: (row) => row.api_base ?? <span className="text-muted">None</span>,
    },
    {
      id: "capabilities",
      header: "Can do",
      cell: (row) =>
        row.capabilities.length === 0 ? (
          <span className="text-muted">The basics</span>
        ) : (
          <span className="text-caption">
            {row.capabilities
              .map((capability) => CAPABILITY_LABEL[capability])
              .join(", ")}
            {row.capabilities_checked_at === null ? " (assumed)" : ""}
          </span>
        ),
    },
    {
      id: "used",
      header: "Chosen by",
      cell: (row) => usedBy(row),
    },
    {
      id: "enabled",
      header: "Serving",
      cell: (row) => (
        <Toggle
          isSelected={row.enabled}
          isDisabled={update.isPending && update.variables?.id === row.id}
          label={`Serve with ${row.name}`}
          onChange={(enabled) =>
            update.mutate({ id: row.id, body: { enabled } })
          }
        />
      ),
    },
    {
      id: "actions",
      header: "Actions",
      align: "end",
      cell: (row) => (
        <RowActionRow>
          <RowAction
            icon={FiActivity}
            label="Test connection"
            ariaLabel={`Test ${row.name}`}
            onPress={() => test.mutate(row.id)}
          />
          <RowAction
            icon={FiStar}
            label={row.is_default ? "Stop being the default…" : "Make default…"}
            ariaLabel={
              row.is_default
                ? `Stop using ${row.name} as the default`
                : `Make ${row.name} the default`
            }
            onPress={() => changeDefault(row, !row.is_default)}
          />
          <RowAction
            icon={FiEdit2}
            label="Edit…"
            ariaLabel={`Edit ${row.name}`}
            onPress={() => {
              setIsAdding(false)
              setEditingId(row.id)
            }}
          />
          <RowAction
            icon={FiTrash2}
            label="Remove…"
            isDestructive
            ariaLabel={`Remove ${row.name}`}
            onPress={() => setPendingRemoveId(row.id)}
          />
        </RowActionRow>
      ),
    },
  ]

  const tested = test.data
  return (
    <div className="flex flex-col gap-6">
      <PageIntro
        title={TITLE}
        action={
          canConnect ? (
            <Button variant="primary" onPress={openAdd}>
              Connect provider
            </Button>
          ) : undefined
        }
      />
      <InfoBanner>
        {hasDefault
          ? "Organizations that inherit use the default provider below. Otari's own memory stays available to every organization that chooses it."
          : "Otari's own memory is built in and serves every organization that does not choose otherwise. Make a connected provider the default to change that."}
      </InfoBanner>
      {tested ? (
        <InfoBanner tone={tested.ok ? "info" : "warning"}>
          {tested.ok
            ? "The provider answered. What it can do is stored."
            : (tested.message ?? "The provider did not answer.")}
        </InfoBanner>
      ) : null}
      <ErrorBanner
        error={
          defaultChange
            ? null
            : (providers.error ?? update.error ?? test.error ?? preview.error)
        }
      />
      {defaultChange ? (
        <MemoryProviderMoveDialog
          key={`${defaultChange.row.id}-${defaultChange.makeDefault}`}
          impact={defaultChange.impact}
          heading={
            defaultChange.makeDefault
              ? `Make ${defaultChange.row.name} the default?`
              : `Go back to Otari memory as the default?`
          }
          isOpen
          isPending={update.isPending}
          error={update.error}
          onCancel={() => {
            setDefaultChange(undefined)
            update.reset()
          }}
          onConfirm={(moves) =>
            update.mutate(
              {
                id: defaultChange.row.id,
                body: { is_default: defaultChange.makeDefault, moves },
              },
              { onSuccess: () => setDefaultChange(undefined) },
            )
          }
        />
      ) : null}
      {canConnect ? (
        <MemoryProviderForm
          key={addOpenCount}
          types={types}
          isOpen={isAdding}
          onClose={() => setIsAdding(false)}
        />
      ) : null}
      {editing ? (
        <MemoryProviderForm
          key={editing.id}
          provider={editing}
          types={types}
          isOpen
          onClose={() => setEditingId("")}
        />
      ) : null}
      {isEmpty ? (
        <EmptyState
          title="No memory provider connected"
          description={
            canConnect
              ? "Every workspace uses Otari's own memory. Connect a memory service to let organizations choose it."
              : "Every workspace uses Otari's own memory. This build has no memory provider types to connect."
          }
          actionLabel={canConnect ? "Connect provider" : undefined}
          onAction={canConnect ? openAdd : undefined}
        />
      ) : (
        <TableScrollFrame className="otari-memory-providers-table">
          <DataTable
            ariaLabel="Memory providers"
            mobileLayout="cards"
            columns={columns}
            rows={rows}
            getRowKey={(row) => row.id}
            isLoading={providers.isLoading}
          />
        </TableScrollFrame>
      )}
      <ConfirmDialog
        isOpen={pendingRemove !== undefined}
        onOpenChange={(open) => {
          if (!open) {
            setPendingRemoveId("")
            remove.reset()
          }
        }}
        heading="Remove this memory provider?"
        body={
          pendingRemove
            ? `${pendingRemove.name} and its stored key are deleted. What it holds stays with it. A provider that is the default, or that an organization or workspace chose, cannot be removed; switch it off instead.`
            : ""
        }
        confirmLabel="Remove provider"
        isPending={remove.isPending}
        error={remove.error}
        onConfirm={() => {
          if (!pendingRemove) return
          remove.mutate(pendingRemove.id, {
            onSuccess: () => setPendingRemoveId(""),
          })
        }}
      />
    </div>
  )
}
