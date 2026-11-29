-- 019: outbox routing metadata + send time.
--
-- The UI v2 outbox panel has to answer "who asked for this, who is it going to,
-- and did it actually leave" without parsing the payload. `payload` is opaque,
-- untrusted business data (issue bodies, agent messages), so routing is stored
-- as first-class columns written at enqueue time from the explicit
-- repo_outbox.KIND_ROUTING map -- never inferred from payload text.
--
--   sender     logical producer of the row ('clams:planner' for every kind
--              today; 'unknown' for a kind the map does not cover).
--   recipient  logical consumer / destination *channel* ('clams:executor',
--              'github:issue', ...). Deliberately not the concrete target:
--              repo/issue/stream ids stay in the payload, so a missing or
--              hostile payload can never forge a recipient.
--   sent_at    the instant the relay confirmed delivery (mark_sent). NULL while
--              pending/inflight, stamped when the row becomes 'sent', and set
--              back to NULL if a stuck row is reclaimed or re-queued -- i.e.
--              "sent_at IS NOT NULL" means "this row left the process exactly
--              once as far as we know", mirroring how 018 treats finished_at.
--
-- All three are nullable: rows written before this migration keep NULL (the
-- backfill below gives them the map values for their kind, so the panel never
-- shows a blank route for old traffic), and an insert that bypasses
-- repo_outbox.enqueue simply has no routing rather than a guessed one.
--
-- No new index: list_recent() reads newest-first with
-- `ORDER BY outbox_id DESC LIMIT n`, which is a backward scan of the INTEGER
-- PRIMARY KEY (the rowid), and claim_due keeps using idx_outbox_due.
--
-- NOTE: migrate() splits this file per line on sqlite3.complete_statement(),
-- so keep every statement terminated by ';' and free of mid-statement '--'.
ALTER TABLE outbox ADD COLUMN sender TEXT;

ALTER TABLE outbox ADD COLUMN recipient TEXT;

ALTER TABLE outbox ADD COLUMN sent_at TEXT;

-- `sent_at` is deliberately NOT backfilled: nothing recorded the delivery
-- instant before this migration, and `created_at` is only a lower bound --
-- inventing a send time would be a guess, which is exactly what this table
-- exists to avoid. Legacy 'sent' rows render with no send time.
--
-- Rows already in the table when this runs: stamp them with the same route the
-- enqueue path would have written today, so old traffic is displayable.
UPDATE outbox
   SET sender = CASE kind
                  WHEN 'bus_publish'  THEN 'clams:planner'
                  WHEN 'gh_comment'   THEN 'clams:planner'
                  WHEN 'gh_label'     THEN 'clams:planner'
                  WHEN 'gh_board_move' THEN 'clams:planner'
                  WHEN 'gh_subissue'  THEN 'clams:planner'
                  ELSE 'unknown'
                END
 WHERE sender IS NULL;

UPDATE outbox
   SET recipient = CASE kind
                  WHEN 'bus_publish'  THEN 'clams:executor'
                  WHEN 'gh_comment'   THEN 'github:issue'
                  WHEN 'gh_label'     THEN 'github:issue'
                  WHEN 'gh_board_move' THEN 'github:project'
                  WHEN 'gh_subissue'  THEN 'github:repo'
                  ELSE 'unknown'
                END
 WHERE recipient IS NULL;
