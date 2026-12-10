import { PageIntro } from "@/design-system/layout/PageIntro"
import { OrganizationMemoryProviderSection } from "@/features/memory/OrganizationMemoryProviderSection"
import { OrganizationMemorySection } from "@/features/memory/OrganizationMemorySection"
import { OrganizationOwnedMemoryProvidersSection } from "@/features/memory/OrganizationOwnedMemoryProvidersSection"

/**
 * The organization's agent memory: the switch above every workspace's own,
 * which provider keeps it, and the providers the organization connected itself.
 * The organization rail opens only to its owners and admins, who are the ones
 * these sections answer.
 */
export function OrganizationMemoryPage() {
  return (
    <div className="flex flex-col">
      <PageIntro title="Memory" />
      <OrganizationMemorySection />
      <OrganizationMemoryProviderSection />
      <OrganizationOwnedMemoryProvidersSection />
    </div>
  )
}
