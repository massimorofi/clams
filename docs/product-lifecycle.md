# Product lifecycle — running a software product end to end with Clams

This is the practical guide: from an empty GitHub repository to a backlog of
requirements that Clams picks up, executes, and lands on the base branch —
and exactly what happens to your issues while the work is in flight.

The internal workflow state machine (the eleven `workflows.status` values and
their triggers) is covered by
[workflow-state-machine.md](workflow-state-machine.md); this page is the
GitHub-side view an operator actually sees: issues, cards, labels, comments,
and sub-issues. The line-level reference for every projection is
[../doc/github.md](../doc/github.md).

## The shape of it

Clams manages a product through three objects:

| Object | Lives in | Role |
|---|---|---|
| **Repository** | GitHub | the code; Clams lands finished work on its base branch (`main` by default) |
| **Project board** | GitHub Projects V2 | the backlog and the kanban; its **Status** column drives intake and mirrors progress |
| **Clams project row** | Clams (`projects` table) | binds the two together: repo slug, base ref, board node ids, enabled flag |

Requirements are GitHub issues. You write them, you move them to **Ready**,
and Clams turns each one into a workflow: plan → tasks (as sub-issues) →
executors → evidence gate → merge to the base branch.

## Step 1 — Create the GitHub repository

Create the repo the product will live in (private is fine — Clams uses a token
with `repo` scope):

```bash
gh repo create acme/widget --private --clone
cd widget
git commit --allow-empty -m "chore: initial commit"
git push -u origin main
```

Any default branch works; Clams lands on whatever `base_ref` you configure
(usually `main`). Clams does **not** open pull requests — delivery is
branch-based: executors push task branches (`clams/<task-id>-a<attempt>`) and
the executor merges the workflow's integration ref into `origin/<base_ref>`.

## Step 2 — Create the project with the expected layout

Clams is board-driven when the project has a GitHub Projects V2 board. Create
one (GitHub → your repo or org → **Projects → New project → Table board**,
switch the view to Kanban grouped by **Status**) and make sure the **Status**
single-select field contains options with these **exact names** — the code
matches them literally:

| Status option | Direction | Meaning |
|---|---|---|
| `Backlog` | inbound | parked requirements; moving a card back here **cancels** its workflow |
| `Ready` | inbound | the enqueue gesture — Clams picks cards up from here |
| `In progress` | outbound | workflow running / tasks dispatched |
| `In review` | outbound | workflow in review or blocked (the board has no Blocked column) |
| `Done` | outbound | workflow finished green |

Copy the board URL (`https://github.com/users/<you>/projects/<N>`) — you need
it for registration.

A project **without** a board is label-driven instead: the `status:Ready`
label enqueues and `status:Cancelled` cancels. Clams auto-creates its labels
(`status:Ready`, `status:In Progress`, `status:Review`, `status:Blocked`,
`status:Done`, `status:Cancelled`, `clams:task`) on first use.

## Step 3 — Configure the Clams project

The token needs **two scopes**: `repo` and `project` (read-only `read:project`
is not enough — moving a card is a mutation). Put it in `.env` as
`CLAMS_GITHUB_TOKEN=…` and recreate the planner (`./clamsctl restart planner`).
Full token wiring (including git's credential helper for pushes) is in
[../doc/github.md](../doc/github.md) and
[../doc/quickstart.md](../doc/quickstart.md).

Then register the project — either statically in `config/clams.yaml`:

```yaml
projects:
  - repo: acme/widget
    enabled: true
    base_ref: main
    gh_project_number: 2      # the <N> from the board URL; 0 = label-driven
    status_field: Status
```

or live, without a restart, through the `config_patch` command (Clams resolves
the board URL to GraphQL node ids and stores them):

```bash
curl -X POST http://localhost:1075/api/v1/commands \
  -H "Authorization: Bearer $CLAMS_API_TOKEN" -H 'Content-Type: application/json' \
  -d '{"kind":"config_patch","payload":{"projects":[{"repo":"acme/widget","enabled":true,"base_ref":"main","gh_board_url":"https://github.com/users/you/projects/2"}]}}'
```

Verify registration: for a board project, `gh_project_node_id`,
`status_field_id` and `ready_option_id` are all non-NULL in the `projects`
table (see the live check in [../doc/github.md](../doc/github.md) §6).

## Step 4 — Add requirements to the backlog

One issue per requirement: title = the outcome wanted, body = context and
acceptance hints. File them freely — issues whose cards sit in **Backlog**
(or, label-driven, that lack `status:Ready`) are never touched by Clams. The
backlog is yours; **Ready** is the handoff.

```bash
gh issue create --repo acme/widget --title "Export usage report as CSV" --body "..."
```

## Step 5 — Move items to Ready

Drag the card from `Backlog` to `Ready` (or add the `status:Ready` label on a
label-driven project). The intake sweep runs about every 60 seconds
(`src/clams/github/intake.py`): it finds the Ready card, creates a workflow
for the issue, and immediately moves the card to `In progress` (or adds
`status:In Progress`). Re-polling the same card is idempotent — a UNIQUE
guard means one issue produces at most one workflow.

Two more inbound gestures are honoured, and only these two:

* **card → `Backlog`** (or `status:Cancelled`): a cancel command is queued;
  the workflow and its non-terminal tasks end `cancelled`.
* **card dragged back to `Ready` after the workflow already ended**: instead
  of silently skipping it, Clams gives an explicit signal — if the issue is
  closed or the workflow is `done`, the card is moved to `Done`; if the
  workflow is `cancelled` and the issue is open, a persistent alert names the
  issue and workflow so you know why it is not being re-run.

## What happens to the issue while Clams works

Everything Clams writes back to GitHub (comments, labels, card moves,
sub-issues) goes through an idempotent outbox relay keyed like
`gh:<kind>:<id>`, so a crash between "GitHub call done" and "mark sent" can
never duplicate a comment or a card move.

### Intake and planning

1. The issue gets a workflow row (`intake` → `planning`); the card is already
   in `In progress`.
2. The planner agent produces a task plan. **Each task becomes a sub-issue**
   of your issue (native GitHub sub-issues), labelled `clams:task` +
   `status:In Progress`, with the task's objective, acceptance criteria,
   verification commands and writable paths in the body.
3. Plan accepted → workflow `running`. Sub-issues are reconciled by task
   title on replans: unchanged tasks keep their sub-issue, dropped tasks get
   theirs closed with a "Superseded by a replan" comment, genuinely new tasks
   get one new sub-issue. N replans of the same plan produce zero duplicates.

### Execution

Each task runs in its own worktree on a pushed branch
(`clams/<task-id>-a<attempt>`). The task's terminal state is mirrored onto
its sub-issue:

| task ends | sub-issue effect |
|---|---|
| `success` | label `status:Done`, then **closed** with a "Task succeeded" comment (the work is on the workflow ref; an open child under a closed parent is clutter) |
| `failed` | label `status:Blocked` |
| `waiting_input` | label `status:Review` + a "**Clams needs input**" comment asking the question (answer via the Clams UI/API) |

Your parent issue stays in `In progress` throughout; the sub-issues are where
per-task progress is visible.

### Review and outcomes

When every task is terminal, the workflow goes through `review`: the evidence
gate re-runs the verification commands, and the outcome decides both the
workflow status and the GitHub projection.

| outcome | workflow status | what your issue sees |
|---|---|---|
| green, nothing produced | `done` | "Clams: workflow complete, all tasks passed the evidence gate." comment; card → `Done` / label `status:Done` |
| green, merged cleanly | `landed` | same completion comment + `Done` projection once the merge commit is recorded on the base branch |
| green, merge conflicts | `needs_landing` | issue stays open; a "**Clams needs input: automatic merge conflicted**" comment lists the files and the two ways forward (`clams workflow integrate …` with or without an agent); after a human resolves the drift the integrate command lands it and the `Done` projection fires |
| gate rejected / failures, replans left | `planning` (replan) | card stays `In progress`; sub-issues reconcile as above |
| failures, replans exhausted | `blocked` | "Clams: workflow blocked…" comment; card → `In review` / label `status:Blocked` |
| every required task cancelled | `cancelled` | card → `Backlog` / label `status:Cancelled` |

Note the board mapping has no `Blocked` column: a blocked workflow's card
sits in `In review` (an operator decision recorded in
`src/clams/github/projection.py`).

**The parent issue is not auto-closed.** The `Done` column / `status:Done`
label plus the completion comment are the terminal signal; closing the issue
itself is your gesture. (Sub-issues *are* auto-closed on task success or
supersede.)

### Recovery

A `blocked` or `failed` workflow is re-openable by operator command
(`replan`, `recover`, `retry` — see
[../doc/workflow-recovery.md](../doc/workflow-recovery.md)); `recover` also
sweeps orphan and stale-success sub-issues so the issue's child list matches
the current plan. The run then flows through the same projection path.

## The lifecycle diagram

```mermaid
stateDiagram-v2
    [*] --> Backlog: file the requirement (issue + card)
    Backlog: Backlog
    Ready: Ready
    InProgress: In progress
    InReview: In review
    Done: Done

    Backlog --> Ready: operator moves card (or status:Ready label)
    Ready --> InProgress: intake sweep (~60 s) creates the workflow
    Ready --> Backlog: card back to Backlog = cancel gesture
    InProgress --> InProgress: replan — sub-issues reconciled by title
    InProgress --> InReview: blocked / needs input / merge conflict
    InProgress --> Done: green + landed — completion comment on the issue
    InReview --> InProgress: replan / recover / retry / integrate
    Done --> [*]: operator closes the issue
```

The internal side of each arrow (which workflow status change triggers it) is
in [workflow-state-machine.md](workflow-state-machine.md); the functional
overview of the machinery behind it is in [overview.md](overview.md), and the
reasons for the design in [design-rationale.md](design-rationale.md).

## Quick reference

| You want to… | Do this |
|---|---|
| queue work | card → `Ready` (or `status:Ready`) |
| stop work in flight | card → `Backlog` (or `status:Cancelled`) |
| answer a task's question | Clams UI → questions, or the questions API |
| land a conflicted workflow | `clams workflow integrate <workflow_id>` |
| re-run a failed/blocked workflow | `replan` / `recover` / `retry` command |
| check registration | `gh_project_node_id`, `status_field_id`, `ready_option_id` non-NULL in `projects` |
| throttle intake polling | raise `CLAMS_INTAKE_EVERY_N_CYCLES` |
