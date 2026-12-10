import { describe, expect, it } from "vitest"

import {
  choiceValue,
  inheritChoice,
  optionChoice,
  parseChoice,
} from "@/features/memory/memoryProviderLabels"
import { BUILTIN_OPTION, providerOption } from "@/tests/memoryProviders"

describe("memory provider choices", () => {
  it("round-trips each level's choice through one picker value", () => {
    for (const [mode, id] of [
      ["inherit", null],
      ["builtin", null],
      ["external", "prov-1"],
    ] as const) {
      expect(parseChoice(choiceValue(mode, id))).toEqual({
        mode,
        provider_id: id,
      })
    }
  })

  it("names what inheriting gives", () => {
    expect(inheritChoice("Deployment default", BUILTIN_OPTION).label).toBe(
      "Deployment default (Otari memory)",
    )
    expect(inheritChoice("Organization's choice", providerOption()).label).toBe(
      "Organization's choice (Cloud memory)",
    )
  })

  it("keeps a provider the organization's localities leave out listed and disabled", () => {
    expect(optionChoice(providerOption({ allowed: false }))).toEqual({
      value: "external:prov-cloud",
      label: "Cloud memory",
      description: "Cloud, not allowed by this organization",
      isDisabled: true,
    })
    expect(optionChoice(BUILTIN_OPTION)).toMatchObject({
      value: "builtin",
      description: "This deployment",
      isDisabled: false,
    })
  })

  it("says which providers the organization connected itself", () => {
    expect(
      optionChoice(providerOption({ organization_owned: true })).description,
    ).toBe("Cloud, connected by this organization")
    expect(optionChoice(providerOption()).description).toBe("Cloud")
  })
})
