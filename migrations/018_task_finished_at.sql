-- 018: task finish time.
--
-- `finished_at` answers "when did this task stop" for the UI v2 task list
-- without a task_events scan. It is stamped with the SAME UTC timestamp the
-- state transition wrote to `updated_at` when a task enters a terminal state
-- ('success', 'failed', 'cancelled', 'blocked' — 'expired' is not a task status
-- here: a waiting_input timeout lands on 'blocked'), and is set back to NULL
-- whenever a task leaves one (requeue_infra, requeue_after_lease, operator
-- retry / re-dispatch). Mirror rule for the other end of the clock: queued work
-- ('pending', 'ready', 'dispatched') never carries a `started_at`.
--
-- repo_tasks.transition() is the funnel that maintains all of this, but the
-- operator `retry` command (planner/commands.py) re-opens a task with a raw
-- UPDATE that bypasses the repo layer, so the invariants are also enforced in
-- the schema. SQLite cannot assign to NEW.* (no `SELECT ... INTO NEW.col`), so
-- these are AFTER triggers doing a self-UPDATE on rowid; each only touches
-- finished_at/started_at, so `AFTER UPDATE OF status` never re-fires them (they
-- are safe even with PRAGMA recursive_triggers=ON).
--
-- NOTE: migrate() splits these files per line on sqlite3.complete_statement(),
-- which cannot handle a multi-line trigger body — keep each CREATE TRIGGER on
-- exactly one line.
ALTER TABLE tasks ADD COLUMN finished_at TEXT;

-- Rows already terminal when this runs: the last time the row changed is the
-- best available proxy for when the task stopped.
UPDATE tasks
   SET finished_at = updated_at
 WHERE status IN ('success', 'failed', 'cancelled', 'blocked')
   AND updated_at IS NOT NULL
   AND finished_at IS NULL;

-- Terminal state reached without an explicit finish time: stamp this update's.
CREATE TRIGGER IF NOT EXISTS tasks_finished_at_stamp_au AFTER UPDATE OF status ON tasks FOR EACH ROW WHEN NEW.status IN ('success', 'failed', 'cancelled', 'blocked') AND NEW.finished_at IS NULL BEGIN UPDATE tasks SET finished_at = COALESCE(NEW.updated_at, CURRENT_TIMESTAMP) WHERE rowid = NEW.rowid; END;

-- Terminal state left (requeue / retry / re-dispatch): the finish time belonged
-- to the attempt that just ended, so it must not survive into the next one.
CREATE TRIGGER IF NOT EXISTS tasks_finished_at_clear_au AFTER UPDATE OF status ON tasks FOR EACH ROW WHEN NEW.status NOT IN ('success', 'failed', 'cancelled', 'blocked') AND NEW.finished_at IS NOT NULL BEGIN UPDATE tasks SET finished_at = NULL WHERE rowid = NEW.rowid; END;

-- Queued work has not started: no start time may be carried over from the dead attempt.
CREATE TRIGGER IF NOT EXISTS tasks_started_at_clear_au AFTER UPDATE OF status ON tasks FOR EACH ROW WHEN NEW.status IN ('pending', 'ready', 'dispatched') AND NEW.started_at IS NOT NULL BEGIN UPDATE tasks SET started_at = NULL WHERE rowid = NEW.rowid; END;
