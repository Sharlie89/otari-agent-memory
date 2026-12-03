import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import type {
  MemoryExperiment,
  MemoryExperimentStartRequest,
  MemoryReviewQueue,
  OrganizationMemory,
  UpdateOrganizationMemoryRequest,
  UpdateWorkspaceMemoryRequest,
  WorkspaceMemory,
  WorkspaceMemoryErased,
} from "@/client"
import { apiFetch } from "@/shared/api/client"
import {
  ORGANIZATION_MEMORY,
  WORKSPACES,
  workspaceMeta,
} from "@/shared/api/queryKeys"

function workspaceMemoryKey(workspaceId: string) {
  return [WORKSPACES, workspaceId, "memory"]
}

function memoryExperimentKey(workspaceId: string) {
  return [WORKSPACES, workspaceId, "memory-experiment"]
}

function memoryReviewKey(workspaceId: string) {
  return [WORKSPACES, workspaceId, "memory-review"]
}

function reviewUrl(workspaceId: string) {
  return `/workspaces/${encodeURIComponent(workspaceId)}/memory/review`
}

// The caller's organization's switch. Read only by its owners and admins, which
// is who the route answers, so the caller passes whether to ask at all.
export function useOrganizationMemory(enabled: boolean) {
  return useQuery({
    queryKey: [ORGANIZATION_MEMORY],
    queryFn: () => apiFetch<OrganizationMemory>("/organizations/me/memory"),
    enabled,
    staleTime: 60_000,
  })
}

export function useSetOrganizationMemory() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (body: UpdateOrganizationMemoryRequest) =>
      apiFetch<OrganizationMemory>("/organizations/me/memory", {
        method: "PUT",
        body: JSON.stringify(body),
      }),
    onSuccess: (data) => {
      queryClient.setQueryData([ORGANIZATION_MEMORY], data)
      // Every workspace's view says whether its organization has memory on.
      void queryClient.invalidateQueries({ queryKey: [WORKSPACES] })
    },
  })
}

export function useWorkspaceMemory(workspaceId: string) {
  return useQuery({
    queryKey: workspaceMemoryKey(workspaceId),
    meta: workspaceMeta(workspaceId),
    queryFn: () =>
      apiFetch<WorkspaceMemory>(
        `/workspaces/${encodeURIComponent(workspaceId)}/memory`,
      ),
    staleTime: 30_000,
  })
}

// The switches replace each other whole, so a change sends every one, as the page holds them.
export function useSetWorkspaceMemory() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({
      workspaceId,
      body,
    }: {
      workspaceId: string
      body: UpdateWorkspaceMemoryRequest
    }) =>
      apiFetch<WorkspaceMemory>(
        `/workspaces/${encodeURIComponent(workspaceId)}/memory`,
        { method: "PUT", body: JSON.stringify(body) },
      ),
    onSuccess: (data, { workspaceId }) => {
      queryClient.setQueryData(workspaceMemoryKey(workspaceId), data)
      // Starting, stopping or restarting the experiment changes what it reports.
      void queryClient.invalidateQueries({
        queryKey: memoryExperimentKey(workspaceId),
      })
    },
  })
}

// What memory saves the workspace, or which provider serves it best: the running experiment, or the last one.
export function useMemoryExperiment(workspaceId: string, enabled: boolean) {
  return useQuery({
    queryKey: memoryExperimentKey(workspaceId),
    meta: workspaceMeta(workspaceId),
    queryFn: () => apiFetch<MemoryExperiment>(experimentUrl(workspaceId)),
    enabled,
    staleTime: 30_000,
  })
}

function experimentUrl(workspaceId: string) {
  return `/workspaces/${encodeURIComponent(workspaceId)}/memory/experiment`
}

// Starting or stopping answers the report, and changes the switches' view of the experiment.
function useExperimentChange<Variables>(
  workspaceId: string,
  request: (variables: Variables) => Promise<MemoryExperiment>,
) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: request,
    onSuccess: (data) => {
      queryClient.setQueryData(memoryExperimentKey(workspaceId), data)
      void queryClient.invalidateQueries({
        queryKey: workspaceMemoryKey(workspaceId),
      })
    },
  })
}

// Deals the workspace's sessions afresh: memory against none, or two providers.
export function useStartMemoryExperiment(workspaceId: string) {
  return useExperimentChange(
    workspaceId,
    (body: MemoryExperimentStartRequest) =>
      apiFetch<MemoryExperiment>(experimentUrl(workspaceId), {
        method: "PUT",
        body: JSON.stringify(body),
      }),
  )
}

// Stops the running experiment and keeps its results on show.
export function useStopMemoryExperiment(workspaceId: string) {
  return useExperimentChange(workspaceId, () =>
    apiFetch<MemoryExperiment>(experimentUrl(workspaceId), {
      method: "DELETE",
    }),
  )
}

// The shared proposals the consolidator held for an admin. Read only by the
// workspace's managers, who are the ones the route answers.
export function useMemoryReviewQueue(workspaceId: string) {
  return useQuery({
    queryKey: memoryReviewKey(workspaceId),
    meta: workspaceMeta(workspaceId),
    queryFn: () => apiFetch<MemoryReviewQueue>(reviewUrl(workspaceId)),
    staleTime: 30_000,
  })
}

// Approving sends a proposal back to the consolidator as reviewed; discarding
// deletes it. Either changes the queue and what the workspace's memory counts.
export function useSettleMemoryProposal() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({
      workspaceId,
      proposalId,
      action,
    }: {
      workspaceId: string
      proposalId: string
      action: "approve" | "discard"
    }) =>
      apiFetch<void>(
        `${reviewUrl(workspaceId)}/${encodeURIComponent(proposalId)}/${action}`,
        { method: "POST" },
      ),
    onSuccess: (_data, { workspaceId }) => {
      void queryClient.invalidateQueries({
        queryKey: memoryReviewKey(workspaceId),
      })
      void queryClient.invalidateQueries({
        queryKey: workspaceMemoryKey(workspaceId),
      })
    },
  })
}

export function useEraseWorkspaceMemory() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ workspaceId }: { workspaceId: string }) =>
      apiFetch<WorkspaceMemoryErased>(
        `/workspaces/${encodeURIComponent(workspaceId)}/memory`,
        { method: "DELETE" },
      ),
    onSuccess: (_data, { workspaceId }) => {
      void queryClient.invalidateQueries({
        queryKey: workspaceMemoryKey(workspaceId),
      })
      void queryClient.invalidateQueries({
        queryKey: memoryReviewKey(workspaceId),
      })
    },
  })
}
