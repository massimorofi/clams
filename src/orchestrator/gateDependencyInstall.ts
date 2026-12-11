/**
 * Dependency-aware gate running.
 *
 * When a branch adds or modifies a dependency manifest — `package.json` or a
 * JS lockfile, `requirements*.txt`, `pyproject.toml`, `go.mod`, `Cargo.toml` —
 * the gate runner must install the dependencies *before* executing the gate
 * command, so a missing-dependency error is not misreported as a task failure.
 *
 * `detectInstallSteps` turns a simulated branch diff (changed file paths with
 * add/modify statuses) into the matching install steps:
 *
 *   - `package.json` / `package-lock.json` / `npm-shrinkwrap.json` -> `npm install`
 *   - `pnpm-lock.yaml` / `pnpm-lock.yml`                           -> `pnpm install`
 *   - `yarn.lock`                                                  -> `yarn install`
 *     (the JS package manager follows the lockfile present in the changed
 *     diff first, then the repo snapshot, defaulting to npm — same precedence
 *     as gate command detection)
 *   - `requirements*.txt` -> `pip install -r <file>`
 *   - `pyproject.toml`    -> `pip install -e .`
 *   - `go.mod`            -> `go mod download`
 *   - `Cargo.toml`        -> `cargo fetch`
 *
 * Only `added` and `modified` statuses trigger an install; deletions and
 * renames do not. Manifests nested in a subdirectory (monorepos) install in
 * that directory. Steps are deduplicated per (directory, command) and emitted
 * in a deterministic order: repo root first, then subdirectories
 * lexicographically; within a directory js -> requirements -> pyproject ->
 * go -> rust.
 *
 * `runGateWithDependencyInstall` executes those steps through an injectable
 * command runner and records every command in a log, so the install-before-
 * gate order is observable. A failing install stops the run before the gate
 * command (the gate would only fail for the same missing dependencies).
 */

import { spawnSync } from "node:child_process"
import { join } from "node:path"

import { type GateCommand, type RepoFiles, detectGateCommand } from "./gateCommand"

/** Git-style status of a file in a branch diff. */
export type DiffStatus = "added" | "modified" | "deleted" | "renamed"

export interface ChangedFile {
  /** Repo-relative path of the changed file. */
  path: string
  status: DiffStatus
}

export type DependencyEcosystem = "js" | "python" | "go" | "rust"

export interface InstallStep {
  ecosystem: DependencyEcosystem
  /** Repo-relative manifest path that triggered this step. */
  manifest: string
  /** Repo-relative directory the install runs in ("." for the repo root). */
  dir: string
  /** The install command to run before the gate. */
  command: string
}

/** One entry of the recorded command log, in execution order. */
export interface CommandLogEntry {
  phase: "install" | "gate"
  command: string
  /** Repo-relative directory the command runs in ("." for the repo root). */
  dir: string
}

/** Executes one command in `dir` (repo-relative) and resolves to its exit
 * code. Injectable so tests can record the command order without spawning. */
export type CommandRunner = (command: string, dir: string) => number | Promise<number>

export interface GateRunOptions {
  /** The simulated branch diff driving install detection. */
  diff: ChangedFile[]
  /** Gate command to run after the installs: a `GateCommand` (e.g. from
   * `detectGateCommand`) or a plain command string. When omitted it is
   * detected from `repoFiles`. */
  gate?: GateCommand | string
  /** Snapshot of the repo's signal files, used for JS package-manager
   * detection and, when `gate` is omitted, for gate-command detection. */
  repoFiles?: RepoFiles
  /** Executor for one command. Defaults to running it through the shell
   * inside `repoDir`. */
  runCommand?: CommandRunner
  /** Repository directory the default shell runner executes in
   * (defaults to the process cwd). */
  repoDir?: string
}

export interface GateRunResult {
  /** Every command executed, in order, tagged with its phase. */
  log: CommandLogEntry[]
  /** The install commands that were scheduled (before any failure). */
  installCommands: string[]
  /** The gate command that was (or would have been) executed. */
  gateCommand: string
  /** The install command that failed, or null when all installs succeeded. */
  failedInstall: string | null
  /** Gate exit code, or null when the gate never ran. */
  gateExitCode: number | null
  /** True only when every install and the gate exited 0. */
  passed: boolean
}

function normalizePath(path: string): string {
  return path.replace(/\\/g, "/").replace(/^\.\//, "").replace(/^\//, "")
}

function dirOf(path: string): string {
  const idx = path.lastIndexOf("/")
  return idx === -1 ? "." : path.slice(0, idx)
}

function baseOf(path: string): string {
  return path.slice(path.lastIndexOf("/") + 1)
}

/** JS lockfile basename -> the package manager it implies. */
const JS_LOCKFILES: ReadonlyMap<string, "pnpm" | "yarn" | "npm"> = new Map([
  ["pnpm-lock.yaml", "pnpm"],
  ["pnpm-lock.yml", "pnpm"],
  ["yarn.lock", "yarn"],
  ["package-lock.json", "npm"],
  ["npm-shrinkwrap.json", "npm"],
])

const REQUIREMENTS_RE = /^requirements(-[A-Za-z0-9._-]+)?\.txt$/

type ManifestKind = "js" | "requirements" | "pyproject" | "go" | "rust"

/** Fixed emission order within a directory (see module doc). */
const KIND_ORDER: ManifestKind[] = ["js", "requirements", "pyproject", "go", "rust"]

function manifestKind(path: string): ManifestKind | null {
  const base = baseOf(path)
  if (base === "package.json" || JS_LOCKFILES.has(base)) return "js"
  if (REQUIREMENTS_RE.test(base)) return "requirements"
  if (base === "pyproject.toml") return "pyproject"
  if (base === "go.mod") return "go"
  if (base === "Cargo.toml") return "rust"
  return null
}

function repoFileKeys(files?: RepoFiles): string[] {
  if (!files) return []
  if (files instanceof Map) return [...files.keys()].map(normalizePath)
  return Object.keys(files).map(normalizePath)
}

/** Package manager for a JS manifest directory: lockfiles seen in the diff
 * first, then the repo snapshot, defaulting to npm (pnpm > yarn > npm
 * precedence, matching gate command detection). */
function jsPackageManager(
  dir: string,
  diffPaths: string[],
  snapshotKeys: string[],
): "pnpm" | "yarn" | "npm" {
  for (const paths of [diffPaths, snapshotKeys]) {
    const basenames = new Set(
      paths.filter((p) => dirOf(p) === dir).map(baseOf),
    )
    if (basenames.has("pnpm-lock.yaml") || basenames.has("pnpm-lock.yml")) return "pnpm"
    if (basenames.has("yarn.lock")) return "yarn"
    if (basenames.has("package-lock.json") || basenames.has("npm-shrinkwrap.json")) return "npm"
  }
  return "npm"
}

/**
 * Map a simulated branch diff to the dependency install steps the gate must
 * run first. Only `added` / `modified` manifests count; the result is
 * deduplicated per (directory, command) and deterministically ordered.
 */
export function detectInstallSteps(
  diff: ChangedFile[],
  repoFiles?: RepoFiles,
): InstallStep[] {
  const changed = diff.filter(
    (f) => f.status === "added" || f.status === "modified",
  )
  const changedPaths = changed.map((f) => normalizePath(f.path))
  const snapshotKeys = repoFileKeys(repoFiles)

  // dir -> kind -> the (lexicographically first) manifest path that triggered it
  const triggers = new Map<string, Map<ManifestKind, string>>()
  for (const p of [...changedPaths].sort()) {
    const kind = manifestKind(p)
    if (kind === null) continue
    const dir = dirOf(p)
    let kinds = triggers.get(dir)
    if (!kinds) {
      kinds = new Map()
      triggers.set(dir, kinds)
    }
    if (!kinds.has(kind)) kinds.set(kind, p)
  }

  const dirs = [...triggers.keys()].sort((a, b) =>
    a === b ? 0 : a === "." ? -1 : b === "." ? 1 : a < b ? -1 : 1,
  )

  const steps: InstallStep[] = []
  const seen = new Set<string>()
  for (const dir of dirs) {
    const kinds = triggers.get(dir)!
    for (const kind of KIND_ORDER) {
      const manifest = kinds.get(kind)
      if (manifest === undefined) continue
      let command: string
      let ecosystem: DependencyEcosystem
      switch (kind) {
        case "js":
          ecosystem = "js"
          command = `${jsPackageManager(dir, changedPaths, snapshotKeys)} install`
          break
        case "requirements":
          ecosystem = "python"
          command = `pip install -r ${baseOf(manifest)}`
          break
        case "pyproject":
          ecosystem = "python"
          command = "pip install -e ."
          break
        case "go":
          ecosystem = "go"
          command = "go mod download"
          break
        case "rust":
          ecosystem = "rust"
          command = "cargo fetch"
          break
      }
      const key = `${dir}\u0000${command}`
      if (seen.has(key)) continue
      seen.add(key)
      steps.push({ ecosystem, manifest, dir, command })
    }
  }
  return steps
}

function resolveGateCommand(opts: GateRunOptions): string {
  if (typeof opts.gate === "string" && opts.gate.trim() !== "") return opts.gate
  if (opts.gate && typeof opts.gate === "object") return opts.gate.command
  if (opts.repoFiles) return detectGateCommand(opts.repoFiles).command
  throw new Error(
    "runGateWithDependencyInstall: pass `gate` or `repoFiles` so the gate command can be determined",
  )
}

function shellRunner(repoDir: string): CommandRunner {
  return (command, dir) => {
    const res = spawnSync(command, {
      shell: true,
      cwd: join(repoDir, dir),
      stdio: "ignore",
    })
    return res.status ?? 1
  }
}

/**
 * Run the gate for a branch: install the dependencies of every manifest the
 * diff adds or modifies, then execute the gate command. Every executed
 * command is appended to the returned log in order, so a caller (and a test)
 * can observe that installs precede the gate. A non-zero install exit stops
 * the run before the gate command.
 */
export async function runGateWithDependencyInstall(
  opts: GateRunOptions,
): Promise<GateRunResult> {
  const gateCommand = resolveGateCommand(opts)
  const steps = detectInstallSteps(opts.diff, opts.repoFiles)
  const run = opts.runCommand ?? shellRunner(opts.repoDir ?? process.cwd())
  const installCommands = steps.map((s) => s.command)
  const log: CommandLogEntry[] = []

  for (const step of steps) {
    log.push({ phase: "install", command: step.command, dir: step.dir })
    const code = await run(step.command, step.dir)
    if (code !== 0) {
      return {
        log,
        installCommands,
        gateCommand,
        failedInstall: step.command,
        gateExitCode: null,
        passed: false,
      }
    }
  }

  log.push({ phase: "gate", command: gateCommand, dir: "." })
  const gateExitCode = await run(gateCommand, ".")
  return {
    log,
    installCommands,
    gateCommand,
    failedInstall: null,
    gateExitCode,
    passed: gateExitCode === 0,
  }
}
