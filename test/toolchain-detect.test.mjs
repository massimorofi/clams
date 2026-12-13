/**
 * toolchain-detect tests — run with Node's built-in test runner only:
 *
 *   node --test test/toolchain-detect.test.mjs
 *
 * Each case materializes a fixture repository in a temporary directory and
 * asserts the detected languages and the concrete typecheck/build/test
 * commands. The three required fixtures are covered:
 *   1. a Python-only repo (pyproject.toml, no package.json) whose commands
 *      contain no `tsc` and no `npx`;
 *   2. a Node repo whose commands are exactly its declared package.json
 *      scripts;
 *   3. an empty repo that falls back to the documented safe generic command
 *      set (SAFE_GENERIC_COMMANDS).
 */
import { after, describe, it } from "node:test"
import assert from "node:assert/strict"
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { dirname, join } from "node:path"

import {
  MANIFEST_FILES,
  SAFE_GENERIC_COMMANDS,
  detectToolchains,
} from "../src/orchestrator/toolchain-detect.mjs"

const fixtureDirs = []

/** Build a fixture repo on disk from a map of repo-relative path -> content. */
function fixtureRepo(files = {}) {
  const dir = mkdtempSync(join(tmpdir(), "toolchain-detect-fixture-"))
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

/** Flatten every derived command into one list for negative assertions. */
function allCommands(result) {
  return [
    ...result.commands.typecheck,
    ...result.commands.build,
    ...result.commands.test,
  ]
}

const PYPROJECT_WITH_PYTEST_AND_MYPY = [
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
  "[tool.mypy]",
  "strict = true",
  "",
].join("\n")

describe("fixture 1: Python-only repo (pyproject.toml, no package.json)", () => {
  const dir = fixtureRepo({
    "pyproject.toml": PYPROJECT_WITH_PYTEST_AND_MYPY,
    "tests/test_calc.py": "def test_add():\n    assert 1 + 1 == 2\n",
    "README.md": "# calc\n",
  })
  const result = detectToolchains(dir)

  it("detects python and nothing else", () => {
    assert.deepEqual(result.languages, ["python"])
    assert.equal(result.fallback, false)
    assert.deepEqual(result.manifests, ["pyproject.toml"])
  })

  it("emits no `tsc` and no `npx` in any command", () => {
    for (const command of allCommands(result)) {
      assert.ok(!command.includes("tsc"), `unexpected tsc in: ${command}`)
      assert.ok(!command.includes("npx"), `unexpected npx in: ${command}`)
    }
  })

  it("emits only checks for tools the repo declares", () => {
    assert.deepEqual(result.commands.test, ["pytest"])
    assert.deepEqual(result.commands.typecheck, ["mypy .", "ruff check ."])
    assert.deepEqual(result.commands.build, [])
  })

  it("a pyproject without declared tools yields no python commands", () => {
    const bare = fixtureRepo({
      "pyproject.toml": '[project]\nname = "bare"\nversion = "0.1.0"\n',
    })
    const bareResult = detectToolchains(bare)
    assert.deepEqual(bareResult.languages, ["python"])
    assert.deepEqual(allCommands(bareResult), [])
  })

  it("requirements.txt declarations count as declared tools", () => {
    const reqs = fixtureRepo({
      "requirements.txt": "click==8.1.7\npytest==8.3.2  # test runner\n",
      "requirements-dev.txt": "-r requirements.txt\nmypy==1.13.0\n",
    })
    const reqsResult = detectToolchains(reqs)
    assert.deepEqual(reqsResult.languages, ["python"])
    assert.deepEqual(reqsResult.commands.test, ["pytest"])
    assert.deepEqual(reqsResult.commands.typecheck, ["mypy ."])
    assert.deepEqual(reqsResult.commands.build, [])
  })

  it("setup.py alone marks python without inventing commands", () => {
    const setup = fixtureRepo({ "setup.py": "from setuptools import setup\nsetup()\n" })
    const setupResult = detectToolchains(setup)
    assert.deepEqual(setupResult.languages, ["python"])
    assert.deepEqual(allCommands(setupResult), [])
  })
})

describe("fixture 2: Node repo — commands are exactly the declared scripts", () => {
  const dir = fixtureRepo({
    "package.json": JSON.stringify(
      {
        name: "webapp",
        scripts: {
          build: "vite build",
          test: "vitest run",
          typecheck: "tsc --noEmit",
          clean: "rm -rf dist",
        },
        dependencies: { express: "^4.19.0" },
        devDependencies: { typescript: "^5.6.0", vitest: "^3.0.0" },
      },
      null,
      2,
    ),
    "src/index.ts": "export const x = 1\n",
  })
  const result = detectToolchains(dir)

  it("detects node only", () => {
    assert.deepEqual(result.languages, ["node"])
    assert.equal(result.fallback, false)
    assert.deepEqual(result.manifests, ["package.json"])
  })

  it("derives exactly the declared scripts, nothing more", () => {
    assert.deepEqual(result.commands, {
      typecheck: ["npm run typecheck"],
      build: ["npm run build"],
      test: ["npm test"],
    })
  })

  it("omits categories whose scripts are absent", () => {
    const minimal = fixtureRepo({
      "package.json": JSON.stringify({
        name: "tiny",
        scripts: { test: "node --test" },
      }),
    })
    assert.deepEqual(detectToolchains(minimal).commands, {
      typecheck: [],
      build: [],
      test: ["npm test"],
    })
  })

  it("gates the typescript check on a declared typescript dependency", () => {
    const noTs = fixtureRepo({
      "package.json": JSON.stringify({
        name: "no-ts",
        scripts: { typecheck: "tsc --noEmit", test: "node --test" },
        devDependencies: { eslint: "^9.0.0" },
      }),
    })
    const noTsResult = detectToolchains(noTs)
    assert.deepEqual(noTsResult.commands.typecheck, [])
    assert.deepEqual(noTsResult.commands.test, ["npm test"])
  })

  it("emits no commands at all for an unparseable package.json", () => {
    const broken = fixtureRepo({ "package.json": "{ not json !!" })
    const brokenResult = detectToolchains(broken)
    assert.deepEqual(allCommands(brokenResult), [])
  })
})

describe("fixture 3: empty repo falls back to the safe generic command set", () => {
  const dir = fixtureRepo({})
  const result = detectToolchains(dir)

  it("flags the fallback and returns the documented safe generic set", () => {
    assert.deepEqual(result.languages, [])
    assert.deepEqual(result.manifests, [])
    assert.equal(result.fallback, true)
    assert.deepEqual(result.commands, {
      typecheck: [...SAFE_GENERIC_COMMANDS.typecheck],
      build: [...SAFE_GENERIC_COMMANDS.build],
      test: [...SAFE_GENERIC_COMMANDS.test],
    })
  })

  it("the fallback needs no project packages (no npm/npx/tsc/pytest/go/cargo)", () => {
    for (const command of allCommands(result)) {
      for (const banned of ["npm", "npx", "tsc", "pytest", "go ", "cargo"]) {
        assert.ok(!command.includes(banned), `fallback must not need ${banned}: ${command}`)
      }
    }
  })
})

describe("other toolchains and mixtures", () => {
  it("go.mod yields the go toolchain commands", () => {
    const dir = fixtureRepo({ "go.mod": "module example.com/app\n\ngo 1.22\n" })
    const result = detectToolchains(dir)
    assert.deepEqual(result.languages, ["go"])
    assert.deepEqual(result.commands, {
      typecheck: ["go vet ./..."],
      build: ["go build ./..."],
      test: ["go test ./..."],
    })
  })

  it("Cargo.toml yields the rust toolchain commands", () => {
    const dir = fixtureRepo({
      "Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\n',
    })
    const result = detectToolchains(dir)
    assert.deepEqual(result.languages, ["rust"])
    assert.deepEqual(result.commands, {
      typecheck: ["cargo check"],
      build: ["cargo build"],
      test: ["cargo test"],
    })
  })

  it("a mixed node+python repo unions languages and concatenates commands", () => {
    const dir = fixtureRepo({
      "package.json": JSON.stringify({
        name: "mixed",
        scripts: { build: "vite build", test: "vitest run" },
      }),
      "pyproject.toml": PYPROJECT_WITH_PYTEST_AND_MYPY,
    })
    const result = detectToolchains(dir)
    assert.deepEqual(result.languages, ["node", "python"])
    assert.deepEqual(result.commands.test, ["npm test", "pytest"])
    assert.deepEqual(result.commands.build, ["npm run build"])
    assert.deepEqual(result.commands.typecheck, ["mypy .", "ruff check ."])
  })

  it("MANIFEST_FILES lists every inspected signal file", () => {
    assert.deepEqual(MANIFEST_FILES, [
      "package.json",
      "pyproject.toml",
      "requirements.txt",
      "setup.py",
      "go.mod",
      "Cargo.toml",
    ])
  })

  it("a nonexistent repo root throws instead of guessing", () => {
    assert.throws(
      () => detectToolchains(join(tmpdir(), "toolchain-detect-does-not-exist")),
      /not a directory/,
    )
  })
})
