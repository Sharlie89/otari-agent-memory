import { createFileRoute } from "@tanstack/react-router"

import { MemoryProviderUsagePage } from "@/features/memory/MemoryProviderUsagePage"

export const Route = createFileRoute("/_overview/memory-usage")({
  component: MemoryProviderUsagePage,
})
