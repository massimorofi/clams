# GitHub setup — credentials, Projects V2 board, workflow

- [1. Token & scopes](#1-token--scopes)
- [2. Create the Projects V2 board](#2-create-the-projects-v2-board)
- [3. Register the project with Clams](#3-register-the-project-with-clams)
- [4. Labels Clams creates](#4-labels-clams-creates)
- [5. Workflow: gestures & projection](#5-workflow-gestures--projection)
- [6. Failure modes & verification](#6-failure-modes--verification)
- [7. Delivery: pushed task branches and merged branch cleanup](#7-delivery-pushed-task-branches-and-merged-branch-cleanup)
- [8. Deferred: configurable intake policy modes](#8-deferred-configurable-intake-policy-modes)

---

## 1. Token & scopes

Clams needs a **classic PAT** with:

| Scope | Needed for |
|---|---|
| `repo` | read issues/bodies, create sub-issues, comment, push task branches |
| `project` | read **and write** the Projects V2 board (move cards) |

`read:project` is **not** enough — moving a card is a mutation, and a read-only
token fails on the first write after looking healthy. There is no
`update:project` scope; the write scope is literally `project`.

If you already use `gh` CLI:

```bash
gh auth refresh -s project
gh auth status    # scope line must include 'project'
```

Put the token in `.env` as `CLAMS_GITHUB_TOKEN=…` and recreate the planner
(`./clamsctl restart planner`). Without a token Clams still runs — GitHub
intake/projection are simply skipped (ad-hoc workflows only).

### Where the token must reach

`CLAMS_GITHUB_TOKEN` covers Clams' own API calls (intake, board projection).
Git itself needs the token in **two more places**:

- **executor-runner** pushes task branches after a passing gate
  (`src/clams/executor/worktree.py`); remotes are deliberately token-free, so
  compose mounts `config/clams-gitconfig` as `GIT_CONFIG_GLOBAL` in the clams
  containers and its credential helper feeds `$CLAMS_GITHUB_TOKEN` to git at
  push time. No extra setup — just keep `CLAMS_GITHUB_TOKEN` in `.env`.
- **Claudio agent containers** (only if the agent runs `git`/`gh` itself):
  set `GITHUB_TOKEN`/`GH_TOKEN`, the `GIT_AUTHOR_*`/`GIT_COMMITTER_*` identity
  and the credential-helper `GIT_CONFIG_*` block in `.env.claudio-executor` /
  `.env.claudio-planner` (template: `.env.claudio.example`). Without the
  identity, the agent's `git commit` fails with *"Please tell me who you are"*.
  Recreate (not just restart) after editing:
  `docker compose up -d --force-recreate claudio-executor`.

## 2. Create the Projects V2 board

1. GitHub → your repo/org → **Projects → New project → Table board** (a
   Kanban layout grouped by a **Status** single-select field).
2. The Status field **must contain options with these exact names** (the code
   matches them literally):

   | Option | Role |
   |---|---|
   | `Backlog` | inbound **cancel** gesture (move a card back here to cancel its workflow) |
   | `Ready` | inbound **enqueue** gesture |
   | `In progress` | outbound: workflow running / task dispatched |
   | `In review` | outbound: workflow in review or blocked (the board has no Blocked column) |
   | `Done` | outbound: workflow done |

3. Copy the board URL: `https://github.com/users/<you>/projects/<N>` — you need
   `<N>` (or the whole URL) for registration.

## 3. Register the project with Clams

Two ways:

**a) `config/clams.yaml`** (static, applied at planner boot):

```yaml
projects:
  - repo: owner/repo
    enabled: true
    base_ref: main
    gh_project_number: 2      # 0 = board disabled → label-driven project
    status_field: Status
```

**b) `config_patch` command** (live, no restart) — Clams resolves the board URL
to GraphQL node ids (`gh_project_node_id`, `status_field_id`, `ready_option_id`)
and stores them in the `projects` table:

```bash
curl -X POST http://localhost:1075/api/v1/commands \
  -H "Authorization: Bearer $CLAMS_API_TOKEN" -H 'Content-Type: application/json' \
  -d '{"kind":"config_patch","payload":{"projects":[{"repo":"owner/repo","enabled":true,"base_ref":"main","gh_board_url":"https://github.com/users/you/projects/2"}]}}'
```

A project **without** a board (`gh_project_number: 0`) is label-driven:
`status:Ready` label enqueues, `status:Cancelled` cancels.

## 4. Labels Clams creates

`ensure_label` auto-creates them on the repo: `status:Ready`,
`status:In Progress`, `status:Review`, `status:Blocked`, `status:Done`,
`status:Cancelled`, and `clams:task` (marks Clams' own sub-issues — they are
**never** re-decomposed).

A board **Status option** and a repo **label** are separate objects. The board's
`In review` option has no automatic label counterpart: on a repo whose labels are
only `status:Blocked`, `status:Done`, `status:In Progress`, `status:Ready`, an
operator who wants the label to mirror the column must create it once, e.g.
`gh label create 'status:In review' --color 1d76db --repo <owner>/<repo>`.
Moving a Projects V2 card is also **not** done by the label — it needs
`gh project item-edit` with the board's Status field id and the `In review`
option id (`clamsctl`/`config_patch` resolve those ids at registration time).

## 5. Workflow: gestures & projection

Only **two inbound gestures** are honoured (label is truth for machine state);
everything else is outbound projection via the idempotent outbox relay.

```mermaid
flowchart TD
    subgraph BOARD["Projects V2 board / issues"]
        RDY["card → Ready column<br/>(or status:Ready label)"]
        BL["card → Backlog column<br/>(or status:Cancelled label)"]
    end
    RDY -->|"intake poll (every 60 s)"| ENQ{issue already<br/>intaken?}
    ENQ -->|yes UNIQUE guard| SKIP[skip — no duplicate]
    ENQ -->|no| WF[workflow → intake<br/>card → In progress]
    WF --> PLAN{Claudio-P plan<br/>valid?}
    PLAN -->|no after 1 repair retry| BLOCK[workflow blocked<br/>+ alert]
    PLAN -->|yes| SUB["one sub-issue per task<br/>addSubIssue + clams:task label"]
    SUB --> EXEC[tasks execute<br/>card stays In progress]
    EXEC --> OUT{all tasks terminal}
    OUT -->|all success| DONE["card → Done<br/>comment: workflow complete"]
    OUT -->|any failed, replans left| PLAN
    OUT -->|replans exhausted| BLOCKB["card → In review<br/>comment: blocked"]
    BL -->|"intake sweep"| CANCEL[cancel command<br/>workflow + tasks → cancelled<br/>card → Backlog]
    BLOCK -->|operator replan command| PLAN
```

Projection details:

- **Sub-issues**: created per task via GraphQL `addSubIssue`, labelled
  `clams:task` + `status:In Progress`; task state changes move their labels
  (success→`status:Done`, failed→`status:Blocked`, waiting_input→`status:Review`).
- **Comments** (question asked, workflow done/blocked) embed an
  `<!-- gh:…:idempotency-key -->` marker so a relay crash between the GitHub
  call and the mark-sent never duplicates a comment.
- **Rate limits**: the client honours `Retry-After` / secondary-limit headers.
- **Budget**: intake polls every 12 planner cycles (60 s); at most 3 planning
  LLM calls per cycle.

### Replan and sub-issue idempotency

**Replan.** When any task of a plan fails review the planner discards the
remaining plan and emits a **fresh plan that replaces the old tasks**
(`review → planning` in the diagram above, guarded by
`replans < CLAMS_MAX_REPLANS`). The budget is enforced in Clams, not
in GitHub. Exhausting it — or an operator invoking the replan command explicitly
after a `blocked` workflow — re-enters planning; a workflow that has already
exhausted its replans moves to `blocked`, raises an alert and its card goes to
`In review` (the board has no `Blocked` column). Replanning never reuses a task
id, so the sub-issue idempotency key below always identifies exactly one task.

**Sub-issue idempotency.** Every projection is keyed so a replayed command
cannot create a second artefact:

- task sub-issues are created with `idempotency-key: clams-task-<task-id>`; a
  duplicate response is resolved by searching
  `repo:owner/repo in:comments clams-task-<task-id>` and reading the issue
  number out of the result URL;
- the workflow issue uses `idempotency-key: clams-workflow-<workflow-id>`;
- a board card is looked up before `gh project item-add`, so a re-run does not
  add a second card;
- comments carry a `<!-- gh:…:idempotency-key -->` marker;
- task sub-issues are labelled `clams:task` and are **never** re-decomposed —
  `clams:task` is excluded from intake polling;
- all of it runs through the idempotent outbox relay, so a redelivered command
  is a no-op rather than a duplicate comment, label or card.

## 6. Failure modes & verification

| Symptom | Cause / fix |
|---|---|
| Cards never move, no error | token missing `project` scope → `gh auth refresh -s project` |
| `intake board sweep failed` in planner log | board URL/number wrong, or Status option names differ from the table above |
| Sub-issues missing on old workflows | fixed in `372db6a`/`a991ac4` — rebuild the planner |
| 403 secondary rate limit | Clams backs off automatically; reduce polling by raising `CLAMS_INTAKE_EVERY_N_CYCLES` |
| Verify live | `docker exec clams-planner-1 sqlite3 /data/clams.db "SELECT gh_project_node_id,status_field_id,ready_option_id FROM projects;"` — all three non-NULL for a board project |

## 7. Delivery: pushed task branches and merged branch cleanup

There is **no GitHub webhook receiver and no PR/CI correlation in this tree**:
intake is the poll-based sweep in `src/clams/github/intake.py`, and the only
inbound channels are that poll plus the `clams:events` Redis stream. Clams does
not open pull requests either — `src/clams/github/client.py` speaks issues,
labels, comments, sub-issues and board cards, nothing under `/pulls`.

What delivery looks like today:

| Step | Where | Effect |
|---|---|---|
| Gate passes, branch pushed | `src/clams/executor/runner.py` → `wt.push()` in `src/clams/executor/worktree.py` | `clams/<task_id>-a<attempt>` lands on `origin` with the task's commits; the branch name and head SHA travel in the `task.result` event |
| Review + projection | `src/clams/planner/review.py` → `src/clams/github/projection.py` | all tasks terminal → workflow `review` → `done`; the card moves to `Done` and the workflow issue gets the idempotent "workflow complete" comment |
| Integration, then cleanup | `src/clams/executor/worktree.py` | once the task branch has been integrated (its PR merged, i.e. the workflow is terminal) the **merged task branch is deleted after integration**: the worktree goes first (`git worktree remove --force`) and the local `clams/<task_id>-a<attempt>` branch is deleted from the base clone with it, while the periodic `git fetch --all --prune` drops the stale remote-tracking ref |

Why the cleanup matters operationally:

* Without it the base clone under `<work_root>/<project_slug>/repo` accumulates
  one branch per attempt forever, and `git branch --list 'clams/*'` stops being
  readable.
* A retry must never be seeded from a branch that is already merged — the
  executor seeds attempt N from attempt N-1's branch only while that branch is
  still live work (see
  [deployment.md](deployment.md#worktree-and-merged-task-branch-cleanup)).
* Deleting a merged task branch is **best-effort**: a failure is logged as a
  warning and never fails the task.
* A branch that is **not** merged is never touched. A task whose PR is still
  under review keeps its branch, and a failed attempt's worktree is kept for
  `keep_failed_worktree_hours` (24) so an operator can inspect it.

**A green GitHub check is never Clams gate evidence.** Success is decided
executor-side by the deterministic evidence gate (see
[deployment.md §4](deployment.md#4-task-state-machine)); CI status is at most
informational for a human reviewer.

## 8. Deferred: configurable intake policy modes

**Improvement 4 — configurable intake policy modes (shadow / enforce)** was
never scoped to an issue and nothing was implemented for it. The delivered
intake is a single allowlisted poll path with no mode selector; shipping a
half-mode selector would have been worse than none.

Deferred acceptance criteria, for whoever picks this up:

* one mode selector with exactly three allowed values;
* `shadow` mode records would-be actions **without** dispatching them;
* `enforce` mode blocks out-of-scope writes.
