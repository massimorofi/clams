-- 022: context budget accounting + promoted project memory.
--
-- context_usage is the per-workflow rollup of context_events: what the session
-- currently costs (context_tokens), how much of it reached the wire at worst
-- (peak_wire_bytes, checked against CLAMS_CONTEXT_MAX_WIRE_BYTES) and how many
-- times it had to be compacted. One row per workflow, upserted by the planner.
--
-- project_memories is created here too but only populated lazily: a row appears
-- the first time a durable fact is promoted out of a workflow session for the
-- project (CLAMS_MEMORY_PROMOTE), keyed by (project_key, kind, key) so a
-- re-promotion updates instead of duplicating.
CREATE TABLE context_usage (
  workflow_id     TEXT PRIMARY KEY REFERENCES workflows(workflow_id),
  session_ref     TEXT,
  session_gen     INTEGER NOT NULL DEFAULT 0,
  events          INTEGER NOT NULL DEFAULT 0,
  input_tokens    INTEGER NOT NULL DEFAULT 0,
  output_tokens   INTEGER NOT NULL DEFAULT 0,
  context_tokens  INTEGER NOT NULL DEFAULT 0,
  peak_wire_bytes INTEGER NOT NULL DEFAULT 0,
  compactions     INTEGER NOT NULL DEFAULT 0,
  updated_at      TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_usage_wf ON context_usage (workflow_id);

CREATE TABLE IF NOT EXISTS project_memories (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  project_key TEXT NOT NULL,
  kind        TEXT NOT NULL,
  key         TEXT NOT NULL,
  value       TEXT NOT NULL,
  tokens      INTEGER NOT NULL DEFAULT 0,
  workflow_id TEXT,
  created_at  TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at  TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE (project_key, kind, key)
);
