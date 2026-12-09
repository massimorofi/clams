/**
 * Focused test: the postmortem generator must classify engine/transport
 * failures (API transport errors, engine crashes, connection timeouts) as
 * infra failures, distinct from task/semantic failures, so infra noise does
 * not inflate the task-failure section of the postmortem.
 *
 * A mixed set of failures — engine/transport errors recorded with a generic
 * exec class plus genuine task failures — is fed into `buildPostmortem`; the
 * output must place every transport/engine error under the infra
 * classification with separate counts, and no transport error may appear as
 * a task failure.
 */
import { describe, expect, it } from "vitest"

import {
  INFRA_KIND_API_TRANSPORT,
  INFRA_KIND_CONNECTION_TIMEOUT,
  INFRA_KIND_ENGINE_CRASH,
  INFRA_KIND_OTHER,
  buildPostmortem,
  classifyPostmortemFailure,
  detectInfraKind,
  type PostmortemFailure,
} from "../src/orchestrator/postmortemClassification"

/**
 * Engine/transport failures as the attempt rows record them: the executor
 * stored them with the generic "exec" class (the noise this feature removes).
 */
const ENGINE_TRANSPORT_FAILURES: PostmortemFailure[] = [
  {
    taskId: "t-api-1",
    attempt: 1,
    errorCode: "transport_error",
    message: "API transport error: socket hang up",
    failureClass: "exec",
  },
  {
    taskId: "t-api-2",
    attempt: 2,
    errorCode: "",
    message: "fetch failed: HTTP 502 Bad Gateway from provider",
    failureClass: "exec",
  },
  {
    taskId: "t-engine-1",
    attempt: 1,
    errorCode: "engine_crash",
    message: "engine crashed while streaming the run (SIGSEGV)",
    failureClass: "exec",
  },
  {
    taskId: "t-engine-2",
    attempt: 3,
    errorCode: "",
    message: "child process exited before completing the run",
    failureClass: "exec",
  },
  {
    taskId: "t-timeout-1",
    attempt: 1,
    errorCode: "connection_timeout",
    message: "connection timed out after 30000 ms",
    failureClass: "exec",
  },
  {
    taskId: "t-timeout-2",
    attempt: 2,
    errorCode: "",
    message: "ETIMEDOUT on provider chat call: deadline exceeded",
    failureClass: "exec",
  },
]

/** Genuine task/semantic failures: the work itself was wrong. */
const GENUINE_TASK_FAILURES: PostmortemFailure[] = [
  {
    taskId: "t-gate-1",
    attempt: 2,
    errorCode: "gate:rejected",
    message: "evidence gate rejected the work: 2 of 3 verification checks failed",
    failureClass: "gate",
  },
  {
    taskId: "t-gate-2",
    attempt: 1,
    errorCode: "",
    message: "acceptance criteria not met: summary claims tests pass but they fail",
    failureClass: "gate",
  },
  {
    taskId: "t-assert-1",
    attempt: 3,
    errorCode: "",
    message: "AssertionError: expected 41 to be 42 in test_suite",
    failureClass: "exec",
  },
]

const MIXED = [...ENGINE_TRANSPORT_FAILURES, ...GENUINE_TASK_FAILURES]

const TRANSPORT_TASK_IDS = ENGINE_TRANSPORT_FAILURES.map((f) => f.taskId)

describe("postmortem infra vs task classification", () => {
  const report = buildPostmortem(MIXED)

  it("places every engine/transport error under the infra classification", () => {
    const infraByTaskId = new Map(report.infra.failures.map((f) => [f.taskId, f]))
    for (const failure of ENGINE_TRANSPORT_FAILURES) {
      const entry = infraByTaskId.get(failure.taskId)
      expect(entry, `${failure.taskId} missing from infra section`).toBeDefined()
      expect(entry!.category).toBe("infra")
      expect(entry!.findingType).toBe("infra_failure")
    }
  })

  it("counts each infra kind separately and keeps the task count distinct", () => {
    expect(report.infra.count).toBe(6)
    expect(report.infra.countsByKind).toEqual({
      [INFRA_KIND_API_TRANSPORT]: 2,
      [INFRA_KIND_ENGINE_CRASH]: 2,
      [INFRA_KIND_CONNECTION_TIMEOUT]: 2,
      [INFRA_KIND_OTHER]: 0,
    })
    // Per-kind counts sum to the infra total; the task section is separate.
    const kindSum = Object.values(report.infra.countsByKind).reduce((a, b) => a + b, 0)
    expect(kindSum).toBe(report.infra.count)
    expect(report.taskFailures.count).toBe(GENUINE_TASK_FAILURES.length)
    expect(report.taskFailures.count).not.toBe(report.infra.count)
    expect(report.totals).toEqual({ failures: 9, infra: 6, task: 3 })
  })

  it("assigns the expected infra kind to each transport/engine error", () => {
    const kindOf = (taskId: string) =>
      report.infra.failures.find((f) => f.taskId === taskId)!.infraKind
    expect(kindOf("t-api-1")).toBe(INFRA_KIND_API_TRANSPORT)
    expect(kindOf("t-api-2")).toBe(INFRA_KIND_API_TRANSPORT)
    expect(kindOf("t-engine-1")).toBe(INFRA_KIND_ENGINE_CRASH)
    expect(kindOf("t-engine-2")).toBe(INFRA_KIND_ENGINE_CRASH)
    expect(kindOf("t-timeout-1")).toBe(INFRA_KIND_CONNECTION_TIMEOUT)
    expect(kindOf("t-timeout-2")).toBe(INFRA_KIND_CONNECTION_TIMEOUT)
  })

  it("keeps no transport/engine error in the task-failure section", () => {
    const taskIds = report.taskFailures.failures.map((f) => f.taskId)
    for (const id of TRANSPORT_TASK_IDS) {
      expect(taskIds, `${id} leaked into task failures`).not.toContain(id)
    }
    // The task section holds exactly the genuine task failures.
    expect(taskIds.sort()).toEqual(GENUINE_TASK_FAILURES.map((f) => f.taskId).sort())
    for (const entry of report.taskFailures.failures) {
      expect(entry.category).toBe("task")
      expect(entry.findingType).toBe("task_failed")
      expect(entry.infraKind).toBeUndefined()
    }
  })

  it("reclassifies an engine crash recorded with the generic exec class", () => {
    // The exact noise case: attempt row says "exec", the error says engine crash.
    const cls = classifyPostmortemFailure({
      taskId: "t-noise",
      errorCode: "",
      message: "engine exited unexpectedly (OOM)",
      failureClass: "exec",
    })
    expect(cls.category).toBe("infra")
    expect(cls.infraKind).toBe(INFRA_KIND_ENGINE_CRASH)
    expect(cls.findingType).toBe("infra_failure")
  })

  it("treats non-engine infra codes as infra with their own kind", () => {
    expect(
      detectInfraKind({ taskId: "t-budget", errorCode: "infra:budget_limit" }),
    ).toBe(INFRA_KIND_OTHER)
    expect(
      detectInfraKind({ taskId: "t-unavail", errorCode: "claudio:unavailable" }),
    ).toBe(INFRA_KIND_OTHER)
  })

  it("leaves genuine task failures classified as task", () => {
    for (const failure of GENUINE_TASK_FAILURES) {
      const cls = classifyPostmortemFailure(failure)
      expect(cls.category).toBe("task")
      expect(cls.findingType).toBe("task_failed")
    }
  })
})
