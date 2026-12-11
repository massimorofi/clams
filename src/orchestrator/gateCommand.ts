/**
 * Gate command detection.
 *
 * The executor's verification gate must run the repository's *own* test
 * runner, not a hard-coded npm command. Detection inspects the repo's actual
 * test-runner signals — `package.json` scripts and the JS lockfiles
 * (pnpm-lock.yaml / yarn.lock / package-lock.json), pytest/pyproject,
 * `go.mod`, `Cargo.toml` — and builds the gate command from whichever runner
 * is detected. The npm fallback (`npx vitest run`) fires **only** when no
 * other runner is detected at all.
 *
 * Detection order (first match wins, so mixed repos resolve deterministically):
 *
 *   1. go.mod        -> `go test ./...`
 *   2. Cargo.toml    -> `cargo test`
 *   3. pytest signals (pytest.ini, tox.ini, setup.cfg [tool:pytest],
 *      setup.py, pyproject.toml)          -> `pytest -q`
 *   4. package.json with a real test signal (a `test` script, or vitest as a
 *      dependency) -> `<pm> test` / `<pm> exec vitest run`, where `<pm>` is
 *      chosen by the lockfile: pnpm-lock.yaml -> pnpm, yarn.lock -> yarn,
 *      package-lock.json / npm-shrinkwrap.json / none -> npm
 *   5. nothing detected -> npm fallback `npx vitest run` (`detected: false`)
 */

import { readFileSync, statSync } from "node:fs"
import { join } from "node:path"

export type DetectedRunner =
  | "go"
  | "cargo"
  | "pytest"
  | "pnpm"
  | "yarn"
  | "npm"
  | "npm-fallback"

export interface GateCommand {
  /** Which runner the command was built from. */
  runner: DetectedRunner
  /** The command string the gate should execute. */
  command: string
  /** False only for the npm fallback: no runner signal was present. */
  detected: boolean
  /** Repo-relative files that justified the detection (empty for fallback). */
  signals: string[]
}

/** Repo-relative top-level files whose presence (and, for package.json /
 * pyproject.toml, contents) carry runner signals. */
const SIGNAL_FILES = [
  "go.mod",
  "Cargo.toml",
  "pytest.ini",
  "tox.ini",
  "setup.cfg",
  "setup.py",
  "pyproject.toml",
  "package.json",
  "pnpm-lock.yaml",
  "pnpm-lock.yml",
  "yarn.lock",
  "package-lock.json",
  "npm-shrinkwrap.json",
] as const

/** The gate command used when the repo exposes no test-runner signal. */
export const NPM_FALLBACK_COMMAND = "npx vitest run"

/** A repo snapshot: repo-relative path -> file contents. Only the top-level
 * signal files listed above are consulted. */
export type RepoFiles = ReadonlyMap<string, string> | Readonly<Record<string, string>>

function normalizeKey(path: string): string {
  return path.replace(/\\/g, "/").replace(/^\.\//, "").replace(/^\//, "")
}

function toMap(files: RepoFiles): Map<string, string> {
  const m = new Map<string, string>()
  if (files instanceof Map) {
    for (const [k, v] of files) m.set(normalizeKey(k), v)
  } else {
    for (const [k, v] of Object.entries(files)) m.set(normalizeKey(k), v)
  }
  return m
}

/** Read the runner-signal files of a real repository directory into a
 * snapshot map. Missing files are simply absent from the map. */
export function readRepoFiles(dir: string): Map<string, string> {
  const files = new Map<string, string>()
  for (const name of SIGNAL_FILES) {
    try {
      if (statSync(join(dir, name)).isFile()) {
        files.set(name, readFileSync(join(dir, name), "utf8"))
      }
    } catch {
      // unreadable / absent: not a signal
    }
  }
  return files
}

interface PackageJsonShape {
  scripts?: Record<string, unknown>
  dependencies?: Record<string, unknown>
  devDependencies?: Record<string, unknown>
}

function parsePackageJson(raw: string): PackageJsonShape | null {
  try {
    const parsed = JSON.parse(raw) as PackageJsonShape
    return parsed && typeof parsed === "object" ? parsed : null
  } catch {
    return null
  }
}

/** JS package manager implied by the lockfiles present (npm when none). */
function detectPackageManager(files: Map<string, string>): "pnpm" | "yarn" | "npm" {
  if (files.has("pnpm-lock.yaml") || files.has("pnpm-lock.yml")) return "pnpm"
  if (files.has("yarn.lock")) return "yarn"
  return "npm"
}

function hasVitestDependency(pkg: PackageJsonShape): boolean {
  return (
    typeof pkg.devDependencies?.vitest === "string" ||
    typeof pkg.dependencies?.vitest === "string"
  )
}

function hasTestScript(pkg: PackageJsonShape): boolean {
  return typeof pkg.scripts?.test === "string" && pkg.scripts.test.trim() !== ""
}

/** True when pyproject.toml is a Python project marker. (A [tool.pytest.ini_options]
 * section is a stronger signal but any pyproject.toml means pytest is the
 * repo's de-facto runner; the command is the same either way.) */
function isPytestRepo(files: Map<string, string>): string[] {
  const signals: string[] = []
  if (files.has("pytest.ini")) signals.push("pytest.ini")
  if (files.has("tox.ini")) signals.push("tox.ini")
  if (files.has("setup.py")) signals.push("setup.py")
  const setupCfg = files.get("setup.cfg")
  if (setupCfg !== undefined && /\[tool:pytest\]/.test(setupCfg)) signals.push("setup.cfg")
  if (files.has("pyproject.toml")) signals.push("pyproject.toml")
  return signals
}

/**
 * Build the gate command from the repository's detected test runner.
 *
 * `files` is a snapshot of the repo's top-level signal files (see
 * `readRepoFiles`); pass only the files that exist.
 */
export function detectGateCommand(files: RepoFiles): GateCommand {
  const snapshot = toMap(files)

  if (snapshot.has("go.mod")) {
    return {
      runner: "go",
      command: "go test ./...",
      detected: true,
      signals: ["go.mod"],
    }
  }

  if (snapshot.has("Cargo.toml")) {
    return {
      runner: "cargo",
      command: "cargo test",
      detected: true,
      signals: ["Cargo.toml"],
    }
  }

  const pytestSignals = isPytestRepo(snapshot)
  if (pytestSignals.length > 0) {
    return {
      runner: "pytest",
      command: "pytest -q",
      detected: true,
      signals: pytestSignals,
    }
  }

  const rawPkg = snapshot.get("package.json")
  if (rawPkg !== undefined) {
    const pkg = parsePackageJson(rawPkg)
    if (pkg !== null) {
      const pm = detectPackageManager(snapshot)
      const lockSignals = [
        "pnpm-lock.yaml",
        "pnpm-lock.yml",
        "yarn.lock",
        "package-lock.json",
        "npm-shrinkwrap.json",
      ].filter((f) => snapshot.has(f))
      if (hasTestScript(pkg)) {
        return {
          runner: pm,
          command: `${pm} test`,
          detected: true,
          signals: ["package.json", ...lockSignals],
        }
      }
      if (hasVitestDependency(pkg)) {
        return {
          runner: pm,
          command: `${pm} exec vitest run`,
          detected: true,
          signals: ["package.json", ...lockSignals],
        }
      }
      // package.json without a test script or test-framework dependency is
      // not a runner signal: fall through to the npm fallback.
    }
  }

  return {
    runner: "npm-fallback",
    command: NPM_FALLBACK_COMMAND,
    detected: false,
    signals: [],
  }
}

/** Convenience: detect the gate command directly from a repository directory. */
export function detectGateCommandIn(dir: string): GateCommand {
  return detectGateCommand(readRepoFiles(dir))
}
