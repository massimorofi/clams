/**
 * Pre-dispatch already-done detector (clams executor.pre_dispatch — #332, #431).
 *
 * Before a task is dispatched, the detector evaluates the task's gate
 * commands and deliverable spec against the current worktree/HEAD and
 * reports whether the work is already done:
 *
 *   - gate commands that already exit 0 on current HEAD => already-done (#332)
 *   - deliverables already implemented: expected files present, expected
 *     commits present in history, referenced test suites already passing (#431)
 *   - a fresh PASS verdict already in the gate-evidence cache (c71e8cb, #306)
 *     is reused with **zero gate commands executed** — no duplicate gate run
 *
 * The detector itself is the Python module `src/clams/executor/pre_dispatch.py`
 * (it must share the real reuse cache from `clams.executor.reuse`), so each
 * test builds a real git repo in a temp dir and drives the detector through
 * `python3` (PYTHONPATH=src), asserting on its JSON verdict. The cache-hit
 * test uses a gate command that would FAIL if executed (`exit 1`), so
 * `commands_run: 0` plus an already-done verdict proves no duplicate gate run
 * was issued.
 */
import { afterAll, describe, expect, it } from "vitest";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");

const GIT_IDENTITY: Record<string, string> = {
  GIT_AUTHOR_NAME: "clams-test",
  GIT_AUTHOR_EMAIL: "clams-test@invalid",
  GIT_COMMITTER_NAME: "clams-test",
  GIT_COMMITTER_EMAIL: "clams-test@invalid",
  GIT_CONFIG_GLOBAL: "/dev/null",
  GIT_CONFIG_SYSTEM: "/dev/null",
  GIT_CONFIG_NOSYSTEM: "1",
};

function git(args: string[], cwd: string): string {
  const proc = spawnSync("git", args, {
    cwd,
    encoding: "utf-8",
    env: { ...process.env, ...GIT_IDENTITY },
  });
  if (proc.status !== 0) {
    throw new Error(`git ${args.join(" ")} failed: ${proc.stderr}`);
  }
  return proc.stdout.trim();
}

interface RepoFixture {
  dir: string;
  baseSha: string;
  headSha: string;
}

const tempDirs: string[] = [];

/** base commit -> one task commit (clean tree), like the reuse test fixture. */
function makeRepo(): RepoFixture {
  const dir = mkdtempSync(join(tmpdir(), "pre-dispatch-"));
  tempDirs.push(dir);
  git(["init", "-b", "main"], dir);
  git(["config", "user.email", "t@t"], dir);
  git(["config", "user.name", "t"], dir);
  writeFileSync(join(dir, "base.txt"), "base\n");
  git(["add", "."], dir);
  git(["commit", "-m", "base"], dir);
  const baseSha = git(["rev-parse", "HEAD"], dir);
  writeFileSync(join(dir, "feature.py"), "VALUE = 1\n");
  git(["add", "."], dir);
  git(["commit", "-m", "feat: add widget"], dir);
  const headSha = git(["rev-parse", "HEAD"], dir);
  return { dir, baseSha, headSha };
}

afterAll(() => {
  for (const dir of tempDirs) rmSync(dir, { recursive: true, force: true });
});

/** Drives clams.executor.pre_dispatch.detect_already_done; returns its JSON. */
function detect(cfg: Record<string, unknown>): Record<string, any> {
  const driver = `
import json, sys
from pathlib import Path
from clams.executor.evidence import EvidenceGate
from clams.executor.reuse import EvidenceReuseCache, request_key
from clams.executor.worktree import WorktreeManager
from clams.executor.pre_dispatch import detect_already_done

cfg = json.load(sys.stdin)
wt = Path(cfg["worktree"])
brief = cfg["brief"]
base_ref = cfg.get("base_ref", "HEAD")
request_id = cfg.get("request_id", "")
cache = None
if cfg.get("seed_cache"):
    gate = EvidenceGate(WorktreeManager(str(wt)))
    cache = EvidenceReuseCache()
    run_cmds = [str(c) for c in (brief.get("run") or [])]
    evidence = {
        "passed": True, "outcome": "passed",
        "evaluated_commit": gate.wt.head_commit(wt),
        "base_ref": base_ref,
        "changed_files_vs_base": gate.wt.changed_files(wt, base_ref),
        "checks": [{"check": "run", "cmd": c, "ok": True, "exit": 0}
                   for c in run_cmds],
    }
    seed_id = cfg.get("seed_request_id", request_id)
    cache.record(evidence, key=request_key(gate, wt, brief, base_ref,
                                           request_id=seed_id))
result = detect_already_done(wt, brief, base_ref, cache=cache,
                             request_id=request_id)
print(json.dumps(result))
`;
  const proc = spawnSync("python3", ["-c", driver], {
    cwd: REPO_ROOT,
    input: JSON.stringify(cfg),
    encoding: "utf-8",
    env: {
      ...process.env,
      ...GIT_IDENTITY,
      PYTHONPATH: join(REPO_ROOT, "src"),
    },
  });
  if (proc.status !== 0) {
    throw new Error(`detector failed: ${proc.stderr}`);
  }
  return JSON.parse(proc.stdout);
}

describe("pre-dispatch already-done detector", () => {
  describe("gate commands against current HEAD (#332)", () => {
    it("reports already-done when the gate commands exit 0 on current HEAD", () => {
      const repo = makeRepo();
      const r = detect({
        worktree: repo.dir,
        brief: { run: ["test -f feature.py", "echo CHECK_OK"] },
        base_ref: repo.baseSha,
      });
      expect(r.already_done).toBe(true);
      expect(r.verdict).toBe("already_done");
      expect(r.reasons).toContain("gate_commands_already_passing");
      expect(r.gate.source).toBe("fresh");
      expect(r.gate.passed).toBe(true);
      expect(r.gate.commands_run).toBe(2);
      expect(r.head_commit).toBe(repo.headSha);
    });

    it("reports not-done when a gate command fails on current HEAD", () => {
      const repo = makeRepo();
      const r = detect({
        worktree: repo.dir,
        brief: { run: ["echo CHECK_OK", "exit 3"] },
        base_ref: repo.baseSha,
      });
      expect(r.already_done).toBe(false);
      expect(r.verdict).toBe("not_done");
      expect(r.gate.source).toBe("fresh");
      expect(r.gate.passed).toBe(false);
      expect(r.reasons).toEqual([]);
    });
  });

  describe("already-implemented deliverables (#431)", () => {
    it("reports already-done when the expected files are present", () => {
      const repo = makeRepo();
      const r = detect({
        worktree: repo.dir,
        // gate would fail if run: the files alone must decide
        brief: { run: ["exit 1"], expected_files: ["feature.py", "base.txt"] },
        base_ref: repo.baseSha,
      });
      expect(r.already_done).toBe(true);
      expect(r.reasons).toContain("expected_files_present");
      expect(r.deliverables.files.satisfied).toBe(true);
      expect(r.deliverables.files.missing).toEqual([]);
    });

    it("reports not-done when an expected file is missing", () => {
      const repo = makeRepo();
      const r = detect({
        worktree: repo.dir,
        brief: {
          run: ["exit 1"],
          expected_files: ["feature.py", "never_committed.py"],
        },
        base_ref: repo.baseSha,
      });
      expect(r.already_done).toBe(false);
      expect(r.deliverables.files.missing).toEqual(["never_committed.py"]);
    });

    it("reports already-done when the expected commits are in history", () => {
      const repo = makeRepo();
      const r = detect({
        worktree: repo.dir,
        brief: {
          run: ["exit 1"],
          expected_commits: ["feat: add widget", repo.headSha, repo.baseSha],
        },
        base_ref: repo.baseSha,
      });
      expect(r.already_done).toBe(true);
      expect(r.reasons).toContain("expected_commits_present");
      expect(r.deliverables.commits.satisfied).toBe(true);
    });

    it("reports not-done when an expected commit is absent from history", () => {
      const repo = makeRepo();
      const r = detect({
        worktree: repo.dir,
        brief: { run: ["exit 1"], expected_commits: ["feat: never landed"] },
        base_ref: repo.baseSha,
      });
      expect(r.already_done).toBe(false);
      expect(r.deliverables.commits.missing).toEqual(["feat: never landed"]);
    });

    it("reports already-done when the referenced test suites already pass", () => {
      const repo = makeRepo();
      const r = detect({
        worktree: repo.dir,
        brief: {
          run: ["exit 1"],
          expected_test_suites: ["test -f feature.py", "python3 -c 'pass'"],
        },
        base_ref: repo.baseSha,
      });
      expect(r.already_done).toBe(true);
      expect(r.reasons).toContain("expected_test_suites_passing");
      expect(r.deliverables.test_suites.satisfied).toBe(true);
    });

    it("reports not-done when a referenced test suite fails", () => {
      const repo = makeRepo();
      const r = detect({
        worktree: repo.dir,
        brief: {
          run: ["exit 1"],
          expected_test_suites: ["test -f feature.py", "exit 1"],
        },
        base_ref: repo.baseSha,
      });
      expect(r.already_done).toBe(false);
      expect(r.deliverables.test_suites.missing).toContain("exit 1");
    });
  });

  describe("gate-evidence cache reuse (c71e8cb, #306)", () => {
    it("reuses a cached PASS verdict with zero gate commands executed", () => {
      const repo = makeRepo();
      const brief = { run: ["exit 1"] }; // would FAIL if the gate re-ran
      const r = detect({
        worktree: repo.dir,
        brief,
        base_ref: repo.baseSha,
        request_id: "task-1:1",
        seed_cache: true,
      });
      expect(r.already_done).toBe(true);
      expect(r.reasons).toEqual(["gate_evidence_cached"]);
      expect(r.gate.source).toBe("cache");
      expect(r.gate.passed).toBe(true);
      // the proof of no duplicate gate run: zero commands executed
      expect(r.gate.commands_run).toBe(0);
    });

    it("runs the gate fresh when the cache holds no matching entry", () => {
      const repo = makeRepo();
      const brief = { run: ["exit 1"] };
      // same repo, different request identity: no cache hit, gate runs fresh
      const r = detect({
        worktree: repo.dir,
        brief,
        base_ref: repo.baseSha,
        request_id: "task-2:1",
        seed_request_id: "task-1:1",
        seed_cache: true,
      });
      expect(r.already_done).toBe(false);
      expect(r.gate.source).toBe("fresh");
      expect(r.gate.commands_run).toBe(1);
    });
  });
});
