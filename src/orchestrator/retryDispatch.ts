/**
 * The orchestrator's retry/dispatch path.
 *
 * `runTaskWithRetry` is the decision loop the executor runs around one task:
 * dispatch it, call the provider, and on failure classify the error and decide
 * whether the task may be retried or re-dispatched at all. It mirrors the
 * retry policy of the Python DB layer (src/clams/db/repo_tasks.py
 * `on_result`):
 *
 *   - transient infra fault ("claudio:unavailable") -> free requeue: the
 *     attempt is handed back and the task is re-dispatched without consuming
 *     the retry budget;
 *   - NON-RETRYABLE infra failure ("infra:budget_limit": a provider
 *     budget/usage-limit error marked retryable:false) -> the task fails
 *     exactly once: no retry ladder, no re-dispatch, no further budget spend;
 *   - any other failure -> the bounded retry ladder (retry while attempts
 *     remain, then fail).
 */

import {
  ProviderError,
  classifyProviderError,
  INFRA_PREFIX,
} from "./providerErrors"

export type TaskStatus = "ready" | "running" | "success" | "failed"

export interface TaskRow {
  taskId: string
  /** The attempt number this dispatch runs under (1-based). */
  attempt: number
  maxAttempts: number
  status: TaskStatus
}

export type FailureClass = "infra" | "code" | "none"

export interface DispatchOutcome {
  status: "success" | "failed" | "ready"
  /** Retries consumed (ladder rungs taken after the first dispatch). */
  retries: number
  /** Total dispatches performed, including the first. */
  dispatches: number
  /** Free infra requeues performed (attempt-preserving). */
  requeues: number
  errorCode: string
  failureClass: FailureClass
}

/** Runs one attempt of the task against the provider; throws ProviderError
 * when the provider rejects the call. */
export type Invoke = (attempt: number) => void

export interface RetryOptions {
  /** Safety bound for the attempt-preserving infra requeue loop (the Python
   * side bounds it with the watchdog's health gate instead). */
  maxInfraRequeues?: number
}

function asProviderError(e: unknown): ProviderError {
  return e instanceof ProviderError
    ? e
    : new ProviderError({ message: String(e), retryable: true })
}

/**
 * Dispatch a task and apply the retry policy to whatever the provider throws.
 *
 * A non-retryable infra failure (provider budget/usage limit marked
 * retryable:false) short-circuits everything else: the task fails on the
 * first dispatch with an `infra:` error code, zero retries and zero
 * re-dispatches.
 */
export function runTaskWithRetry(
  task: TaskRow,
  invoke: Invoke,
  opts: RetryOptions = {},
): DispatchOutcome {
  const maxInfraRequeues = opts.maxInfraRequeues ?? 3
  let attempt = Math.max(1, task.attempt)
  let dispatches = 0
  let retries = 0
  let requeues = 0

  for (;;) {
    dispatches++
    try {
      invoke(attempt)
      return {
        status: "success",
        retries,
        dispatches,
        requeues,
        errorCode: "",
        failureClass: "none",
      }
    } catch (e) {
      const cls = classifyProviderError(asProviderError(e))

      if (cls.infra && !cls.retryable) {
        // The provider itself declared this unrecoverable (budget/usage
        // limit, retryable:false): stop here. Failing the task exactly once
        // is what keeps further retries and further budget from being spent.
        return {
          status: "failed",
          retries,
          dispatches,
          requeues,
          errorCode: cls.errorCode,
          failureClass: "infra",
        }
      }

      if (cls.infra && cls.retryable) {
        // Transient infra fault: free requeue, attempt preserved.
        requeues++
        if (requeues >= maxInfraRequeues) {
          // Out of requeue headroom in this loop: hand the task back as
          // ready (the planner-side watchdog re-dispatches it later).
          return {
            status: "ready",
            retries,
            dispatches,
            requeues,
            errorCode: cls.errorCode,
            failureClass: "infra",
          }
        }
        continue
      }

      if (attempt < task.maxAttempts) {
        attempt++
        retries++
        continue
      }
      return {
        status: "failed",
        retries,
        dispatches,
        requeues,
        errorCode: cls.errorCode,
        failureClass: "code",
      }
    }
  }
}

/** True when a recorded failure was an infra-class failure (mirrors
 * `error_code.startswith(INFRA_ERROR_CODES)` style checks on the Python side). */
export function isInfraErrorCode(errorCode: string): boolean {
  return errorCode.startsWith(INFRA_PREFIX) || errorCode.startsWith("claudio:")
}
