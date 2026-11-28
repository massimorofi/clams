-- 017: queue-purge support for cancellation.
--
-- (a) tasks.dispatch_msg_id remembers the clams:tasks stream id of each task's
--     current dispatch so cancelling can XACK+XDEL the queued message.
--     Without it a dispatch message outlives its task: live finding
--     2026-11-28, a task whose workflow was cancelled at 19:07 was still
--     picked up from the queue at 20:54 and ran a full session to a fenced
--     result (wasted LLM, confusing "orphan" runs).
-- (b) widen the outbox kind CHECK to allow 'bus_purge' (the relay-side purge,
--     keeping invariant 3: the outbox is the only path to Redis). SQLite
--     cannot ALTER a CHECK, so the table is rebuilt (same pattern as 010;
--     outbox is a leaf table, column order preserved for SELECT *).
ALTER TABLE tasks ADD COLUMN dispatch_msg_id TEXT;

CREATE TABLE outbox_new (
  outbox_id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN
    ('bus_publish','bus_purge','gh_comment','gh_label','gh_board_move',
     'gh_subissue','gh_close')),
  payload TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','inflight','sent','dead')),
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT DEFAULT CURRENT_TIMESTAMP,
  last_error TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
INSERT INTO outbox_new SELECT * FROM outbox;
DROP TABLE outbox;
ALTER TABLE outbox_new RENAME TO outbox;
CREATE INDEX idx_outbox_due ON outbox(status, next_attempt_at);

-- (c) repair: 016 rebuilt commands but dropped 'dispose_handoff' and
-- 'github_event' from the kind CHECK (it only carried the 004/007/008 list
-- plus 'recover'), so any database that already applied 016 rejects those
-- commands with an IntegrityError. Rebuild with the full union list; a no-op
-- in effect for databases where 016 was fixed in place.
CREATE TABLE commands_new (
  command_id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN
    ('pause','resume','cancel','replan','retry','answer','adhoc',
     'config_patch','settings_patch','prompt_patch','apply_plan','recover',
     'dispose_handoff','github_event')),
  target TEXT, payload TEXT NOT NULL, issued_by TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new','applied','rejected')),
  result TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, applied_at TEXT
);
INSERT INTO commands_new SELECT * FROM commands;
DROP TABLE commands;
ALTER TABLE commands_new RENAME TO commands;
