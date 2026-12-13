# Self-improvement loop

Clams turns what it learns from a finished workflow into a reviewable queue of
**improvement proposals**, and turns the ones an operator accepts into GitHub
backlog issues. The automatic half of the loop is dark by default: the
per-workflow analysis stays off until the config flag is enabled. The flag
gates only that hook — the Analysis button, the learnings sync and the
review/filing paths work regardless; with the flag off the queue simply never
fills from finished workflows.

```
terminated workflow
   └─ postmortem + feedback ──► analysis (one agent call)
                                     └─► proposals (pending)
                                              └─► review in the web UI
                                                       ├─ Accept ─► GitHub issue ─► 'filed'
                                                       └─ Refuse ─► deleted
```

## 1. Trigger: a workflow reaches a terminal state

When a workflow moves from non-terminal to terminal, the planner review step
(`src/clams/planner/review.py`) runs in two steps: `review_workflow()`
detects the transition and returns the terminal status inside the write
transaction, and the caller then runs `review_side_effects()` after that
transaction commits — which is what calls
`clams.improvements.analyzer.analyze_on_terminal()`. The hooks make LLM
round-trips and must never run inside the write transaction (a held SQLite
write lock starves every other writer); event application, the lease reaper
and the loop's self-heal sweep all follow this contract.

The hook fires exactly once per non-terminal→terminal transition, however
many times the review path revisits a workflow. A workflow an operator
replans or retries and that terminates again is analysed again; the
fingerprint dedupe in §3 keeps the queue free of the repeats.

The hook never changes the workflow's outcome and never raises: a failed
analysis is logged and the workflow keeps its verdict.

## 2. Input: postmortem + feedback

The analysis gathers the two signals Clams already collects about a finished
workflow:

* the **postmortem** produced for the workflow, and
* the **feedback** Claudio gave about how the work went — collected through
  the optional sources probed in `analyzer._FEEDBACK_SOURCES`; when no source
  is installed the prompt section renders `(no feedback available)`.

Neither signal is guaranteed, so the prompt has two fallbacks: a workflow
that ended `done`/`completed` with no postmortem of its own gets one
generated from its own records — per-task outcomes, failures encountered,
files touched (`clams.improvements.postmortem.generate_postmortem`) — and
when both signals are absent the analyst is grounded instead in an evidence
bundle built from the workflow's transcript (task results, tool activity,
diff summary; `build_transcript_evidence`), injected as an "Execution
evidence" section.

Everything is put into a single consolidated prompt (`build_prompt`), so one
agent run per terminal transition is enough.

## 3. Output: improvement proposals

Each returned proposal is validated before it is stored
(`analyzer.validate_proposal`): `target` must be `clams` or `claudio`, `kind`
must be `enhancement` or `bugfix`, and `title`/`detail` must be non-empty.
Malformed entries are skipped. A proposal whose fingerprint
(`sha1(target|normalised title)`) is already in the queue is counted as a
duplicate, so re-running the analysis cannot fill the queue with the same idea.

Proposals land in the `improvement_proposals` table with `status='pending'`.

## 4. Review in the web UI

The **Self-improvement** section (frontend/src/components/Improvements.tsx,
reachable from the sidebar) lists an aggregated view: the queued proposals
(target Clams / Claudio, kind enhancement / bugfix, title, detail and the
source workflow) plus the **Claudio learnings** synced from both agents
(text, source, status). The learning rows come from the planner loop, which
pulls both agents' `GET /api/v1/learning` feeds into the `claudio_learnings`
table on the `planner_learnings_sync_interval_s` cadence
(`src/clams/improvements/ingest.py`). The sync is insert-if-absent keyed on
source + upstream id, so a re-sync never resurrects a dismissed learning.

Each row has a checkbox; **Accept** and **Refuse** at the top send the
checked proposal ids to the decisions API and the checked learning ids to the
actions API, then refresh the list.

| Route | Effect |
| --- | --- |
| `GET /api/improvements?status=pending` | the queue, newest first (`status=all` includes decided rows) |
| `POST /api/improvements/decisions` | `{"ids": [...], "decision": "accept" \| "refuse"}` |
| `POST /api/improvements/actions` | `{"id": ..., "action": "create_skill" \| "create_issue" \| "dismiss", "project": ...}` — act on one learning; it flips to `done` only once the artifact exists (unknown id 404, already-actioned 409, failed creation 502) |
| `GET /api/improvements/analysis-status` | `{"running": bool, "started_at": str}` — whether an analysis pass holds the queue lock |

`accept` with a GitHub token on the API files the issue immediately: the
issue is created first, and only a proposal whose issue exists is flipped to
`accepted` and then `filed` (a creation failure answers 502 and leaves the
row `pending` for a retry). Without a client the decision is recorded as
`status='accepted'` and the planner's `file_improvements` command files it
later (§6). `refuse` deletes the row. An unknown decision is a `422` and
touches nothing. Every applied decision appends an `improvement` domain event
to `events`, which is what the SSE stream tails; the UI additionally
re-fetches the listing every 30 s and polls `analysis-status` every 5 s, so
the edit lock survives a page reload.

## 5. Consolidation: the Analysis button

The queue fills with the same idea worded differently, so the **Analysis**
button (`GET`/`POST /api/improvements/analyze` — either verb runs the same
store passes; Bearer-gated like the rest of the API) runs three consolidation
passes over the queue, in order:

1. **Incremental analysis** (`src/clams/improvements/analysis.py`): only
   improvements added or changed since the previous successful run are
   selected (one content hash per row), grouped and consolidated into the
   analysis results tables (`improvement_analysis_results`, with run
   bookkeeping in `improvement_analysis_state`). The queue itself is only
   stamped here (`last_analyzed_at`, plus a missing `content_hash`) — no rows
   are folded or deleted.
2. **Deterministic compaction** (`src/clams/improvements/compaction.py`):
   same-target rows whose normalized titles match collapse as duplicates;
   rows scoring at or above 0.90 similarity collapse, at or above 0.55
   merge with their bodies folded together (similarity is the better of
   token-set overlap and the Levenshtein edit ratio). The successor is the
   group's oldest row; absorbed rows are never deleted — they get
   `superseded_by` and the successor records `source_ids`, so every merge
   stays auditable and reversible before an issue is opened.
3. **Semantic consolidation** (`src/clams/improvements/consolidate.py`):
   the planner agent reads the whole surviving queue and proposes groups by
   meaning, not wording; every returned group is validated (known ids, ≥2
   members, one target, no id claimed twice, and no member named in a
   reported conflict) and applied through the same lineage writes; a
   `subsumption` group must name a `successor_id` that is one of its members.
   A dead or unreachable model degrades this pass to a no-op with a warning —
   the deterministic passes never depend on the model. Like the per-workflow
   analysis, this pass asks the Claudio planner (`claudio_planner_url`); with
   it empty the pass is skipped with a `no planner agent configured` warning
   while the deterministic passes still run. Its prompt is intentionally
   limited to this grouping contract; repository-wide architecture reviews
   and initiative planning belong in a separate, curated analysis, not this
   full-queue pass.

The `consolidate` prompt override must preserve the built-in JSON response
schema (`understanding` entries use `id`/`asks`; `groups` use `member_ids`,
`relation`, and `successor_id`; `conflicts` use `member_ids`/`why`) and insert
`{proposals}` exactly once. Since templates use Python `str.format`, literal
JSON braces must be escaped as `{{` and `}}`; `{proposals}` stays unescaped.
Older overrides that violate this contract fall back to the built-in prompt
with a warning. Reset an oversized or incompatible override to the built-in
version with a `prompt_patch` command whose `name` is `consolidate` and whose
`template` is empty. Increasing the timeout (the editable
`improvements_analysis_timeout_s` setting, default 600 s, range 30–3600) is
not a substitute for keeping this pass focused: an override that sends the
agent off to inspect code can exhaust its output budget and truncate the
JSON reply before it lands.

A store run holds an exclusive queue lock
(`runtime_state.improvements_analysis_running`): while a pass runs,
decisions, actions and further analyses are refused with `409`. A stamp
older than twice the analysis timeout plus two minutes (default: 22 minutes)
is treated as stale and cleared by the next request or at boot.

The response carries each pass's counters plus a merged `warnings` list: the
incremental pass at the top level (`scanned`, `skipped`, `selected`,
`duplicates`, `merges`, the full compacted `improvements` view and this run's
`proposals`), the deterministic pass under `queue_compaction` (`compacted`,
`absorbed`, `duplicates`, `merges`, `error`) and the semantic pass under
`consolidation` (`scanned`, `candidates`, `absorbed`, `subsumptions`,
`applied`). Stage failures are recorded, never silent. A POST whose JSON body
carries an `improvements` array instead compacts the *posted* records without
touching the store (malformed JSON is a `400`).

Absorbed rows leave the pending listing (a status filter hides rows that
carry `superseded_by`), and the filing command skips them, so a folded-in
proposal can never be filed twice.

## 6. Filing: what the planner command does with decisions

This is the path when the API has no GitHub client; with a token configured,
**Accept** has already filed the issue (§4) and the row is `filed` before
this command runs. The `file_improvements` command
(`src/clams/planner/improvements_command.py`) acts on the recorded decisions:

* every `accepted` proposal that no compaction pass has absorbed (rows
  carrying `superseded_by` are skipped — see §5) enqueues **one** `gh_issue`
  outbox row, routed by target (`clams` → the Clams repo, `claudio` → the
  Claudio project, overridable with `payload["repos"]`), labelled
  `self-improvement`, with the proposal detail plus its workflow evidence as
  the body;
* every `refused` proposal is deleted, so the queue does not accumulate rejected
  noise;
* `pending` and `filed` rows are untouched, which makes the command idempotent.

On this path the outbox relay is the only route to GitHub. It creates the
issue and only then marks the proposal `filed` with the returned issue URL —
a failed delivery stays `accepted` and is retried with exponential backoff;
after `outbox_max_attempts` (default 5) the outbox row goes `dead` and an
alert is raised, leaving the proposal `accepted`. Because `mark_filed` flips
only `accepted` rows, an at-least-once redelivery cannot file the same
proposal twice. A `gh_issue` whose GitHub response carries no usable URL
fails the delivery rather than filing a dead link.

## Enabling the loop

The flag is `improvements_analysis_enabled` on `clams.config.Settings`
(`src/clams/config.py`), **default `False`** — it costs one agent run per
finished workflow and every proposal needs triage.

Set it in the environment of the **planner** container (the process that runs the
review step), using the `CLAMS_` env prefix:

```bash
CLAMS_IMPROVEMENTS_ANALYSIS_ENABLED=true
```

In this stack the flag is set in `.env` (`CLAMS_IMPROVEMENTS_ANALYSIS_ENABLED=True`),
which every clams container loads via `env_file: .env`; to set it in
`docker-compose.yml` instead, add it to the shared env anchor the services
use.

The analysis needs a reachable Claudio planner endpoint: `claudio_planner_url`
is the only required setting (default `http://127.0.0.1:1072`; the compose
stack points it at the planner agent). `claudio_planner_token` is optional —
it is sent as a Bearer header only when set. Without a URL the analysis is
skipped with a log line and the queue stays empty. Filing issues additionally
needs the GitHub credentials described in [GitHub setup](github.md).

## Troubleshooting

| Symptom | Check |
| --- | --- |
| queue stays empty | flag on in the planner container? `claudio_planner_url` set? look for `improvement analysis skipped` in the planner log |
| proposals accepted but no issue | with a GitHub token on the API, **Accept** files the issue immediately and marks the row `filed` (a creation failure answers 502 and leaves the row `pending`); only without API credentials do accepted rows wait for the planner's `file_improvements` command and the outbox relay — `GET /api/improvements?status=accepted` shows what is waiting |
| same proposal keeps coming back | it is a different fingerprint; duplicates are keyed on target + normalised title |
| `filed` but wrong repo | direct API filing routes via `resolve_repo` in `src/clams/improvements/actions.py` (`REPO_FOR_PROJECT`, overridable with `settings.improvement_repos`); the outbox path uses `payload["repos"]` or `REPO_FOR_TARGET` in `improvements_command.py` |
| semantic consolidation times out | reset the `consolidate` prompt override; it must be a queue-scoped grouping prompt with one `{proposals}` placeholder |
| semantic pass applied nothing; warning `planner consolidation reply had no parseable JSON` | the warning comes back in the analyze response's `warnings` list (shown in the UI), not in the planner log; a broken or overreaching `consolidate` override is the usual cause — an agent told to inspect code can exhaust its output budget and truncate the JSON reply. Reset the override to the built-in (`prompt_patch` with an empty `template`) |
| a decision or **Analysis** answers 409 "analysis pass is running" | the queue lock is held by a running pass — `GET /api/improvements/analysis-status` shows it; a lock older than twice the analysis timeout plus 120 s (default 22 min) is treated as stale and cleared automatically |

## Code map

| Concern | File |
| --- | --- |
| analysis + validation | `src/clams/improvements/analyzer.py` |
| postmortem generation fallback | `src/clams/improvements/postmortem.py` |
| consolidation passes | `src/clams/improvements/analysis.py`, `src/clams/improvements/compaction.py`, `src/clams/improvements/consolidate.py` |
| learnings ingest + store | `src/clams/improvements/ingest.py`, `src/clams/db/repo_learnings.py` |
| learning actions + direct GitHub filing | `src/clams/improvements/actions.py` |
| terminal-state hook | `src/clams/planner/review.py` |
| queue HTTP surface | `src/clams/api/improvements_api.py`, `src/clams/api/repo_improvements.py` |
| filing command | `src/clams/planner/improvements_command.py` |
| planner-side queue | `src/clams/db/repo_improvements.py` |
| issue delivery | `src/clams/outbox.py` (`gh_issue`) |
| review UI | `frontend/src/components/Improvements.tsx` |
| tests | `tests/unit/test_improvements_analyzer.py`, `tests/unit/test_improvements_command.py`, `tests/unit/test_improvement_compaction.py`, `tests/unit/test_improvement_consolidation.py`, `tests/unit/test_improvement_lineage.py`, `tests/unit/test_improvements_accept_issue.py`, `tests/unit/test_improvements_ingest.py`, `tests/unit/test_repo_improvements.py`, `tests/integration/test_improvements_api.py`, `tests/integration/test_improvements_e2e.py`, `tests/integration/test_improvements_ingest_api.py` |
