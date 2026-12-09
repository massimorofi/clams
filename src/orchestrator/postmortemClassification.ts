/**
 * Postmortem failure classification: infra (engine/transport) vs task failures.
 *
 * The postmortem report separates two kinds of failure: `infra` — the machine
 * broke — and `taskFailures` — the work was wrong. Engine/transport failures
 * (API transport errors, engine crashes, connection timeouts) are infra
 * events: they say nothing about the quality of the agent's work. When they
 * are recorded with a generic exec class they inflate the task-failure
 * section and bury the genuine semantic failures a reader actually needs.
 * The postmortem generator must therefore re-derive the class from the error
 * itself and place every engine/transport failure under the infra
 * classification, with its own counts.
 *
 * The vocabulary mirrors the Python layers this reports on:
 *   - attempt-row classes (src/clams/db/repo_attempts.py `classify_failure`):
 *     "" | config | infra | needs_input | gate | exec;
 *   - report finding types (src/clams/postmortem/report.py `FINDING_TYPES`):
 *     `infra_failure` for infra-class failures, `task_failed` for genuine
 *     task/semantic failures.
 *
 * The recorded `failureClass` is only a fallback: a failure whose message or
 * error code names an engine crash, a transport fault or a connection timeout
 * is infra no matter which class the attempt row happened to store — that
 * reclassification is exactly the noise this module removes.
 */

import { INFRA_PREFIX } from "./providerErrors"

/** Infra sub-kinds the postmortem counts separately. */
export const INFRA_KIND_API_TRANSPORT = "api_transport"
export const INFRA_KIND_ENGINE_CRASH = "engine_crash"
export const INFRA_KIND_CONNECTION_TIMEOUT = "connection_timeout"
/** Infra-class failure that is not one of the engine/transport kinds
 * (e.g. a provider budget limit) — still infra, counted separately. */
export const INFRA_KIND_OTHER = "other"

export type InfraKind =
  | typeof INFRA_KIND_API_TRANSPORT
  | typeof INFRA_KIND_ENGINE_CRASH
  | typeof INFRA_KIND_CONNECTION_TIMEOUT
  | typeof INFRA_KIND_OTHER

export type PostmortemCategory = "infra" | "task"

/** One failed attempt as the postmortem snapshot records it. */
export interface PostmortemFailure {
  taskId: string
  attempt?: number
  /** Error code recorded on the attempt row (may be empty). */
  errorCode?: string
  /** Failure message / stderr tail (may be empty). */
  message?: string
  /** Coarse class stored with the attempt (gate | exec | infra | config | ...). */
  failureClass?: string
}

export interface ClassifiedFailure {
  taskId: string
  attempt: number
  errorCode: string
  message: string
  category: PostmortemCategory
  /** Report finding type (mirrors report.py FINDING_TYPES). */
  findingType: "infra_failure" | "task_failed"
  /** Present only for infra-class failures. */
  infraKind?: InfraKind
}

export interface PostmortemReport {
  schema_version: string
  report_type: "postmortem"
  totals: { failures: number; infra: number; task: number }
  infra: {
    count: number
    countsByKind: Record<InfraKind, number>
    failures: ClassifiedFailure[]
  }
  taskFailures: {
    count: number
    failures: ClassifiedFailure[]
  }
}

export const POSTMORTEM_SCHEMA_VERSION = "1.0.0"

/** Error-code prefixes that always mean infra (mirrors repo_attempts.py and
 * retryDispatch.isInfraErrorCode). */
const INFRA_CODE_PREFIXES = [INFRA_PREFIX, "claudio:"]

/**
 * Engine crashes: the agent engine (or its child process) died mid-run.
 * Deliberately specific — a task whose own app crashes is a code defect and
 * would not name "engine"/"child process"/a fatal signal here.
 */
const ENGINE_CRASH_RE =
  /\bengine[\s_-]+(?:crash\w*|died|exited|terminated|failure)\b|\bchild[\s_-]+process[\s_-]+(?:crashed|exited|died|was[\s_-]+killed)\b|\b(?:segfault|core[\s_-]+dumped)\b|\bSIG(?:SEGV|ABRT|KILL)\b|\bpanic:|out of memory|\bOOM\b/i

/**
 * API transport errors: the wire between orchestrator and provider broke.
 * Checked before connection timeouts so "gateway timeout" counts as
 * transport, not as a plain connection timeout.
 */
const API_TRANSPORT_RE =
  /\b(?:ECONNRESET|ECONNREFUSED|EHOSTUNREACH|ENETUNREACH|ECONNABORTED|EPIPE)\b|socket[\s_-]+hang[\s_-]?up|connection[\s_-]+(?:reset|closed|aborted|error)|\btransport[\s_-]+(?:error|failure)\b|api[\s_-]+transport|fetch failed|premature close|bad gateway|service unavailable|gateway timeout|upstream connect error|\bHTTP 5\d\d\b/i

/** Connection timeouts: the call never completed within its deadline. */
const CONNECTION_TIMEOUT_RE =
  /\b(?:ETIMEDOUT|ESOCKETTIMEDOUT)\b|connection[\s_-]+(?:timed[\s_-]?out|timeout)|connect[\s_-]+timeout|read[\s_-]+timeout|request[\s_-]+timeout|deadline exceeded|timed out after/i

function hasInfraCodePrefix(errorCode: string): boolean {
  return INFRA_CODE_PREFIXES.some((p) => errorCode.startsWith(p))
}

/**
 * Detect the engine/transport infra kind of one failure from its error code
 * and message. Returns "other" for infra-coded failures that are not
 * engine/transport (e.g. a budget limit), and null when nothing marks the
 * failure as infra.
 */
export function detectInfraKind(failure: PostmortemFailure): InfraKind | null {
  const haystack = `${failure.errorCode ?? ""} ${failure.message ?? ""}`
  if (ENGINE_CRASH_RE.test(haystack)) return INFRA_KIND_ENGINE_CRASH
  if (API_TRANSPORT_RE.test(haystack)) return INFRA_KIND_API_TRANSPORT
  if (CONNECTION_TIMEOUT_RE.test(haystack)) return INFRA_KIND_CONNECTION_TIMEOUT
  if (hasInfraCodePrefix(failure.errorCode ?? "")) return INFRA_KIND_OTHER
  // Fallback: trust the recorded class only when it already says infra/config
  // (the Python report lumps ("infra","config") into infra_failure findings).
  const cls = failure.failureClass ?? ""
  if (cls === "infra" || cls === "config") return INFRA_KIND_OTHER
  return null
}

/**
 * Classify one recorded failure for the postmortem: engine/transport and
 * other infra events go under `infra`; everything else (gate rejections,
 * assertion failures, unmet acceptance criteria) is a genuine task failure.
 */
export function classifyPostmortemFailure(
  failure: PostmortemFailure,
): ClassifiedFailure {
  const kind = detectInfraKind(failure)
  const base: ClassifiedFailure = {
    taskId: failure.taskId,
    attempt: failure.attempt ?? 0,
    errorCode: failure.errorCode ?? "",
    message: failure.message ?? "",
    category: kind === null ? "task" : "infra",
    findingType: kind === null ? "task_failed" : "infra_failure",
  }
  return kind === null ? base : { ...base, infraKind: kind }
}

/**
 * Build the postmortem failure sections from a mixed set of recorded
 * failures. The infra section carries its own total and per-kind counts;
 * the task-failure section counts only genuine task/semantic failures, so
 * engine/transport noise never inflates it.
 */
export function buildPostmortem(
  failures: readonly PostmortemFailure[],
): PostmortemReport {
  const classified = failures.map(classifyPostmortemFailure)
  const infra = classified.filter((f) => f.category === "infra")
  const task = classified.filter((f) => f.category === "task")

  const countsByKind: Record<InfraKind, number> = {
    [INFRA_KIND_API_TRANSPORT]: 0,
    [INFRA_KIND_ENGINE_CRASH]: 0,
    [INFRA_KIND_CONNECTION_TIMEOUT]: 0,
    [INFRA_KIND_OTHER]: 0,
  }
  for (const f of infra) {
    if (f.infraKind) countsByKind[f.infraKind] += 1
  }

  return {
    schema_version: POSTMORTEM_SCHEMA_VERSION,
    report_type: "postmortem",
    totals: { failures: classified.length, infra: infra.length, task: task.length },
    infra: { count: infra.length, countsByKind, failures: infra },
    taskFailures: { count: task.length, failures: task },
  }
}
