/**
 * planner-gates — the planner's gate-command generation for a task brief.
 *
 * Before this module the planner emitted every task's `run` gates from a
 * hardcoded Node typecheck-or-build default and mandated a Node self-check
 * script (`scripts/<task>-selfcheck.mjs` shelling out to a `python3` probe)
 * regardless of what the target repository actually is. On a Python-only
 * target that produced gates that could never pass meaningfully: the default
 * invoked tooling for a package the repo never declared, and the mandated
 * wrapper was a Node artifact probing a Python project.
 *
 * This module replaces both behaviours with detection:
 *
 *   1. `run` gates come from `detectToolchains(repoRoot)` (toolchain-detect):
 *      typecheck/build/test commands derived only from manifests the target
 *      repo actually declares. There is no hardcoded command string here at
 *      all — a repo with no manifests gets toolchain-detect's documented safe
 *      generic fallback (POSIX builtins), never a Node command.
 *   2. A self-check script is mandated **only for Node targets** (a Node
 *      script is a native artifact there, and it runs the repo's own runner).
 *      For Python (and Go/Rust/fallback) targets `selfCheck` is null: the
 *      detected run gates are the verification, and no `.mjs` wrapper —
 *      least of all one shelling out to `python3` — is imposed.
 *
 * Uses only Node built-ins and the sibling toolchain-detect module, so it is
 * exercised directly by `node --test` with no build step.
 */
import { detectToolchains } from "./toolchain-detect.mjs"

/** Gate kinds emitted into `run`, in execution order. */
export const GATE_KINDS = Object.freeze(["typecheck", "build", "test"])

/**
 * True when a self-check script should be mandated for this target.
 *
 * Only Node targets get one: the self-check is a Node artifact, so mandating
 * it on a Python (or Go/Rust/no-manifest) target is the exact anti-pattern
 * this module removes — a `scripts/*.mjs` wrapper shelling out to a `python3`
 * probe in a repo that never asked for Node.
 */
export function mandatesSelfCheck(detection) {
  return detection.languages.includes("node")
}

/** Slug a task's self-check script after: lowercase, [a-z0-9-] only. */
function selfCheckSlug(task) {
  const raw = String(
    (task && (task.slug || task.id || task.name)) || "task",
  )
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
  return raw || "task"
}

/**
 * The self-check mandate for a Node target, or null when none applies.
 *
 * The mandated script runs the repo's own detected test command — never a
 * `python3` probe — so the wrapper adds task-local structure without
 * inventing a toolchain the target does not declare.
 */
export function planSelfCheck(detection, task) {
  if (!mandatesSelfCheck(detection)) return null
  const slug = selfCheckSlug(task)
  return {
    path: `scripts/${slug}-selfcheck.mjs`,
    command: `node scripts/${slug}-selfcheck.mjs`,
    /** The repo's own runner the self-check script must invoke. */
    runs: [...detection.commands.test],
  }
}

/**
 * Plan one task's gates against a target repository.
 *
 * Returns
 *   {
 *     run: string[],        // gate commands, in typecheck→build→test order,
 *                           // built only from the detected toolchain
 *     selfCheck: {path, command, runs} | null,  // Node targets only
 *     languages: string[],  // what was detected on the target
 *     manifests: string[],  // signal files found at the repo root
 *     fallback: boolean,    // true when no manifest existed at all
 *   }
 * Throws when `repoRoot` is not a directory (propagated from detectToolchains).
 */
export function planTaskGates(repoRoot, task = {}) {
  const detection = detectToolchains(repoRoot)

  const run = []
  const seen = new Set()
  for (const kind of GATE_KINDS) {
    for (const command of detection.commands[kind]) {
      if (!seen.has(command)) {
        seen.add(command)
        run.push(command)
      }
    }
  }

  return {
    run,
    selfCheck: planSelfCheck(detection, task),
    languages: detection.languages,
    manifests: detection.manifests,
    fallback: detection.fallback,
  }
}

export default planTaskGates
