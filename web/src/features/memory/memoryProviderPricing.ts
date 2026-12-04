import type { MemoryProviderOperation, MemoryProviderPricing } from "@/client"

// The rate an operator sets a memory provider, as the form edits it: a price
// per call, and any operation priced apart as `recall=0.002, add=0.01`.

export const MEMORY_OPERATIONS: readonly MemoryProviderOperation[] = [
  "recall",
  "search",
  "get",
  "add",
  "forget",
  "confirm",
  "flag",
  "erase",
]

/** The most one call may be priced at, as the gateway holds it. */
export const MAX_CALL_PRICE = 100

export interface PricingDraft {
  perCall: string
  perOperation: string
}

export function pricingDraft(
  pricing: MemoryProviderPricing | null | undefined,
): PricingDraft {
  return {
    perCall: pricing?.per_call == null ? "" : String(pricing.per_call),
    perOperation: Object.entries(pricing?.per_operation ?? {})
      .map(([operation, price]) => `${operation}=${price}`)
      .join(", "),
  }
}

function price(text: string): number | undefined {
  const value = Number(text.trim())
  return text.trim() !== "" &&
    Number.isFinite(value) &&
    value >= 0 &&
    value <= MAX_CALL_PRICE
    ? value
    : undefined
}

function isOperation(name: string): name is MemoryProviderOperation {
  return (MEMORY_OPERATIONS as readonly string[]).includes(name)
}

/**
 * The pricing a draft names: null for no rate at all, or which field is wrong
 * and why.
 */
export function parsedPricing(
  draft: PricingDraft,
):
  | { pricing: MemoryProviderPricing | null }
  | { field: keyof PricingDraft; error: string } {
  const perCall = draft.perCall.trim() === "" ? null : price(draft.perCall)
  if (perCall === undefined) {
    return {
      field: "perCall",
      error: `A price per call is a number from 0 to ${MAX_CALL_PRICE}.`,
    }
  }
  const perOperation: Partial<Record<MemoryProviderOperation, number>> = {}
  for (const entry of draft.perOperation.split(/[,\n]/)) {
    if (entry.trim() === "") continue
    const [name = "", value = "", ...rest] = entry.split("=")
    const operation = name.trim()
    const amount = price(value)
    if (rest.length > 0 || !isOperation(operation) || amount === undefined) {
      return {
        field: "perOperation",
        error: `Write each as operation=price, with an operation of ${MEMORY_OPERATIONS.join(", ")}.`,
      }
    }
    perOperation[operation] = amount
  }
  if (perCall === null && Object.keys(perOperation).length === 0) {
    return { pricing: null }
  }
  return { pricing: { per_call: perCall, per_operation: perOperation } }
}
