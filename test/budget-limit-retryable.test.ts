/**
 * Focused test: a provider budget/usage-limit error marked `retryable: false`
 * must be classified as a NON-RETRYABLE infra failure by the orchestrator's
 * retry/dispatch path — the task fails exactly once, with zero retries and
 * zero re-dispatches, so no further attempts or budget are consumed.
 */
import { describe, expect, it, vi } from "vitest"

import {
  ERROR_CODE_BUDGET_LIMIT,
  ProviderError,
  classifyProviderError,
  isNonRetryableBudgetLimitError,
} from "../src/orchestrator/providerErrors"
import { runTaskWithRetry } from "../src/orchestrator/retryDispatch"

/** The wire shape Claudio returns for a budget/usage-limit rejection. */
const BUDGET_LIMIT_WIRE = {
  error: {
    code: "budget_exceeded",
    message: "Monthly usage budget exhausted for this account",
    retryable: false,
    details: { limit: "monthly_spend", spent: 500.0, limit_amount: 500.0 },
  },
}

function budgetLimitError(): ProviderError {
  return ProviderError.fromWire(BUDGET_LIMIT_WIRE, 429)
}

describe("provider budget-limit error (retryable:false)", () => {
  it("fails the task exactly once with an infra classification and zero retries/re-dispatches", () => {
    const invoke = vi.fn(() => {
      throw budgetLimitError()
    })
    const task = {
      taskId: "task-1",
      attempt: 1,
      maxAttempts: 3,
      status: "running" as const,
    }

    const outcome = runTaskWithRetry(task, invoke)

    // The provider was called exactly once: no retry, no re-dispatch.
    expect(invoke).toHaveBeenCalledTimes(1)
    // The task failed — exactly once, terminally.
    expect(outcome.status).toBe("failed")
    // ...with an infra classification and the budget-limit error code.
    expect(outcome.failureClass).toBe("infra")
    expect(outcome.errorCode).toBe(ERROR_CODE_BUDGET_LIMIT)
    expect(outcome.errorCode.startsWith("infra:")).toBe(true)
    // ...consuming zero retries and performing a single dispatch.
    expect(outcome.retries).toBe(0)
    expect(outcome.requeues).toBe(0)
    expect(outcome.dispatches).toBe(1)
  })

  it("classifies the wire error as a non-retryable infra failure", () => {
    const err = budgetLimitError()
    expect(err.retryable).toBe(false)
    expect(isNonRetryableBudgetLimitError(err)).toBe(true)

    const cls = classifyProviderError(err)
    expect(cls).toEqual({
      errorCode: "infra:budget_limit",
      retryable: false,
      infra: true,
    })
  })

  it("recognizes usage-limit spellings of the same non-retryable class", () => {
    const usageLimit = new ProviderError({
      status: 429,
      code: "usage_limit_exceeded",
      message: "usage limit reached",
      retryable: false,
    })
    const outcome = runTaskWithRetry(
      { taskId: "task-2", attempt: 1, maxAttempts: 5, status: "running" },
      () => {
        throw usageLimit
      },
    )
    expect(outcome.status).toBe("failed")
    expect(outcome.failureClass).toBe("infra")
    expect(outcome.retries).toBe(0)
    expect(outcome.dispatches).toBe(1)
  })

  it("contrast: a budget error marked retryable:true still uses the retry ladder", () => {
    const transient = new ProviderError({
      status: 429,
      code: "budget_exceeded",
      message: "temporarily over burst budget",
      retryable: true,
    })
    const invoke = vi.fn(() => {
      throw transient
    })
    const outcome = runTaskWithRetry(
      { taskId: "task-3", attempt: 1, maxAttempts: 3, status: "running" },
      invoke,
    )
    // Retryable: the ladder runs to exhaustion (3 dispatches, 2 retries).
    expect(invoke).toHaveBeenCalledTimes(3)
    expect(outcome.status).toBe("failed")
    expect(outcome.retries).toBe(2)
    expect(outcome.dispatches).toBe(3)
  })

  it("contrast: a transient infra fault requeues without consuming retries", () => {
    const unavailable = new ProviderError({
      status: 503,
      code: "unavailable",
      message: "agent container is down",
      retryable: true,
    })
    const outcome = runTaskWithRetry(
      { taskId: "task-4", attempt: 1, maxAttempts: 3, status: "running" },
      () => {
        throw unavailable
      },
      { maxInfraRequeues: 2 },
    )
    expect(outcome.status).toBe("ready")
    expect(outcome.failureClass).toBe("infra")
    expect(outcome.retries).toBe(0)
    // Two attempt-preserving requeue faults are recorded; the second hits the
    // requeue bound and hands the task back ready instead of re-dispatching
    // again — the retry ladder is untouched throughout.
    expect(outcome.requeues).toBe(2)
    expect(outcome.dispatches).toBe(2)
  })
})
