import { useState } from "react"
import { FiActivity, FiEdit2, FiTrash2 } from "react-icons/fi"

import type { MemoryProvider } from "@/client"
import { Button } from "@/design-system/actions/Button"
import { RowAction, RowActionRow } from "@/design-system/actions/RowAction"
import { DataTable, type DataTableColumn } from "@/design-system/data/DataTable"
import { ConfirmDialog } from "@/design-system/feedback/ConfirmDialog"
import { ErrorBanner } from "@/design-system/feedback/ErrorBanner"
import { InfoBanner } from "@/design-system/feedback/InfoBanner"
import { Toggle } from "@/design-system/forms/Toggle"
import { Badge } from "@/design-system/indicators/Badge"
import { SettingsGroup } from "@/design-system/layout/SettingsGroup"
import {
  useDeleteOrganizationMemoryProvider,
  useOrganizationOwnedMemoryProviders,
  useTestOrganizationMemoryProvider,
  useUpdateOrganizationMemoryProvider,
} from "@/shared/api/memoryProviders"

import { MemoryProviderForm } from "./MemoryProviderForm"
import { MemoryProviderLocality } from "./MemoryProviderLocality"
import { chosenBy } from "./memoryProviderLabels"

const TITLE = "Your providers"

/**
 * The memory services this organization connected itself, which only it and
 * its workspaces see and may choose, beside the deployment's. Connecting one
 * chooses nothing: it then shows in the Memory provider pickers, marked as the
 * organization's own.
 *
 * Where the deployment no longer lets organizations connect their own, the
 * ones already connected stay listed and serve nothing; they can still be
 * removed, so the organization can always take its key back.
 */
export function OrganizationOwnedMemoryProvidersSection() {
  const providers = useOrganizationOwnedMemoryProviders()
  const update = useUpdateOrganizationMemoryProvider()
  const remove = useDeleteOrganizationMemoryProvider()
  const test = useTestOrganizationMemoryProvider()
  const [isAdding, setIsAdding] = useState(false)
  const [addOpenCount, setAddOpenCount] = useState(0)
  const [editingId, setEditingId] = useState("")
  const [pendingRemoveId, setPendingRemoveId] = useState("")

  if (!providers.data) {
    return providers.error ? <ErrorBanner error={providers.error} /> : null
  }
  const { data: rows, types, allowed } = providers.data
  const canConnect = allowed && types.length > 0
  const editing = rows.find((row) => row.id === editingId)
  const pendingRemove = rows.find((row) => row.id === pendingRemoveId)
  const openAdd = () => {
    setEditingId("")
    setAddOpenCount((n) => n + 1)
    setIsAdding(true)
  }

  const columns: DataTableColumn<MemoryProvider>[] = [
    {
      id: "name",
      header: "Name",
      isRowHeader: true,
      cell: (row) => (
        <span className="flex flex-col gap-1">
          <span>{row.name}</span>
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
      id: "used",
      header: "Chosen by",
      cell: (row) => chosenBy(row),
    },
    {
      id: "enabled",
      header: "Serving",
      cell: (row) => (
        <Toggle
          isSelected={row.enabled}
          isDisabled={
            !allowed || (update.isPending && update.variables?.id === row.id)
          }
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
          {allowed ? (
            <>
              <RowAction
                icon={FiActivity}
                label="Test connection"
                ariaLabel={`Test ${row.name}`}
                onPress={() => test.mutate(row.id)}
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
            </>
          ) : null}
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
    <SettingsGroup
      title={TITLE}
      count={rows.length}
      description="Memory services this organization connected itself. Only it and its workspaces see them; once connected, choose one under Memory provider."
      action={
        canConnect ? (
          <Button
            variant="primary"
            className="min-h-11 md:min-h-9"
            onPress={openAdd}
          >
            Connect provider
          </Button>
        ) : null
      }
    >
      {allowed ? null : (
        <InfoBanner tone="warning">
          This deployment does not let organizations connect memory providers of
          their own. Those below serve nothing, and a level that chose one has
          no memory until it chooses again. You can still remove them.
        </InfoBanner>
      )}
      {tested ? (
        <InfoBanner tone={tested.ok ? "info" : "warning"}>
          {tested.ok
            ? "The provider answered. What it can do is stored."
            : (tested.message ?? "The provider did not answer.")}
        </InfoBanner>
      ) : null}
      <ErrorBanner error={update.error ?? test.error} />
      <DataTable
        ariaLabel={TITLE}
        columns={columns}
        rows={rows}
        getRowKey={(row) => row.id}
        emptyContent={
          allowed
            ? "None yet. Connect a memory service to offer it to this organization's workspaces."
            : "None."
        }
        mobileLayout="cards"
      />
      {canConnect ? (
        <MemoryProviderForm
          key={addOpenCount}
          owner="organization"
          privateHostsAllowed={providers.data.private_hosts_allowed}
          types={types}
          isOpen={isAdding}
          onClose={() => setIsAdding(false)}
        />
      ) : null}
      {editing ? (
        <MemoryProviderForm
          key={editing.id}
          owner="organization"
          privateHostsAllowed={providers.data.private_hosts_allowed}
          provider={editing}
          types={types}
          isOpen
          onClose={() => setEditingId("")}
        />
      ) : null}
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
            ? `${pendingRemove.name} and its stored key are deleted. What it holds stays with it. A provider this organization or one of its workspaces chose cannot be removed; switch it off instead.`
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
    </SettingsGroup>
  )
}
