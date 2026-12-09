/**
 * Provider error classification for the orchestrator's retry/dispatch path.
 *
 * The Claudio backend reports failures on the wire as
 *   {"error": {"code", "message", "retryable", "details"}}
 * (the contract documented in src/clams/claudio_client.py). A budget /
 * usage-limit error that the provider explicitly marks `retryable: false`
 * means the spend can never succeed again until an operator intervenes:
 * re-dispatching or retrying the affected task only burns further attempts
 * and further budget. The orchestrator must therefore classify such an error
 * as a NON-RETRYABLE infra failure and stop.
 *
 * Error-code vocabulary mirrors the Python DB layer
 * (src/clams/db/repo_tasks.py `on_result`):
 *   - "claudio:unavailable"  transient infra fault  -> free requeue (retryable)
 *   - "claudio:auth"         bad credentials        -> fail fast
 *   - "claudio:error"        generic provider error -> retry ladder
 *   - "infra:budget_limit"   NEW: provider budget/usage limit marked
 *                            retryable:false -> fail the task exactly once,
 *                            no retry ladder and no re-dispatch.
 */

export interface ProviderErrorInit {
  status?: number
  code?: string
  message?: string
  retryable?: boolean
  details?: unknown
}

/** A failure reported by the provider (Claudio) on a chat/run call. */
export class ProviderError extends Error {
  readonly status: number
  readonly code: string
  readonly retryable: boolean
  readonly details: unknown

  constructor(init: ProviderErrorInit) {
    super(init.message ?? `provider error${init.status ? ` ${init.status}` : ""}`)
    this.name = "ProviderError"
    this.status = init.status ?? 0
    this.code = init.code ?? ""
    // Absent marking defaults to retryable: only an explicit
    // `retryable: false` may short-circuit the retry ladder.
    this.retryable = init.retryable ?? true
    this.details = init.details
  }

  /** Parse the wire shape {"error": {"code", "message", "retryable", ...}}. */
  static fromWire(body: unknown, status = 0): ProviderError {
    const err = (body as { error?: Record<string, unknown> } | null)?.error ?? {}
    return new ProviderError({
      status,
      code: typeof err.code === "string" ? err.code : "",
      message: typeof err.message === "string" ? err.message : "",
      retryable: typeof err.retryable === "boolean" ? err.retryable : undefined,
      details: err.details,
    })
  }
}

export const ERROR_CODE_BUDGET_LIMIT = "infra:budget_limit"
export const ERROR_CODE_UNAVAILABLE = "claudio:unavailable"
export const ERROR_CODE_AUTH = "claudio:auth"
export const ERROR_CODE_GENERIC = "claudio:error"

/** Prefix marking a failure as infrastructure-class (mirrors the Python
 * `infra:` / `claudio:` error-code prefixes used by repo_tasks.on_result). */
export const INFRA_PREFIX = "infra:"

const BUDGET_LIMIT_CODE_RE =
  /^(budget|usage[_-]?limit|usage[_-]?quota|quota|spend[_-]?limit)[_-]?.*$/i
const BUDGET_LIMIT_MESSAGE_RE =
  /\b(budget|usage limit|spend limit|quota (exceeded|exhausted)|out of (budget|credit))\b/i

/** True when the error is a provider budget/usage-limit error that the
 * provider itself marked non-retryable — the exact case the orchestrator
 * must not retry or re-dispatch. */
export function isNonRetryableBudgetLimitError(err: ProviderError): boolean {
  if (err.retryable !== false) return false
  return (
    BUDGET_LIMIT_CODE_RE.test(err.code) ||
    BUDGET_LIMIT_MESSAGE_RE.test(`${err.code} ${err.message}`)
  )
}

export interface FailureClassification {
  errorCode: string
  /** Whether the orchestrator may retry / re-dispatch the task at all. */
  retryable: boolean
  /** Infra-class (not the agent's or the code's fault). */
  infra: boolean
}

/** Map a provider error onto an orchestrator error code + retry decision. */
export function classifyProviderError(err: ProviderError): FailureClassification {
  if (isNonRetryableBudgetLimitError(err)) {
    // The provider says further spend cannot succeed: stop dispatching and
    // retrying the affected task entirely.
    return { errorCode: ERROR_CODE_BUDGET_LIMIT, retryable: false, infra: true }
  }
  if (err.status === 401 || err.status === 403) {
    return { errorCode: ERROR_CODE_AUTH, retryable: false, infra: true }
  }
  if (err.code === "unavailable" || err.status === 503) {
    return { errorCode: ERROR_CODE_UNAVAILABLE, retryable: true, infra: true }
  }
  return { errorCode: ERROR_CODE_GENERIC, retryable: err.retryable, infra: false }
}
