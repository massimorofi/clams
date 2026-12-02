# Self-improvement loop

Clams turns what it learns from a finished workflow into a reviewable queue of
**improvement proposals**, and turns the ones an operator accepts into GitHub
backlog issues. The loop is dark by default: nothing is analysed and nothing is
filed until the config flag is enabled.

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
(`src/clams/planner/review.py`) calls
`clams.improvements.analyzer.analyze_on_terminal()` exactly once per workflow.
The hook never changes the workflow's outcome and never raises: a failed
analysis is logged and the workflow keeps its verdict.

## 2. Input: postmortem + feedback

The analysis gathers the two signals Clams already collects about a finished
workflow:

* the **postmortem** produced for the workflow, and
* the **feedback** Claudio gave about how the work went.

Both are put into a single consolidated prompt (`build_prompt`), so one agent
run per terminated workflow is enough.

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
reachable from the sidebar) lists the pending queue: target (Clams / Claudio),
kind (enhancement / bugfix), title, detail and the source workflow. Each row has
a checkbox; **Accept** and **Refuse** at the top send the checked ids to the API
and refresh the list.

| Route | Effect |
| --- | --- |
| `GET /api/improvements?status=pending` | the queue, newest first (`status=all` includes decided rows) |
| `POST /api/improvements/decisions` | `{"ids": [...], "decision": "accept" \| "refuse"}` |

`accept` sets `status='accepted'`; `refuse` deletes the row. An unknown decision
is a `422` and touches nothing. Every applied decision appends an `improvement`
domain event to `events`, which is what the SSE stream tails — so the UI refreshes
without polling.

## 5. Accept files a GitHub backlog issue; refuse deletes

The `file_improvements` command (`src/clams/planner/improvements_command.py`) is
the only place that acts on decisions:

* every `accepted` proposal enqueues **one** `gh_issue` outbox row, routed by
  target (`clams` → the Clams repo, `claudio` → the Claudio project, overridable
  with `payload["repos"]`), labelled `self-improvement`, with the proposal detail
  plus its workflow evidence as the body;
* every `refused` proposal is deleted, so the queue does not accumulate rejected
  noise;
* `pending` and `filed` rows are untouched, which makes the command idempotent.

The outbox relay is the only path to GitHub. It creates the issue and only then
marks the proposal `filed` with the returned issue URL — a failed delivery stays
`accepted` and is retried, and because `mark_filed` flips only `accepted` rows an
at-least-once redelivery cannot file the same proposal twice. A `gh_issue` whose
GitHub response carries no usable URL fails the delivery rather than filing a
dead link.

## Enabling the loop

The flag is `improvements_analysis_enabled` on `clams.config.Settings`
(`src/clams/config.py`), **default `False`** — it costs one agent run per
finished workflow and every proposal needs triage.

Set it in the environment of the **planner** container (the process that runs the
review step), using the `CLAMS_` env prefix:

```bash
CLAMS_IMPROVEMENTS_ANALYSIS_ENABLED=true
```

or in `docker-compose.yml` / `.env`:

```yaml
environment:
  CLAMS_IMPROVEMENTS_ANALYSIS_ENABLED: "true"
```

The analysis needs a Claudio endpoint to ask, i.e. `claudio_planner_url` (and
`claudio_planner_token`) must be configured; without one the analysis is skipped
with a log line and the queue stays empty. Filing issues additionally needs the
GitHub credentials described in [GitHub setup](../doc/github.md).

## Troubleshooting

| Symptom | Check |
| --- | --- |
| queue stays empty | flag on in the planner container? `claudio_planner_url` set? look for `improvement analysis skipped` in the planner log |
| proposals accepted but no issue | the `file_improvements` command must run (planner cycle) and the outbox relay must be delivering; `GET /api/improvements?status=accepted` shows what is waiting |
| same proposal keeps coming back | it is a different fingerprint; duplicates are keyed on target + normalised title |
| `filed` but wrong repo | `payload["repos"]` override, or `REPO_FOR_TARGET` in `improvements_command.py` |

## Code map

| Concern | File |
| --- | --- |
| analysis + validation | `src/clams/improvements/analyzer.py` |
| terminal-state hook | `src/clams/planner/review.py` |
| queue HTTP surface | `src/clams/api/improvements_api.py`, `src/clams/api/repo_improvements.py` |
| filing command | `src/clams/planner/improvements_command.py` |
| planner-side queue | `src/clams/db/repo_improvements.py` |
| issue delivery | `src/clams/outbox.py` (`gh_issue`) |
| review UI | `frontend/src/components/Improvements.tsx` |
| tests | `tests/unit/test_improvements_analyzer.py`, `tests/unit/test_improvements_command.py`, `tests/integration/test_improvements_api.py`, `tests/integration/test_improvements_e2e.py` |
