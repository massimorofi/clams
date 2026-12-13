/**
 * planner-gates tests — planner-level gate generation, run with Node's
 * built-in test runner only:
 *
 *   node --test test/planner-gates.test.mjs
 *
 * Each case plans a task against a fixture repository materialized in a
 * temporary directory and inspects the emitted gate commands:
 *   1. a Python-only fixture: gates come from the declared Python tools and
 *      contain neither `tsc` nor `npx`, and no `.mjs` self-check script is
 *      mandated (the old Node-wrapper-shelling-out-to-python3 behaviour);
 *   2. a Node fixture: gates are exactly the npm commands built from that
 *      fixture's own package.json scripts;
 *   3. a no-manifest fixture: the safe generic fallback, no self-check;
 *   4. static pins on the module source: the hardcoded
 *      `npx tsc --noEmit || npm run build` default is gone and the module is
 *      genuinely wired to toolchain-detect.
 */
import { after, describe, it } from "node:test"
import assert from "node:assert/strict"
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { dirname, join } from "node:path"

import {
  GATE_KINDS,
  mandatesSelfCheck,
  planSelfCheck,
  planTaskGates,
} from "../src/orchestrator/plannerGates.mjs"

const MODULE_PATH = join(
  dirname(new URL(import.meta.url).pathname),
  "..",
  "src",
  "orchestrator",
  "plannerGates.mjs",
)

const fixtureDirs = []

/** Build a fixture repo on disk from a map of repo-relative path -> content. */
function fixtureRepo(files = {}) {
  const dir = mkdtempSync(join(tmpdir(), "planner-gates-fixture-"))
  for (const [rel, content] of Object.entries(files)) {
    const abs = join(dir, rel)
    mkdirSync(dirname(abs), { recursive: true })
    writeFileSync(abs, content)
  }
  fixtureDirs.push(dir)
  return dir
}

after(() => {
  while (fixtureDirs.length > 0) {
    rmSync(fixtureDirs.pop(), { recursive: true, force: true })
  }
})

const PYPROJECT_WITH_PYTEST_MYPY_RUFF = [
  "[project]",
  'name = "calc"',
  'requires-python = ">=3.11"',
  'dependencies = ["click>=8.0", "pytest>=8.0", "mypy>=1.10"]',
  "",
  "[project.optional-dependencies]",
  'dev = ["ruff>=0.6"]',
  "",
  "[tool.pytest.ini_options]",
  'testpaths = ["tests"]',
  "",
].join("\n")

const NODE_PACKAGE_JSON = JSON.stringify(
  {
    name: "widget",
    version: "1.0.0",
    scripts: {
      typecheck: "tsc --noEmit",
      build: "tsc -b",
      test: "node --test",
    },
    devDependencies: { typescript: "^5.5.0" },
  },
  null,
  2,
)

describe("fixture 1: Python-only target", () => {
  const dir = fixtureRepo({
    "pyproject.toml": PYPROJECT_WITH_PYTEST_MYPY_RUFF,
    "tests/test_calc.py": "def test_add():\n    assert 1 + 1 == 2\n",
  })
  const plan = planTaskGates(dir, { slug: "add-calc" })

  it("emits gates built from the declared Python tools", () => {
    assert.deepEqual(plan.run, ["mypy .", "ruff check .", "pytest"])
    assert.deepEqual(plan.languages, ["python"])
    assert.equal(plan.fallback, false)
  })

  it("emits no gate containing tsc or npx", () => {
    for (const command of plan.run) {
      assert.ok(!command.includes("tsc"), `unexpected tsc in: ${command}`)
      assert.ok(!command.includes("npx"), `unexpected npx in: ${command}`)
    }
  })

  it("mandates no .mjs self-check script", () => {
    assert.equal(plan.selfCheck, null)
    assert.equal(mandatesSelfCheck({ languages: ["python"] }), false)
    assert.equal(planSelfCheck({ languages: ["python"], commands: { test: [] } }), null)
    for (const command of plan.run) {
      assert.ok(!command.includes(".mjs"), `unexpected .mjs in: ${command}`)
    }
  })
})

describe("fixture 2: Node target", () => {
  const dir = fixtureRepo({
    "package.json": NODE_PACKAGE_JSON,
    "src/index.ts": "export const x = 1\n",
  })
  const plan = planTaskGates(dir, { slug: "fix-widget" })

  it("emits gates built from the fixture's package.json scripts", () => {
    assert.deepEqual(plan.run, ["npm run typecheck", "npm run build", "npm test"])
    assert.deepEqual(plan.languages, ["node"])
    assert.deepEqual(plan.manifests, ["package.json"])
  })

  it("mandates a Node self-check script running the repo's own runner", () => {
    assert.ok(plan.selfCheck, "Node target should mandate a self-check")
    assert.equal(plan.selfCheck.path, "scripts/fix-widget-selfcheck.mjs")
    assert.equal(plan.selfCheck.command, "node scripts/fix-widget-selfcheck.mjs")
    assert.deepEqual(plan.selfCheck.runs, ["npm test"])
  })
})

describe("fixture 3: no manifests at all", () => {
  const dir = fixtureRepo({ "README.md": "# bare\n" })
  const plan = planTaskGates(dir, { slug: "docs-only" })

  it("falls back to the safe generic commands with no self-check", () => {
    assert.equal(plan.fallback, true)
    assert.deepEqual(plan.languages, [])
    assert.equal(plan.selfCheck, null)
    for (const command of plan.run) {
      assert.ok(!command.includes("tsc"), `unexpected tsc in: ${command}`)
      assert.ok(!command.includes("npx"), `unexpected npx in: ${command}`)
      assert.ok(!command.includes(".mjs"), `unexpected .mjs in: ${command}`)
    }
  })
})

describe("fixture 4: mixed Node + Python target", () => {
  const dir = fixtureRepo({
    "package.json": JSON.stringify({ name: "mixed", scripts: { test: "vitest run" } }),
    "pyproject.toml": PYPROJECT_WITH_PYTEST_MYPY_RUFF,
  })
  const plan = planTaskGates(dir, { id: "mixed-task" })

  it("emits both toolchains' gates and still mandates the Node self-check", () => {
    assert.deepEqual(plan.run, ["mypy .", "ruff check .", "npm test", "pytest"])
    assert.deepEqual(plan.languages, ["node", "python"])
    assert.ok(plan.selfCheck)
    assert.equal(plan.selfCheck.path, "scripts/mixed-task-selfcheck.mjs")
  })
})

describe("static pins on the planner-gates module", () => {
  const source = readFileSync(MODULE_PATH, "utf8")

  it("contains no hardcoded tsc/build default", () => {
    assert.ok(!source.includes("npx tsc"), "hardcoded `npx tsc` default is back")
    assert.ok(!source.includes("tsc --noEmit"), "hardcoded `tsc --noEmit` default is back")
    assert.ok(!source.includes("npm run build"), "hardcoded `npm run build` default is back")
  })

  it("is wired to toolchain-detect (not a standalone copy)", () => {
    assert.match(source, /from\s+"\.\/toolchain-detect\.mjs"/)
    assert.match(source, /detectToolchains\(/)
  })

  it("emits gate kinds in typecheck, build, test order", () => {
    assert.deepEqual([...GATE_KINDS], ["typecheck", "build", "test"])
  })
})
