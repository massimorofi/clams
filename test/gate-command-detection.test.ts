/**
 * Gate command detection: the gate command must be built from the repo's
 * actual test-runner signals (package.json scripts and lockfiles,
 * pytest/pyproject, go.mod, Cargo.toml), and the npm fallback
 * (`npx vitest run`) may fire only when no other runner is detected.
 *
 * Each case materializes a fixture repo on disk (a temp directory with the
 * runner's real signal files) and asserts the produced gate command matches
 * the detected runner.
 */
import { afterEach, describe, expect, it } from "vitest"
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { dirname, join } from "node:path"

import {
  NPM_FALLBACK_COMMAND,
  detectGateCommand,
  detectGateCommandIn,
  readRepoFiles,
} from "../src/orchestrator/gateCommand"

const fixtureDirs: string[] = []

/** Build a fixture repo on disk from a map of repo-relative path -> content. */
function fixtureRepo(files: Record<string, string>): string {
  const dir = mkdtempSync(join(tmpdir(), "gate-fixture-"))
  for (const [rel, content] of Object.entries(files)) {
    const abs = join(dir, rel)
    mkdirSync(dirname(abs), { recursive: true })
    writeFileSync(abs, content)
  }
  fixtureDirs.push(dir)
  return dir
}

afterEach(() => {
  while (fixtureDirs.length > 0) {
    rmSync(fixtureDirs.pop()!, { recursive: true, force: true })
  }
})

describe("gate command detection on fixture repos", () => {
  it("pytest-only repo (pyproject + tests, no JS files) gates with pytest", () => {
    const dir = fixtureRepo({
      "pyproject.toml": [
        "[project]",
        'name = "calc"',
        "",
        "[tool.pytest.ini_options]",
        'testpaths = ["tests"]',
        "",
      ].join("\n"),
      "tests/test_calc.py": "def test_add():\n    assert 1 + 1 == 2\n",
      "README.md": "# calc\n",
    })

    const gate = detectGateCommandIn(dir)
    expect(gate.runner).toBe("pytest")
    expect(gate.command).toBe("pytest -q")
    expect(gate.detected).toBe(true)
    expect(gate.signals).toContain("pyproject.toml")
    // the npm fallback must not fire when pytest is the detected runner
    expect(gate.command).not.toBe(NPM_FALLBACK_COMMAND)
  })

  it("pytest signal via pytest.ini alone is enough", () => {
    const dir = fixtureRepo({
      "pytest.ini": "[pytest]\ntestpaths = tests\n",
      "test_foo.py": "def test_foo():\n    assert True\n",
    })
    const gate = detectGateCommandIn(dir)
    expect(gate.runner).toBe("pytest")
    expect(gate.command).toBe("pytest -q")
  })

  it("pnpm repo (package.json test script + pnpm-lock.yaml) gates with pnpm, not npm", () => {
    const dir = fixtureRepo({
      "package.json": JSON.stringify({
        name: "webapp",
        scripts: { test: "vitest run" },
        devDependencies: { vitest: "^5.0.0" },
      }),
      "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
      "src/app.ts": "export const x = 1\n",
    })

    const gate = detectGateCommandIn(dir)
    expect(gate.runner).toBe("pnpm")
    expect(gate.command).toBe("pnpm test")
    expect(gate.detected).toBe(true)
    expect(gate.command).not.toMatch(/^npm\b/)
    expect(gate.command).not.toBe(NPM_FALLBACK_COMMAND)
  })

  it("yarn repo (package.json test script + yarn.lock) gates with yarn, not npm", () => {
    const dir = fixtureRepo({
      "package.json": JSON.stringify({
        name: "tooling",
        scripts: { test: "jest" },
      }),
      "yarn.lock": "# yarn lockfile v1\n",
    })

    const gate = detectGateCommandIn(dir)
    expect(gate.runner).toBe("yarn")
    expect(gate.command).toBe("yarn test")
    expect(gate.detected).toBe(true)
    expect(gate.command).not.toMatch(/^npm\b/)
  })

  it("npm repo (package.json test script + package-lock.json) gates with npm test", () => {
    const dir = fixtureRepo({
      "package.json": JSON.stringify({
        name: "api",
        scripts: { test: "node --test" },
      }),
      "package-lock.json": JSON.stringify({ lockfileVersion: 3 }),
    })

    const gate = detectGateCommandIn(dir)
    expect(gate.runner).toBe("npm")
    expect(gate.command).toBe("npm test")
    expect(gate.detected).toBe(true)
    // npm's own runner command, not the bare fallback
    expect(gate.command).not.toBe(NPM_FALLBACK_COMMAND)
  })

  it("go repo (go.mod) gates with go test ./...", () => {
    const dir = fixtureRepo({
      "go.mod": "module example.com/svc\n\ngo 1.23\n",
      "main_test.go": "package main\n",
    })
    const gate = detectGateCommandIn(dir)
    expect(gate.runner).toBe("go")
    expect(gate.command).toBe("go test ./...")
    expect(gate.detected).toBe(true)
  })

  it("rust repo (Cargo.toml) gates with cargo test", () => {
    const dir = fixtureRepo({
      "Cargo.toml": "[package]\nname = \"widget\"\nversion = \"0.1.0\"\n",
      "src/lib.rs": "",
    })
    const gate = detectGateCommandIn(dir)
    expect(gate.runner).toBe("cargo")
    expect(gate.command).toBe("cargo test")
    expect(gate.detected).toBe(true)
  })

  it("npm fallback fires only when nothing else is detected", () => {
    const empty = fixtureRepo({ "README.md": "# docs only\n" })
    const gate = detectGateCommandIn(empty)
    expect(gate.runner).toBe("npm-fallback")
    expect(gate.command).toBe("npx vitest run")
    expect(gate.detected).toBe(false)
    expect(gate.signals).toEqual([])
  })

  it("package.json without a test script or vitest dependency is not a runner signal", () => {
    const dir = fixtureRepo({
      "package.json": JSON.stringify({ name: "lib", version: "1.0.0" }),
    })
    const gate = detectGateCommandIn(dir)
    expect(gate.detected).toBe(false)
    expect(gate.command).toBe(NPM_FALLBACK_COMMAND)
  })

  it("the fallback never wins over a detected runner", () => {
    const repos = [
      fixtureRepo({ "pyproject.toml": "[project]\nname='x'\n" }),
      fixtureRepo({ "go.mod": "module m\n" }),
      fixtureRepo({ "Cargo.toml": "[package]\nname='x'\n" }),
      fixtureRepo({
        "package.json": JSON.stringify({ scripts: { test: "vitest run" } }),
        "yarn.lock": "",
      }),
    ]
    for (const dir of repos) {
      const gate = detectGateCommandIn(dir)
      expect(gate.detected).toBe(true)
      expect(gate.command).not.toBe(NPM_FALLBACK_COMMAND)
    }
  })

  it("mixed repos resolve deterministically by documented precedence (go > cargo > pytest > js)", () => {
    const goWins = fixtureRepo({
      "go.mod": "module m\n",
      "pyproject.toml": "[project]\nname='x'\n",
      "package.json": JSON.stringify({ scripts: { test: "vitest run" } }),
    })
    expect(detectGateCommandIn(goWins).command).toBe("go test ./...")

    const pytestWins = fixtureRepo({
      "pyproject.toml": "[project]\nname='x'\n",
      "package.json": JSON.stringify({ scripts: { test: "vitest run" } }),
    })
    expect(detectGateCommandIn(pytestWins).command).toBe("pytest -q")
  })
})

describe("gate command detection on in-memory snapshots", () => {
  it("readRepoFiles collects only the runner-signal files that exist", () => {
    const dir = fixtureRepo({
      "pyproject.toml": "[project]\nname='x'\n",
      "README.md": "ignored",
      "tests/test_a.py": "ignored too",
    })
    const files = readRepoFiles(dir)
    expect(files.has("pyproject.toml")).toBe(true)
    expect(files.has("README.md")).toBe(false)
    expect(files.has("tests/test_a.py")).toBe(false)
  })

  it("detectGateCommand accepts a Map snapshot and matches the dir-based result", () => {
    const snapshot = new Map([
      ["package.json", JSON.stringify({ scripts: { test: "vitest run" } })],
      ["pnpm-lock.yaml", "lockfileVersion: '9.0'\n"],
    ])
    expect(detectGateCommand(snapshot).command).toBe("pnpm test")
  })

  it("package.json with vitest but no test script gates with `<pm> exec vitest run`", () => {
    const gate = detectGateCommand({
      "package.json": JSON.stringify({ devDependencies: { vitest: "^5.0.0" } }),
    })
    expect(gate.runner).toBe("npm")
    expect(gate.command).toBe("npm exec vitest run")
    expect(gate.detected).toBe(true)
  })
})
