import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"

import type {
  CreateMemoryProviderRequest,
  CreateOrganizationOwnedMemoryProviderRequest,
  MemoryProvider,
  MemoryProviderImpact,
  MemoryProviders,
  MemoryProviderTest,
  OrganizationMemoryProvider,
  OrganizationOwnedMemoryProviders,
  UpdateMemoryProviderRequest,
  UpdateOrganizationMemoryProviderRequest,
  UpdateOrganizationOwnedMemoryProviderRequest,
  UpdateWorkspaceMemoryProviderRequest,
  WorkspaceMemoryProvider,
} from "@/client"
import { apiFetch } from "@/shared/api/client"
import {
  MEMORY_PROVIDERS,
  ORGANIZATION_MEMORY_PROVIDER,
  ORGANIZATION_MEMORY_PROVIDERS,
  WORKSPACES,
  workspaceMeta,
} from "@/shared/api/queryKeys"

// Memory providers at three levels. The operator connects them
// (`/memory/providers`, operator-only: the API answers anyone else 404, so the
// page asks the deployment admin gate before it asks for the list). An
// organization's owners and admins choose the one its workspaces use, and may
// connect providers only it sees (`/organizations/me/memory/providers`); a
// workspace's managers choose among what the organization allows.
//
// A change at any level can change what every level below it resolves to, so
// each write invalidates the levels beneath it rather than patching one row.

const providerPath = (id: string) =>
  `/memory/providers/${encodeURIComponent(id)}`

const OWNED_PATH = "/organizations/me/memory/providers"
const ownedPath = (id: string) => `${OWNED_PATH}/${encodeURIComponent(id)}`

function workspaceProviderKey(workspaceId: string) {
  return [WORKSPACES, workspaceId, "memory-provider"]
}

function workspaceProviderPath(workspaceId: string) {
  return `/workspaces/${encodeURIComponent(workspaceId)}/memory/provider`
}

function useInvalidateEveryLevel() {
  const queryClient = useQueryClient()
  return () => {
    void queryClient.invalidateQueries({ queryKey: [MEMORY_PROVIDERS] })
    void queryClient.invalidateQueries({
      queryKey: [ORGANIZATION_MEMORY_PROVIDERS],
    })
    void queryClient.invalidateQueries({
      queryKey: [ORGANIZATION_MEMORY_PROVIDER],
    })
    // Every workspace's provider, and the switches its provider decides.
    void queryClient.invalidateQueries({ queryKey: [WORKSPACES] })
  }
}

export function useMemoryProviders(enabled = true) {
  return useQuery({
    queryKey: [MEMORY_PROVIDERS, "list"],
    queryFn: () => apiFetch<MemoryProviders>("/memory/providers"),
    staleTime: 30_000,
    enabled,
  })
}

export function useAddMemoryProvider() {
  const invalidate = useInvalidateEveryLevel()
  return useMutation({
    mutationFn: (body: CreateMemoryProviderRequest) =>
      apiFetch<MemoryProvider>("/memory/providers", {
        method: "POST",
        body: JSON.stringify(body),
      }),
    onSuccess: invalidate,
  })
}

export function useUpdateMemoryProvider() {
  const invalidate = useInvalidateEveryLevel()
  return useMutation({
    mutationFn: ({
      id,
      body,
    }: {
      id: string
      body: UpdateMemoryProviderRequest
    }) =>
      apiFetch<MemoryProvider>(providerPath(id), {
        method: "PATCH",
        body: JSON.stringify(body),
      }),
    onSuccess: invalidate,
  })
}

export function useDeleteMemoryProvider() {
  const invalidate = useInvalidateEveryLevel()
  return useMutation({
    mutationFn: (id: string) =>
      apiFetch<void>(providerPath(id), { method: "DELETE" }),
    onSuccess: invalidate,
  })
}

// What making a provider the deployment's default, or Otari's own memory
// (null), would move. A preview: it changes nothing, so it invalidates nothing.
export function useMemoryProviderDefaultImpact() {
  return useMutation({
    mutationFn: (providerId: string | null) =>
      apiFetch<MemoryProviderImpact>("/memory/providers/default/impact", {
        method: "POST",
        body: JSON.stringify({ provider_id: providerId }),
      }),
  })
}

// A connection test stores what the provider declares, which changes the
// switches every workspace on it takes.
export function useTestMemoryProvider() {
  const invalidate = useInvalidateEveryLevel()
  return useMutation({
    mutationFn: (id: string) =>
      apiFetch<MemoryProviderTest>(`${providerPath(id)}/test`, {
        method: "POST",
      }),
    onSuccess: invalidate,
  })
}

// The providers the organization connected itself, which only it and its
// workspaces see. Its owners and admins, as the organization's choice is.
export function useOrganizationOwnedMemoryProviders() {
  return useQuery({
    queryKey: [ORGANIZATION_MEMORY_PROVIDERS, "list"],
    queryFn: () => apiFetch<OrganizationOwnedMemoryProviders>(OWNED_PATH),
    staleTime: 30_000,
  })
}

export function useAddOrganizationMemoryProvider() {
  const invalidate = useInvalidateEveryLevel()
  return useMutation({
    mutationFn: (body: CreateOrganizationOwnedMemoryProviderRequest) =>
      apiFetch<MemoryProvider>(OWNED_PATH, {
        method: "POST",
        body: JSON.stringify(body),
      }),
    onSuccess: invalidate,
  })
}

export function useUpdateOrganizationMemoryProvider() {
  const invalidate = useInvalidateEveryLevel()
  return useMutation({
    mutationFn: ({
      id,
      body,
    }: {
      id: string
      body: UpdateOrganizationOwnedMemoryProviderRequest
    }) =>
      apiFetch<MemoryProvider>(ownedPath(id), {
        method: "PATCH",
        body: JSON.stringify(body),
      }),
    onSuccess: invalidate,
  })
}

export function useDeleteOrganizationMemoryProvider() {
  const invalidate = useInvalidateEveryLevel()
  return useMutation({
    mutationFn: (id: string) =>
      apiFetch<void>(ownedPath(id), { method: "DELETE" }),
    onSuccess: invalidate,
  })
}

export function useTestOrganizationMemoryProvider() {
  const invalidate = useInvalidateEveryLevel()
  return useMutation({
    mutationFn: (id: string) =>
      apiFetch<MemoryProviderTest>(`${ownedPath(id)}/test`, {
        method: "POST",
      }),
    onSuccess: invalidate,
  })
}

// Read only by the organization's owners and admins, which is who the route
// answers, so the caller passes whether to ask at all.
export function useOrganizationMemoryProvider(enabled: boolean) {
  return useQuery({
    queryKey: [ORGANIZATION_MEMORY_PROVIDER],
    queryFn: () =>
      apiFetch<OrganizationMemoryProvider>("/organizations/me/memory/provider"),
    enabled,
    staleTime: 30_000,
  })
}

export function useSetOrganizationMemoryProvider() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (body: UpdateOrganizationMemoryProviderRequest) =>
      apiFetch<OrganizationMemoryProvider>(
        "/organizations/me/memory/provider",
        { method: "PUT", body: JSON.stringify(body) },
      ),
    onSuccess: (data) => {
      queryClient.setQueryData([ORGANIZATION_MEMORY_PROVIDER], data)
      void queryClient.invalidateQueries({ queryKey: [MEMORY_PROVIDERS] })
      void queryClient.invalidateQueries({ queryKey: [WORKSPACES] })
    },
  })
}

// What a change to the organization's provider would move. A preview.
export function useOrganizationMemoryProviderImpact() {
  return useMutation({
    mutationFn: (body: UpdateOrganizationMemoryProviderRequest) =>
      apiFetch<MemoryProviderImpact>(
        "/organizations/me/memory/provider/impact",
        { method: "POST", body: JSON.stringify(body) },
      ),
  })
}

export function useWorkspaceMemoryProvider(workspaceId: string) {
  return useQuery({
    queryKey: workspaceProviderKey(workspaceId),
    meta: workspaceMeta(workspaceId),
    queryFn: () =>
      apiFetch<WorkspaceMemoryProvider>(workspaceProviderPath(workspaceId)),
    staleTime: 30_000,
  })
}

export function useSetWorkspaceMemoryProvider() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({
      workspaceId,
      body,
    }: {
      workspaceId: string
      body: UpdateWorkspaceMemoryProviderRequest
    }) =>
      apiFetch<WorkspaceMemoryProvider>(workspaceProviderPath(workspaceId), {
        method: "PUT",
        body: JSON.stringify(body),
      }),
    onSuccess: (data, { workspaceId }) => {
      queryClient.setQueryData(workspaceProviderKey(workspaceId), data)
      void queryClient.invalidateQueries({ queryKey: [MEMORY_PROVIDERS] })
    },
  })
}
