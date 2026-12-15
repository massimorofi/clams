package planner

import (
	"strings"
	"testing"
)

// TestLandOnMainBranchTipAlreadyMerged reproduces the 8b5982ef incident
// shape: the branch tip had already been merged into main, yet dispatch
// still emitted a "land X on main" task. With the merge-base --is-ancestor
// pre-check wired into dispatch, an already-landed branch must yield no
// land task — only an explicit verification-only contract.
func TestLandOnMainBranchTipAlreadyMerged(t *testing.T) {
	repo := newRepo(t)
	gitRun(t, repo, "checkout", "-b", "feature")
	tip := commitFile(t, repo, "feature.txt", "feature work\n")
	gitRun(t, repo, "checkout", "main")
	gitRun(t, repo, "merge", "--no-ff", "-m", "merge feature", "feature")

	task, err := PlanLandTask(LandRequest{
		RepoDir: repo, MainRef: "main", Branch: "feature", Commits: []string{tip},
	})
	if err != nil {
		t.Fatalf("PlanLandTask: %v", err)
	}
	if task.Kind == TaskKindLand {
		t.Fatalf("branch tip %s is already merged into main; dispatch must not "+
			"emit a land task, got %q: %s", tip, task.Kind, task.Title)
	}
	if task.Kind != TaskKindVerifyOnly {
		t.Fatalf("already-landed branch should yield a verification-only "+
			"contract, got kind %q", task.Kind)
	}
	if !strings.Contains(task.Verification, "merge-base --is-ancestor") {
		t.Fatalf("verification-only contract must re-run the ancestor check, "+
			"got: %s", task.Verification)
	}
}

// TestLandOnMainFeatureAndTestsAlreadyLanded reproduces the 6b12b4f5
// incident shape: the feature commit and its tests commit were both already
// committed at shas that are ancestors of main, yet a land task was still
// planned. The whole commit set is landed, so dispatch must return the
// verification-only contract, not a land task.
func TestLandOnMainFeatureAndTestsAlreadyLanded(t *testing.T) {
	repo := newRepo(t)
	gitRun(t, repo, "checkout", "-b", "feature")
	feature := commitFile(t, repo, "feature.go", "package feature\n")
	tests := commitFile(t, repo, "feature_test.go", "package feature\n\n// tests\n")
	gitRun(t, repo, "checkout", "main")
	gitRun(t, repo, "merge", "--no-ff", "-m", "merge feature + tests", "feature")

	landed, err := CommitsLandedOnMain(repo, "main", []string{feature, tests})
	if err != nil {
		t.Fatalf("CommitsLandedOnMain: %v", err)
	}
	if !landed {
		t.Fatal("feature and tests commits were merged; want landed")
	}

	task, err := PlanLandTask(LandRequest{
		RepoDir: repo, MainRef: "main", Branch: "feature", Commits: []string{feature, tests},
	})
	if err != nil {
		t.Fatalf("PlanLandTask: %v", err)
	}
	if task.Kind == TaskKindLand {
		t.Fatalf("feature (%s) and tests (%s) are both landed on main; dispatch "+
			"must not emit a land task, got %q: %s", feature, tests, task.Kind, task.Title)
	}
	if task.Kind != TaskKindVerifyOnly {
		t.Fatalf("already-landed commit set should yield a verification-only "+
			"contract, got kind %q", task.Kind)
	}
}

// TestLandOnMainUnlandedBranchStillYieldsLandTask pins the other side of
// the rule: a branch with commits that are not ancestors of main must still
// get the ordinary land task — the pre-check must not swallow real work.
func TestLandOnMainUnlandedBranchStillYieldsLandTask(t *testing.T) {
	repo := newRepo(t)
	gitRun(t, repo, "checkout", "-b", "feature")
	feature := commitFile(t, repo, "feature.go", "package feature\n")
	tests := commitFile(t, repo, "feature_test.go", "package feature\n\n// tests\n")

	landed, err := CommitsLandedOnMain(repo, "main", []string{feature, tests})
	if err != nil {
		t.Fatalf("CommitsLandedOnMain: %v", err)
	}
	if landed {
		t.Fatal("branch is ahead of main; want not landed")
	}

	task, err := PlanLandTask(LandRequest{
		RepoDir: repo, MainRef: "main", Branch: "feature", Commits: []string{feature, tests},
	})
	if err != nil {
		t.Fatalf("PlanLandTask: %v", err)
	}
	if task.Kind != TaskKindLand {
		t.Fatalf("unlanded branch must still yield the land task, got kind %q: %s",
			task.Kind, task.Title)
	}
	if !strings.Contains(task.Title, "land feature on main") {
		t.Fatalf("land task title should name the branch and main, got: %s", task.Title)
	}
}

// TestLandOnMainPromptStatesAncestryPreCheck asserts from inside the test
// that the planner prompt text carries the merge-base --is-ancestor
// pre-check rule, so the instruction cannot silently drift away from the
// wired behaviour.
func TestLandOnMainPromptStatesAncestryPreCheck(t *testing.T) {
	if !strings.Contains(Instructions, "merge-base --is-ancestor") {
		t.Fatalf("planner prompt must state the merge-base --is-ancestor "+
			"pre-check rule, got:\n%s", Instructions)
	}
	for _, want := range []string{"land X on main", "ancestor of main", "verification-only"} {
		if !strings.Contains(Instructions, want) {
			t.Fatalf("planner prompt should mention %q to state the pre-check "+
				"rule, got:\n%s", want, Instructions)
		}
	}
}
