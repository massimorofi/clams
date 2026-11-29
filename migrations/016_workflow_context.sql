-- 016: workflow-level conversation context.
--
-- A workflow now owns a Claudio session (session_ref) whose generation
-- (session_gen) is bumped whenever the session is rebuilt from a checkpoint,
-- the workspace the session operates in (workspace_path) and the commit the
-- context was last consistent with (checkpoint_sha). context_summary /
-- context_tokens carry the rolling summary the planner ships to the next task
-- so the agent does not start from scratch. session_mode records the mode the
-- workflow is actually running under (NULL = inherit CLAMS_WORKFLOW_SESSION_MODE).
ALTER TABLE workflows ADD COLUMN session_ref TEXT;
ALTER TABLE workflows ADD COLUMN session_gen INTEGER NOT NULL DEFAULT 0;
ALTER TABLE workflows ADD COLUMN workspace_path TEXT;
ALTER TABLE workflows ADD COLUMN checkpoint_sha TEXT;
ALTER TABLE workflows ADD COLUMN context_summary TEXT;
ALTER TABLE workflows ADD COLUMN context_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE workflows ADD COLUMN session_mode TEXT;
