import { PageIntro } from "@/design-system/layout/PageIntro"
import { OrganizationMemoryProviderSection } from "@/features/memory/OrganizationMemoryProviderSection"
import { OrganizationMemorySection } from "@/features/memory/OrganizationMemorySection"

/**
 * The organization's agent memory: the switch above every workspace's own, and
 * which provider keeps it. The organization rail opens only to its owners and
 * admins, who are the ones these sections answer.
 */
export function OrganizationMemoryPage() {
  return (
    <div className="flex flex-col">
      <PageIntro title="Memory" />
      <OrganizationMemorySection />
      <OrganizationMemoryProviderSection />
    </div>
  )
}
