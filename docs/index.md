# Clams documentation index — `docs/`

This directory holds the conceptual documentation set: what Clams is for,
how its workflow lifecycle works, and why it is designed the way it is.
Every top-level page here is linked from this index (checked by
`scripts/docs_check.sh`).

| Document | What it covers |
|---|---|
| [overview.md](overview.md) | The functional purpose of Clams and its core functionalities: intake, planning, execution, evidence gates, landing, supervision, memory, channels, and the five enforced invariants. |
| [workflow-state-machine.md](workflow-state-machine.md) | Every workflow state, every transition and its trigger, the operator commands, and the implementation strategy — with a Mermaid state diagram. |
| [design-rationale.md](design-rationale.md) | How Clams fosters autonomous end-to-end agentic development, and the design choices that make it autonomous, reliable, and easy to recover from failures. |
| [product-lifecycle.md](product-lifecycle.md) | Practical end-to-end guide: create the GitHub repo and Projects V2 board, register the Clams project, feed the backlog, move items to Ready, and exactly what happens to the issues while work is in flight — with a lifecycle diagram. |

## Relationship to `doc/`

The reference and operations catalogue lives in
[../doc/index.md](../doc/index.md) (quickstart, deployment, clamsctl,
GitHub setup, recovery runbooks, and every per-package document). These
pages are the conceptual front door; `doc/` remains the authoritative
catalogue for implementation detail. In particular, the line-level code map
of the workflow status lifecycle is owned by
[../doc/workflow-statuses.md](../doc/workflow-statuses.md).
