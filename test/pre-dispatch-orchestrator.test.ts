/**
 * Pre-dispatch auto-completion wired into the dispatch path (#332, #431).
 *
 * When a task is about to receive its FIRST attempt, the executor runner
 * consults the pre-dispatch already-done detector
 * (clams.executor.pre_dispatch.detect_already_done) against the worktree the
 * attempt would have started from:
 *
 *   - gate commands already passing on current HEAD => the task is completed
 *     without dispatching any attempt (zero agent sessions, zero chat calls);
 *   - declared deliverables already implemented     => same;
 *   - detector reports not-done                     => dispatch proceeds
 *     exactly as before (the attempt is dispatched unchanged).
 *
 * Each test drives the real ExecutorRunner through python3 (PYTHONPATH=src)
 * against a real git fixture (bare remote + seed commit) and a fake Claudio
 * client that records every chat call, then asserts on the emitted
 * task.result event: zero chat calls plus the auto-complete marker proves no
 * attempt was dispatched, and the gate/deliverable blocks carried in the
 * evidence are the recorded proof, alongside a reason string naming this as
 * a pre-dispatch auto-completion.
 */
import { afterAll, describe, expect, it } from "vitest";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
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

const tempDirs: string[] = [];

afterAll(() => {
  for (const dir of tempDirs) rmSync(dir, { recursive: true, force: true });
});

/**
 * Drives one full dispatch through clams.executor.runner.ExecutorRunner:
 * builds a bare remote + seed repo (hello.txt committed on main) inside
 * cfg.dir, publishes a task.dispatch for the given brief, runs the runner's
 * handler with a fake Claudio that records chat calls, and prints a JSON
 * summary of what happened (chat call count, event types, task.result).
 */
const DRIVER = `
import json, os, subprocess, sys
from pathlib import Path

for _k in [k for k in list(os.environ) if k.startswith("CLAMS_")]:
    del os.environ[_k]

cfg = json.load(sys.stdin)
root = Path(cfg["dir"])

from clams import contracts
from clams.bus import InMemoryBus
from clams.config import Settings
from clams.claudio_client import ChatResponse
from clams.executor.runner import ExecutorRunner
from clams.executor.worktree import WorktreeManager

def git(*args, cwd):
    proc = subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True)
    return proc.stdout.strip()

remote = root / "remote.git"
seed = root / "seed"
git("init", "--bare", "-b", "main", str(remote), cwd=root)
git("init", "-b", "main", str(seed), cwd=root)
(seed / "hello.txt").write_text("hi\\n")
git("add", ".", cwd=seed)
git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "init",
    cwd=seed)
git("remote", "add", "origin", str(remote), cwd=seed)
git("push", "-u", "origin", "main", cwd=seed)
head_sha = git("rev-parse", "HEAD", cwd=seed)

class FakeClaudio:
    """Records every chat call; optionally performs scripted work."""
    def __init__(self):
        self.calls = []
    def chat(self, message, session_id=None, approval_mode=None,
             workspace_dir=None, timeout=None):
        self.calls.append({"workspace_dir": str(workspace_dir)})
        if cfg.get("agent_writes"):
            ws = Path(workspace_dir)
            (ws / cfg["agent_writes"]).write_text("VALUE = 1\\n")
            git("add", ".", cwd=ws)
            git("-c", "user.email=t@t", "-c", "user.name=t", "commit",
                "-m", "agent work", cwd=ws)
        return ChatResponse(run_id="r1", session_id=session_id or "s1",
                            final_output="done the work", usage={})

s = Settings(_env_file=None, heartbeat_interval_s=1,
             executor_alive_interval_s=0, work_root=str(root / "work"),
             db_path=str(root / "c.db"))
bus = InMemoryBus()
bus.ensure_group(s.stream_tasks, s.group_executors)
wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
fake = FakeClaudio()
runner = ExecutorRunner(s, bus, fake, wt)

brief = contracts.Brief(**cfg["brief"])
msg = contracts.TaskDispatch(task_id=cfg.get("task_id", "t1"),
                             workflow_id="w1",
                             attempt=int(cfg.get("attempt", 1)),
                             lease_token="L1", brief=brief)
bus.publish(s.stream_tasks, contracts.dump_message(msg))
got = bus.read(s.stream_tasks, s.group_executors, "e1", count=1)
runner._handle(got[0])

bus.ensure_group(s.stream_events, "testgrp")
events = [contracts.parse_message(d.payload)
          for d in bus.read(s.stream_events, "testgrp", "t", count=50)]

out = {"chat_calls": len(fake.calls),
       "event_types": [e.type for e in events],
       "pending": bus.pending_count(s.stream_tasks, s.group_executors),
       "head_sha": head_sha}
results = [e for e in events if e.type == "task.result"]
if results:
    r = results[0]
    out.update({"outcome": r.outcome, "evidence": r.evidence,
                "commit_sha": r.commit_sha, "branch": r.branch})
print(json.dumps(out))
`;

function orchestrate(cfg: Record<string, unknown>): Record<string, any> {
  const proc = spawnSync("python3", ["-c", DRIVER], {
    cwd: REPO_ROOT,
    input: JSON.stringify(cfg),
    encoding: "utf-8",
    maxBuffer: 16 * 1024 * 1024,
    env: { ...process.env, ...GIT_IDENTITY, PYTHONPATH: join(REPO_ROOT, "src") },
  });
  if (proc.status !== 0) {
    throw new Error(`orchestrator driver failed: ${proc.stderr}`);
  }
  return JSON.parse(proc.stdout);
}

function freshDir(prefix: string): string {
  const dir = mkdtempSync(join(tmpdir(), prefix));
  tempDirs.push(dir);
  return dir;
}

const BASE_BRIEF = {
  objective: "verify the module", acceptance: "gate passes",
  writable: ["*.py"], repo: "o/r", base_ref: "main",
};

describe("pre-dispatch auto-completion in the dispatch path", () => {
  it("auto-completes a task whose gate already passes on HEAD with zero attempts dispatched",
    () => {
      const r = orchestrate({
        dir: freshDir("predisp-gate-"),
        // hello.txt is in the seed commit: the gate is already true of HEAD
        brief: { ...BASE_BRIEF, run: ["test -f hello.txt"] },
      });
      // zero attempts dispatched: no chat call, no task.started event
      expect(r.chat_calls).toBe(0);
      expect(r.event_types).toEqual(["task.result"]);
      expect(r.outcome).toBe("success");
      // the recorded evidence names this as a pre-dispatch auto-completion
      expect(r.evidence.auto_complete).toBe("pre_dispatch_auto_complete");
      expect(r.evidence.reason).toContain("pre-dispatch auto-completion");
      expect(r.evidence.reasons).toContain("gate_commands_already_passing");
      // gate evidence recorded: ran fresh on HEAD and passed
      expect(r.evidence.gate.source).toBe("fresh");
      expect(r.evidence.gate.passed).toBe(true);
      expect(r.evidence.gate.commands_run).toBe(1);
      expect(r.evidence.passed).toBe(true);
      expect(r.commit_sha).toBe(r.head_sha);
      // dispatch acked: the task completed, nothing is pending
      expect(r.pending).toBe(0);
    }, 60000);

  it("auto-completes a task whose declared deliverables are already present with zero attempts",
    () => {
      const r = orchestrate({
        dir: freshDir("predisp-deliv-"),
        // the gate would FAIL if run (exit 1): the already-present expected
        // file alone must decide the verdict
        brief: { ...BASE_BRIEF, run: ["exit 1"],
                 expected_files: ["hello.txt"] },
      });
      expect(r.chat_calls).toBe(0);
      expect(r.event_types).toEqual(["task.result"]);
      expect(r.outcome).toBe("success");
      expect(r.evidence.auto_complete).toBe("pre_dispatch_auto_complete");
      expect(r.evidence.reason).toContain("pre-dispatch auto-completion");
      expect(r.evidence.reasons).toContain("expected_files_present");
      // deliverable evidence recorded; the gate itself did not pass
      expect(r.evidence.deliverables.files.satisfied).toBe(true);
      expect(r.evidence.gate.passed).toBe(false);
      expect(r.pending).toBe(0);
    }, 60000);

  it("dispatches the attempt normally when the detector reports not-done",
    () => {
      const r = orchestrate({
        dir: freshDir("predisp-notdone-"),
        // new.py is NOT on HEAD: the detector reports not-done, so the
        // attempt is dispatched exactly as before and the agent's work
        // makes the post-dispatch gate pass
        agent_writes: "new.py",
        brief: { ...BASE_BRIEF, run: ["test -f new.py"] },
      });
      // one attempt dispatched: the agent was called, task.started emitted
      expect(r.chat_calls).toBe(1);
      expect(r.event_types).toContain("task.started");
      expect(r.event_types).toContain("task.result");
      expect(r.outcome).toBe("success");
      // normal gate evidence — not an auto-completion
      expect(r.evidence.auto_complete).toBeUndefined();
      expect(r.evidence.passed).toBe(true);
      expect(Array.isArray(r.evidence.checks)).toBe(true);
      expect(r.commit_sha).not.toBe(r.head_sha); // the agent's commit landed
      expect(r.pending).toBe(0);
    }, 60000);
});
