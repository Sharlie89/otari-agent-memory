import { describe, expect, it } from "vitest"

import { parsedPricing, pricingDraft } from "./memoryProviderPricing"

describe("memory provider pricing", () => {
  it("reads a price per call and operations priced apart", () => {
    expect(
      parsedPricing({
        perCall: "0.001",
        perOperation: "recall=0.002, add = 0.01",
      }),
    ).toEqual({
      pricing: { per_call: 0.001, per_operation: { recall: 0.002, add: 0.01 } },
    })
  })

  it("reads nothing as no rate, never as a zero price", () => {
    expect(parsedPricing({ perCall: " ", perOperation: "" })).toEqual({
      pricing: null,
    })
  })

  it("names the field that is wrong", () => {
    expect(parsedPricing({ perCall: "-1", perOperation: "" })).toMatchObject({
      field: "perCall",
    })
    expect(parsedPricing({ perCall: "101", perOperation: "" })).toMatchObject({
      field: "perCall",
    })
    expect(
      parsedPricing({ perCall: "", perOperation: "summarize=0.1" }),
    ).toMatchObject({ field: "perOperation" })
    expect(
      parsedPricing({ perCall: "", perOperation: "recall" }),
    ).toMatchObject({ field: "perOperation" })
  })

  it("writes a stored rate back as the form edits it", () => {
    const draft = pricingDraft({
      per_call: 0.001,
      per_operation: { recall: 0.002 },
    })
    expect(draft).toEqual({ perCall: "0.001", perOperation: "recall=0.002" })
    expect(parsedPricing(draft)).toEqual({
      pricing: { per_call: 0.001, per_operation: { recall: 0.002 } },
    })
    expect(pricingDraft(null)).toEqual({ perCall: "", perOperation: "" })
  })
})
