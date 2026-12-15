package planner

import "fmt"

// TaskKind distinguishes the tasks task dispatch can emit for a branch that
// is meant to end up on main.
type TaskKind string

const (
	// TaskKindLand is the "land X on main" follow-up task: merge the
	// branch's commits into main and resolve any conflicts.
	TaskKindLand TaskKind = "land"
	// TaskKindVerifyOnly is the explicit verification-only contract that
	// replaces a land task when the pre-check shows the branch's commits
	// are already ancestors of main. It carries no writable scope: its
	// whole job is to machine-prove the landing claim.
	TaskKindVerifyOnly TaskKind = "verify-only"
)

// Task is one task emitted by task dispatch.
type Task struct {
	Kind         TaskKind
	Title        string
	Description  string
	Verification string
}

// LandRequest describes the "land <Branch> on main" task that dispatch is
// about to emit: the repository, the main ref to test against, the branch
// name, and the shas of the branch's commits that are meant to land.
type LandRequest struct {
	RepoDir string
	MainRef string
	Branch  string
	Commits []string
}

// PlanLandTask is the task-dispatch entry point for landing a branch on
// main. Before emitting a "land X on main" task it runs the
// merge-base --is-ancestor pre-check (CommitsLandedOnMain) against the
// branch's commits:
//
//   - every commit already an ancestor of main -> the branch is already
//     landed, so no land task is emitted; PlanLandTask returns an explicit
//     verification-only contract instead. This is the pattern hit by the
//     8b5982ef incident (branch tip already merged into main) and the
//     6b12b4f5 incident (feature plus tests already committed at a landed
//     sha): both re-raised land tasks for work main already contained.
//   - some commit is not on main -> the ordinary land task is returned.
func PlanLandTask(req LandRequest) (*Task, error) {
	landed, err := CommitsLandedOnMain(req.RepoDir, req.MainRef, req.Commits)
	if err != nil {
		return nil, fmt.Errorf("planner: land pre-check for %s: %w", req.Branch, err)
	}
	if landed {
		return verificationOnlyContract(req), nil
	}
	return landTask(req), nil
}

// landTask builds the ordinary "land X on main" task.
func landTask(req LandRequest) *Task {
	return &Task{
		Kind:  TaskKindLand,
		Title: fmt.Sprintf("land %s on %s", req.Branch, req.MainRef),
		Description: fmt.Sprintf(
			"Merge branch %s into %s and resolve any conflicts; the branch "+
				"has commits that are not yet ancestors of %s.",
			req.Branch, req.MainRef, req.MainRef),
		Verification: fmt.Sprintf(
			"for sha in %s; do git merge-base --is-ancestor $sha %s || exit 1; done",
			joinShas(req.Commits), req.MainRef),
	}
}

// verificationOnlyContract builds the explicit contract that replaces a
// land task for an already-landed branch: there is nothing to merge, only
// the ancestor claim to re-prove.
func verificationOnlyContract(req LandRequest) *Task {
	return &Task{
		Kind:  TaskKindVerifyOnly,
		Title: fmt.Sprintf("verify %s is already landed on %s", req.Branch, req.MainRef),
		Description: fmt.Sprintf(
			"Every commit of branch %s is already an ancestor of %s "+
				"(git merge-base --is-ancestor), so there is no land task to "+
				"run; this contract only re-proves the landing claim.",
			req.Branch, req.MainRef),
		Verification: fmt.Sprintf(
			"for sha in %s; do git merge-base --is-ancestor $sha %s || exit 1; done",
			joinShas(req.Commits), req.MainRef),
	}
}

// joinShas renders the commit shas for the verification command line.
func joinShas(shas []string) string {
	out := ""
	for i, sha := range shas {
		if i > 0 {
			out += " "
		}
		out += sha
	}
	return out
}
