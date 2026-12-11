/**
 * Dependency-aware gate running: when a branch diff adds or modifies a
 * dependency manifest (package.json / JS lockfiles, requirements*.txt,
 * pyproject.toml, go.mod, Cargo.toml), the gate runner must execute the
 * matching install command *before* the gate command. The order is asserted
 * on a recorded command log produced by an injected fake runner. A branch
 * with no manifest changes must run the gate with no install step.
 */
import { describe, expect, it } from "vitest"

import {
  type ChangedFile,
  type CommandLogEntry,
  type CommandRunner,
  detectInstallSteps,
  runGateWithDependencyInstall,
} from "../src/orchestrator/gateDependencyInstall"
import { detectGateCommand } from "../src/orchestrator/gateCommand"

/** Fake executor: records every command it is asked to run (with the
 * directory it runs in) and returns a fixed exit code per command. */
function recordingRunner(
  exitCode: (command: string) => number = () => 0,
): { log: string[]; entries: CommandLogEntry[]; run: CommandRunner } {
  const log: string[] = []
  const entries: CommandLogEntry[] = []
  return {
    log,
    entries,
    run: (command, dir) => {
      log.push(dir === "." ? command : `cd ${dir} && ${command}`)
      return exitCode(command)
    },
  }
}

function diff(...specs: Array<[string, ChangedFile["status"]]>): ChangedFile[] {
  return specs.map(([path, status]) => ({ path, status }))
}

describe("install detection from a simulated branch diff", () => {
  it("added package.json triggers npm install", () => {
    const steps = detectInstallSteps(diff(["package.json", "added"]))
    expect(steps).toHaveLength(1)
    expect(steps[0].command).toBe("npm install")
    expect(steps[0].ecosystem).toBe("js")
  })

  it("modified package.json triggers npm install", () => {
    const steps = detectInstallSteps(diff(["package.json", "modified"]))
    expect(steps.map((s) => s.command)).toEqual(["npm install"])
  })

  it("lockfiles pick the package manager: pnpm, yarn, npm", () => {
    expect(
      detectInstallSteps(diff(["pnpm-lock.yaml", "modified"]), new Map()).map(
        (s) => s.command,
      ),
    ).toEqual(["pnpm install"])
    expect(
      detectInstallSteps(diff(["yarn.lock", "added"])).map((s) => s.command),
    ).toEqual(["yarn install"])
    expect(
      detectInstallSteps(diff(["package-lock.json", "modified"])).map(
        (s) => s.command,
      ),
    ).toEqual(["npm install"])
  })

  it("package.json modified with a pnpm lockfile in the repo snapshot installs with pnpm", () => {
    const snapshot = new Map([
      ["package.json", JSON.stringify({ scripts: { test: "vitest run" } })],
      ["pnpm-lock.yaml", "lockfileVersion: '9.0'\n"],
    ])
    const steps = detectInstallSteps(diff(["package.json", "modified"]), snapshot)
    expect(steps.map((s) => s.command)).toEqual(["pnpm install"])
  })

  it("requirements.txt triggers pip install -r", () => {
    const steps = detectInstallSteps(diff(["requirements.txt", "modified"]))
    expect(steps).toHaveLength(1)
    expect(steps[0].ecosystem).toBe("python")
    expect(steps[0].command).toBe("pip install -r requirements.txt")
  })

  it("requirements-dev.txt also triggers a matching pip install -r", () => {
    const steps = detectInstallSteps(diff(["requirements-dev.txt", "added"]))
    expect(steps.map((s) => s.command)).toEqual([
      "pip install -r requirements-dev.txt",
    ])
  })

  it("pyproject.toml triggers pip install -e .", () => {
    const steps = detectInstallSteps(diff(["pyproject.toml", "added"]))
    expect(steps).toHaveLength(1)
    expect(steps[0].ecosystem).toBe("python")
    expect(steps[0].command).toBe("pip install -e .")
  })

  it("go.mod triggers go mod download", () => {
    const steps = detectInstallSteps(diff(["go.mod", "modified"]))
    expect(steps).toHaveLength(1)
    expect(steps[0].ecosystem).toBe("go")
    expect(steps[0].command).toBe("go mod download")
  })

  it("Cargo.toml triggers cargo fetch", () => {
    const steps = detectInstallSteps(diff(["Cargo.toml", "added"]))
    expect(steps).toHaveLength(1)
    expect(steps[0].ecosystem).toBe("rust")
    expect(steps[0].command).toBe("cargo fetch")
  })

  it("deleted or renamed manifests do not trigger installs", () => {
    expect(
      detectInstallSteps(
        diff(["package.json", "deleted"], ["go.mod", "renamed"]),
      ),
    ).toEqual([])
  })

  it("non-manifest changes produce no install steps", () => {
    expect(
      detectInstallSteps(
        diff(["src/app.ts", "modified"], ["README.md", "added"]),
      ),
    ).toEqual([])
  })

  it("multiple manifests in one directory yield one step per ecosystem, deterministically ordered", () => {
    const steps = detectInstallSteps(
      diff(
        ["Cargo.toml", "modified"],
        ["go.mod", "added"],
        ["package.json", "modified"],
        ["package-lock.json", "modified"],
      ),
    )
    // js dedupes to a single install; order is js -> go -> rust at the root
    expect(steps.map((s) => s.command)).toEqual([
      "npm install",
      "go mod download",
      "cargo fetch",
    ])
  })

  it("nested manifests install in their own directory", () => {
    const steps = detectInstallSteps(diff(["services/api/go.mod", "modified"]))
    expect(steps).toHaveLength(1)
    expect(steps[0].dir).toBe("services/api")
    expect(steps[0].command).toBe("go mod download")
  })
})

describe("gate runner: install commands run before the gate command", () => {
  it("added package.json: recorded log is [npm install, gate]", async () => {
    const r = recordingRunner()
    const result = await runGateWithDependencyInstall({
      diff: diff(["package.json", "added"]),
      gate: "npm test",
      runCommand: r.run,
    })
    expect(r.log).toEqual(["npm install", "npm test"])
    expect(result.log.map((e) => e.phase)).toEqual(["install", "gate"])
    expect(result.passed).toBe(true)
    expect(result.gateExitCode).toBe(0)
  })

  it("modified pyproject.toml: pip install -e . precedes the gate", async () => {
    const r = recordingRunner()
    await runGateWithDependencyInstall({
      diff: diff(["pyproject.toml", "modified"]),
      gate: "pytest -q",
      runCommand: r.run,
    })
    expect(r.log).toEqual(["pip install -e .", "pytest -q"])
  })

  it("modified requirements.txt: pip install -r precedes the gate", async () => {
    const r = recordingRunner()
    await runGateWithDependencyInstall({
      diff: diff(["requirements.txt", "modified"]),
      gate: "pytest -q",
      runCommand: r.run,
    })
    expect(r.log).toEqual(["pip install -r requirements.txt", "pytest -q"])
  })

  it("modified go.mod: go mod download precedes the gate", async () => {
    const r = recordingRunner()
    await runGateWithDependencyInstall({
      diff: diff(["go.mod", "modified"]),
      gate: "go test ./...",
      runCommand: r.run,
    })
    expect(r.log).toEqual(["go mod download", "go test ./..."])
  })

  it("modified Cargo.toml: cargo fetch precedes the gate", async () => {
    const r = recordingRunner()
    await runGateWithDependencyInstall({
      diff: diff(["Cargo.toml", "modified"]),
      gate: "cargo test",
      runCommand: r.run,
    })
    expect(r.log).toEqual(["cargo fetch", "cargo test"])
  })

  it("pnpm lockfile change installs with pnpm before the gate", async () => {
    const r = recordingRunner()
    await runGateWithDependencyInstall({
      diff: diff(["pnpm-lock.yaml", "modified"]),
      gate: "pnpm test",
      runCommand: r.run,
    })
    expect(r.log).toEqual(["pnpm install", "pnpm test"])
  })

  it("multi-ecosystem diff runs every install before the gate, in order", async () => {
    const r = recordingRunner()
    const result = await runGateWithDependencyInstall({
      diff: diff(
        ["package.json", "added"],
        ["pyproject.toml", "modified"],
        ["go.mod", "modified"],
      ),
      gate: "make gate",
      runCommand: r.run,
    })
    expect(r.log).toEqual([
      "npm install",
      "pip install -e .",
      "go mod download",
      "make gate",
    ])
    // the gate is the last entry and every install precedes it
    const gateIndex = result.log.findIndex((e) => e.phase === "gate")
    expect(gateIndex).toBe(result.log.length - 1)
    expect(result.log.slice(0, gateIndex).every((e) => e.phase === "install")).toBe(true)
  })

  it("nested manifest installs in its directory before the root gate", async () => {
    const r = recordingRunner()
    await runGateWithDependencyInstall({
      diff: diff(["services/api/go.mod", "added"]),
      gate: "make gate",
      runCommand: r.run,
    })
    expect(r.log).toEqual(["cd services/api && go mod download", "make gate"])
  })

  it("gate command may be supplied as a detected GateCommand object", async () => {
    const r = recordingRunner()
    const repoFiles = new Map([
      ["package.json", JSON.stringify({ scripts: { test: "vitest run" } })],
      ["yarn.lock", "# yarn lockfile v1\n"],
    ])
    const gate = detectGateCommand(repoFiles)
    const result = await runGateWithDependencyInstall({
      diff: diff(["package.json", "modified"]),
      gate,
      repoFiles,
      runCommand: r.run,
    })
    expect(r.log).toEqual(["yarn install", "yarn test"])
    expect(result.gateCommand).toBe("yarn test")
  })

  it("promise-returning runners are awaited: order stays install-then-gate", async () => {
    const log: string[] = []
    const run: CommandRunner = async (command) => {
      // resolve on a later macrotask so a missing await would reorder the log
      await new Promise((resolve) => setTimeout(resolve, 0))
      log.push(command)
      return 0
    }
    await runGateWithDependencyInstall({
      diff: diff(["pyproject.toml", "added"], ["go.mod", "modified"]),
      gate: "make gate",
      runCommand: run,
    })
    expect(log).toEqual(["pip install -e .", "go mod download", "make gate"])
  })

  it("gate command is detected from repoFiles when not passed", async () => {
    const r = recordingRunner()
    const repoFiles = new Map([["go.mod", "module m\n"]])
    const result = await runGateWithDependencyInstall({
      diff: diff(["go.mod", "modified"]),
      repoFiles,
      runCommand: r.run,
    })
    expect(r.log).toEqual(["go mod download", "go test ./..."])
    expect(result.gateCommand).toBe("go test ./...")
  })
})

describe("no manifest changes: gate runs with no install step", () => {
  it("code-only diff records exactly the gate command", async () => {
    const r = recordingRunner()
    const result = await runGateWithDependencyInstall({
      diff: diff(["src/app.ts", "modified"], ["README.md", "added"]),
      gate: "npm test",
      runCommand: r.run,
    })
    expect(r.log).toEqual(["npm test"])
    expect(result.installCommands).toEqual([])
    expect(result.log).toHaveLength(1)
    expect(result.log[0].phase).toBe("gate")
    expect(result.passed).toBe(true)
  })

  it("empty diff runs the gate alone", async () => {
    const r = recordingRunner()
    await runGateWithDependencyInstall({
      diff: [],
      gate: "pytest -q",
      runCommand: r.run,
    })
    expect(r.log).toEqual(["pytest -q"])
  })
})

describe("install failure stops the run before the gate", () => {
  it("non-zero install exit skips the gate and reports the failure", async () => {
    const r = recordingRunner((cmd) => (cmd === "npm install" ? 1 : 0))
    const result = await runGateWithDependencyInstall({
      diff: diff(["package.json", "added"]),
      gate: "npm test",
      runCommand: r.run,
    })
    expect(r.log).toEqual(["npm install"])
    expect(result.failedInstall).toBe("npm install")
    expect(result.gateExitCode).toBeNull()
    expect(result.passed).toBe(false)
    expect(result.log.some((e) => e.phase === "gate")).toBe(false)
  })

  it("a failing second install stops before the gate", async () => {
    const r = recordingRunner((cmd) => (cmd === "go mod download" ? 2 : 0))
    const result = await runGateWithDependencyInstall({
      diff: diff(["package.json", "added"], ["go.mod", "modified"]),
      gate: "make gate",
      runCommand: r.run,
    })
    expect(r.log).toEqual(["npm install", "go mod download"])
    expect(result.failedInstall).toBe("go mod download")
    expect(result.passed).toBe(false)
  })
})
