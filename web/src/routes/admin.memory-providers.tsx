import { createFileRoute } from "@tanstack/react-router"

import { MemoryProvidersPage } from "@/features/memory/MemoryProvidersPage"

export const Route = createFileRoute("/admin/memory-providers")({
  component: MemoryProvidersPage,
})
