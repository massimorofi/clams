# Clams documentation

Clams is the control plane that plans a goal into tasks, runs them on Claude Code
executors, verifies each one against its acceptance criteria, and projects the
result to GitHub.

## Guides

| Page | What it covers |
| --- | --- |
| [Quickstart](../doc/quickstart.md) | Install, `.env` configuration, ports & addresses, token setup incl. the UI, first run |
| [clamsctl reference](../doc/clamsctl.md) | Every operator command and its parameters |
| [Deployment & state machines](../doc/deployment.md) | Docker topology, services, volumes, healthchecks, scaling, workflow & task state machines, leases, watchdog |
| [GitHub setup](../doc/github.md) | Token/credential scopes, Projects V2 kanban board setup, intake gestures, projection rules |
| [Self-improvement loop](self-improvement.md) | How a terminated workflow becomes an improvement proposal, how to review it in the web UI, and how an accepted proposal becomes a GitHub backlog issue |

## Reading order

1. [Quickstart](../doc/quickstart.md) to get a planner and an executor running.
2. [Deployment & state machines](../doc/deployment.md) to understand what the
   planner is doing to a workflow and why.
3. [GitHub setup](../doc/github.md) if you want intake and projection wired up.
4. [Self-improvement loop](self-improvement.md) once workflows are finishing and
   you want Clams to propose its own changes — it is off by default
   (`CLAMS_IMPROVEMENTS_ANALYSIS_ENABLED`).

## Repository map

```
src/clams/     planner, API, runner, outbox, improvements
frontend/      the control-plane web UI (React + Vite)
doc/           operator guides (quickstart, clamsctl, deployment, github)
docs/          design/behaviour explanations, indexed here
migrations/    numbered SQLite migrations
tests/         unit, integration, contract and chaos tests
```
