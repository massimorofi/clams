/**
 * toolchain-detect — inspect a target repository root and return the detected
 * language(s) plus concrete typecheck/build/test commands derived **only** from
 * what the repository actually declares.
 *
 * Signal files inspected (all optional, all at the repository root):
 *   package.json, pyproject.toml, requirements*.txt, setup.py, go.mod, Cargo.toml
 *
 * Hard rule: this module never emits a command that requires a package the repo
 * does not declare. Concretely:
 *   - `npm run <script>` is emitted only when that script exists in
 *     package.json; a typescript gate additionally requires `typescript` to be
 *     a declared dependency (so a Python repo never sees `npx tsc`).
 *   - Python checks (`pytest`, `mypy`, `ruff`, `python -m build`) are emitted
 *     only when the tool is declared in pyproject.toml or a requirements file.
 *   - `go` / `cargo` commands are emitted only when go.mod / Cargo.toml exist;
 *     they invoke the language toolchain itself, not an undeclared package.
 *   - A repository with no manifests at all falls back to the documented safe
 *     generic command set in SAFE_GENERIC_COMMANDS (POSIX builtins only).
 *
 * Uses only Node built-ins (node:fs, node:path) and the synchronous fs API so
 * it can be exercised directly by `node --test` with no build step and no
 * external test framework.
 */
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs"
import { join } from "node:path"

/** Manifest file names whose presence marks a toolchain, in report order. */
export const MANIFEST_FILES = Object.freeze([
  "package.json",
  "pyproject.toml",
  "requirements.txt",
  "setup.py",
  "go.mod",
  "Cargo.toml",
])

/**
 * Documented safe generic fallback command set, used only when the repository
 * root contains none of MANIFEST_FILES. Every entry is a POSIX shell builtin:
 * it requires no project packages, can never fail for a missing dependency,
 * and prints why no real check could be derived.
 */
export const SAFE_GENERIC_COMMANDS = Object.freeze({
  typecheck: Object.freeze([
    "echo 'toolchain-detect: no toolchain manifest found; skipping typecheck'",
  ]),
  build: Object.freeze([
    "echo 'toolchain-detect: no toolchain manifest found; skipping build'",
  ]),
  test: Object.freeze([
    "echo 'toolchain-detect: no toolchain manifest found; skipping tests'",
  ]),
})

/** Read a repo-root file, returning null when it is absent or unreadable. */
function readRepoFile(repoRoot, name) {
  const abs = join(repoRoot, name)
  try {
    if (!statSync(abs).isFile()) return null
    return readFileSync(abs, "utf8")
  } catch {
    return null
  }
}

/** Root-level file names matching requirements*.txt (sorted, deterministic). */
function listRequirementsFiles(repoRoot) {
  try {
    return readdirSync(repoRoot, { withFileTypes: true })
      .filter((e) => e.isFile() && /^requirements[^/\\]*\.txt$/.test(e.name))
      .map((e) => e.name)
      .sort()
  } catch {
    return []
  }
}

/** All root-level requirements*.txt contents joined with newlines ("" if none). */
function readRequirementsFiles(repoRoot) {
  return listRequirementsFiles(repoRoot)
    .map((name) => readRepoFile(repoRoot, name))
    .filter((text) => text !== null)
    .join("\n")
}

/* ------------------------------ Node / npm ------------------------------ */

/**
 * Parse package.json. Returns { ok: false } when absent or invalid JSON;
 * invalid JSON yields no commands (nothing can be safely derived from it).
 */
function parsePackageJson(text) {
  if (text === null) return { ok: false }
  try {
    const pkg = JSON.parse(text)
    if (pkg === null || typeof pkg !== "object" || Array.isArray(pkg)) {
      return { ok: false }
    }
    return { ok: true, pkg }
  } catch {
    return { ok: false }
  }
}

/** True when `typescript` is a declared dependency in any dependency block. */
function typescriptDeclared(pkg) {
  const blocks = [
    pkg.dependencies,
    pkg.devDependencies,
    pkg.peerDependencies,
    pkg.optionalDependencies,
  ]
  return blocks.some(
    (block) =>
      block !== null &&
      typeof block === "object" &&
      Object.prototype.hasOwnProperty.call(block, "typescript"),
  )
}

/**
 * Node commands, derived only from scripts that exist in package.json.
 * - test:      the `test` script  -> `npm test`
 * - build:     the `build` script -> `npm run build`
 * - typecheck: a `typecheck`/`type-check` script, but only when `typescript`
 *              is a declared dependency (the typescript gate).
 */
function nodeCommands(pkg) {
  const scripts =
    pkg.scripts !== null && typeof pkg.scripts === "object" ? pkg.scripts : {}
  const has = (name) =>
    Object.prototype.hasOwnProperty.call(scripts, name) &&
    typeof scripts[name] === "string"

  const typecheck = []
  if (typescriptDeclared(pkg)) {
    const script = ["typecheck", "type-check"].find(has)
    if (script) typecheck.push(`npm run ${script}`)
  }
  const build = has("build") ? ["npm run build"] : []
  const test = has("test") ? ["npm test"] : []
  return { typecheck, build, test }
}

/* -------------------------------- Python -------------------------------- */

/**
 * True when `tool` (pytest|mypy|ruff|build) is declared in pyproject.toml,
 * either as a `[tool.<name>...]` section or as a package name inside a
 * dependency array of [project], [project.optional-dependencies],
 * [build-system] or [dependency-groups].
 */
function pyprojectDeclaresTool(text, tool) {
  if (text === null) return false
  const sectionRe = new RegExp(`^\\s*\\[tool\\.${tool}(?:\\.[^\\]]*)?\\]\\s*$`, "m")
  if (sectionRe.test(text)) return true

  const depSections = new Set([
    "project",
    "project.optional-dependencies",
    "build-system",
    "dependency-groups",
  ])
  let section = ""
  let inArray = false
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim()
    if (/^\[[^\]]*\]$/.test(line)) {
      section = line.slice(1, -1)
      inArray = false
      continue
    }
    if (!depSections.has(section)) continue
    const single = line.match(/^\s*[\w"'.-]+\s*=\s*\[([^\]]*)\]/)
    if (single) {
      if (arrayDeclaresPackage(single[1], tool)) return true
      continue
    }
    if (/=\s*\[/.test(line)) {
      inArray = true
      continue
    }
    if (inArray) {
      if (arrayDeclaresPackage(line, tool)) return true
      if (line.includes("]")) inArray = false
    }
  }
  return false
}

/** True when a TOML/requirements item list declares package `tool`. */
function arrayDeclaresPackage(text, tool) {
  return text
    .split(",")
    .some((item) => requirementNameOf(item) === tool)
}

/** Extract the bare lowercase package name from a requirement spec string. */
function requirementNameOf(spec) {
  const cleaned = spec
    .split("#")[0] // strip trailing comment
    .trim()
    .replace(/^["']|["']$/g, "") // strip surrounding quotes
  return cleaned.split(/[[<>=!~;\s]/)[0].toLowerCase()
}

/** True when `tool` is a package name on some line of a requirements file. */
function requirementsDeclaresTool(text, tool) {
  if (!text) return false
  return text
    .split(/\r?\n/)
    .some((raw) => {
      const line = raw.trim()
      if (!line || line.startsWith("-")) return false // skip comments/flags
      return requirementNameOf(line) === tool
    })
}

/**
 * Python commands, emitted only for tools declared in pyproject.toml or a
 * requirements file:
 * - test:      pytest  -> `pytest`
 * - typecheck: mypy    -> `mypy .`   |  ruff -> `ruff check .`
 * - build:     `build` -> `python -m build` (only when the build package is
 *              declared; build-system alone does not provide it)
 */
function pythonCommands(pyprojectText, requirementsText) {
  const declared = (tool) =>
    pyprojectDeclaresTool(pyprojectText, tool) ||
    requirementsDeclaresTool(requirementsText, tool)

  const typecheck = []
  if (declared("mypy")) typecheck.push("mypy .")
  if (declared("ruff")) typecheck.push("ruff check .")
  const build = declared("build") ? ["python -m build"] : []
  const test = declared("pytest") ? ["pytest"] : []
  return { typecheck, build, test }
}

/* ---------------------------- Go / Rust ---------------------------------- */

// go.* and cargo.* invoke the language toolchain itself (the same toolchain
// that go.mod / Cargo.toml presuppose), not a repo-declared package, so they
// are safe to emit whenever the manifest exists.

function goCommands() {
  return {
    typecheck: ["go vet ./..."],
    build: ["go build ./..."],
    test: ["go test ./..."],
  }
}

function rustCommands() {
  return {
    typecheck: ["cargo check"],
    build: ["cargo build"],
    test: ["cargo test"],
  }
}

/* ------------------------------ Detection -------------------------------- */

/**
 * Inspect `repoRoot` and return
 *   {
 *     repoRoot,                       // absolute path that was inspected
 *     languages: string[],            // subset of node|python|go|rust, in that order
 *     manifests: string[],            // signal files actually found
 *     commands: { typecheck, build, test },  // concrete shell command strings
 *     fallback: boolean,              // true when SAFE_GENERIC_COMMANDS was used
 *   }
 * Throws when repoRoot does not exist or is not a directory.
 */
export function detectToolchains(repoRoot) {
  let isDir = false
  try {
    isDir = statSync(repoRoot).isDirectory()
  } catch {
    isDir = false
  }
  if (!isDir) {
    throw new Error(`toolchain-detect: not a directory: ${repoRoot}`)
  }

  const pkgText = readRepoFile(repoRoot, "package.json")
  const pkg = parsePackageJson(pkgText)
  const pyprojectText = readRepoFile(repoRoot, "pyproject.toml")
  const requirementsText = readRequirementsFiles(repoRoot)
  const setupPy = readRepoFile(repoRoot, "setup.py") !== null
  const goMod = readRepoFile(repoRoot, "go.mod") !== null
  const cargoToml = readRepoFile(repoRoot, "Cargo.toml") !== null

  const languages = []
  const commands = { typecheck: [], build: [], test: [] }
  const push = (c) => {
    commands.typecheck.push(...c.typecheck)
    commands.build.push(...c.build)
    commands.test.push(...c.test)
  }

  if (pkgText !== null) {
    // A present-but-invalid package.json still marks the repo as Node; it
    // simply yields no commands, since nothing can be derived from it.
    languages.push("node")
    if (pkg.ok) push(nodeCommands(pkg.pkg))
  }
  const isPython =
    pyprojectText !== null || requirementsText !== "" || setupPy
  if (isPython) {
    languages.push("python")
    push(pythonCommands(pyprojectText, requirementsText))
  }
  if (goMod) {
    languages.push("go")
    push(goCommands())
  }
  if (cargoToml) {
    languages.push("rust")
    push(rustCommands())
  }

  const manifests = MANIFEST_FILES.filter((name) =>
    existsSync(join(repoRoot, name)),
  )
  if (languages.length === 0) {
    // No manifest at all: the documented safe generic command set.
    return {
      repoRoot,
      languages: [],
      manifests,
      commands: {
        typecheck: [...SAFE_GENERIC_COMMANDS.typecheck],
        build: [...SAFE_GENERIC_COMMANDS.build],
        test: [...SAFE_GENERIC_COMMANDS.test],
      },
      fallback: true,
    }
  }

  return { repoRoot, languages, manifests, commands, fallback: false }
}

export default detectToolchains
