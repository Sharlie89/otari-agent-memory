import { PageIntro } from "@/design-system/layout/PageIntro"
import { OrganizationMemorySection } from "@/features/memory/OrganizationMemorySection"

/**
 * The organization's agent memory: the switch above every workspace's own. The
 * organization rail opens only to its owners and admins, who are the ones this
 * section answers.
 */
export function OrganizationMemoryPage() {
  return (
    <div className="flex flex-col">
      <PageIntro title="Memory" />
      <OrganizationMemorySection />
    </div>
  )
}
