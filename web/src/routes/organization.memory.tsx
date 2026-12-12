import { createFileRoute } from "@tanstack/react-router"

import { OrganizationMemoryPage } from "@/features/memory/OrganizationMemoryPage"

export const Route = createFileRoute("/organization/memory")({
  component: OrganizationMemoryPage,
})
