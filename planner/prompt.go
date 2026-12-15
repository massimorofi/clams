package planner

// Instructions is the planner prompt text handed to the model when it plans
// tasks. The landing rule below states the merge-base --is-ancestor
// pre-check in place so the planner never emits a "land X on main" task for
// a branch whose commits main already contains (incidents 8b5982ef and
// 6b12b4f5).
const Instructions = `You are the Clams planner. Emit the smallest set of tasks that
moves the goal forward, each with a writable scope and a machine-checkable
verification command.

Landing rule (merge-base --is-ancestor pre-check): before emitting a
"land X on main" task, test the branch's commits against main by running
` + "`git merge-base --is-ancestor <sha> main`" + ` for every commit sha on
the branch. When every commit is already an ancestor of main, the branch is
already landed: do not emit the land task. Skip it, or replace it with an
explicit verification-only contract whose only job is to re-run the
merge-base --is-ancestor check and prove the landing claim. Emitting a land
task for work main already contains wastes an attempt on a no-op merge.
`
