package planner

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// gitRun runs a git command inside repo with a hermetic identity so the
// tests never depend on the machine's global git config.
func gitRun(t *testing.T, repo string, args ...string) string {
	t.Helper()
	full := append([]string{
		"-C", repo,
		"-c", "user.email=clams-test@example.com",
		"-c", "user.name=Clams Test",
		"-c", "commit.gpgsign=false",
		"-c", "advice.detachedHead=false",
	}, args...)
	cmd := exec.Command("git", full...)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %s: %v\n%s", strings.Join(args, " "), err, out)
	}
	return strings.TrimSpace(string(out))
}

// newRepo creates a temporary git repository whose main branch already has
// one commit, and returns its path.
func newRepo(t *testing.T) string {
	t.Helper()
	repo := t.TempDir()
	gitRun(t, repo, "init", "-b", "main")
	commitFile(t, repo, "seed.txt", "seed\n")
	return repo
}

// commitFile writes name with content, commits it, and returns the new
// commit's sha.
func commitFile(t *testing.T, repo, name, content string) string {
	t.Helper()
	if err := os.WriteFile(filepath.Join(repo, name), []byte(content), 0o644); err != nil {
		t.Fatalf("write %s: %v", name, err)
	}
	gitRun(t, repo, "add", name)
	gitRun(t, repo, "commit", "-m", name)
	return gitRun(t, repo, "rev-parse", "HEAD")
}

func TestAncestry(t *testing.T) {
	t.Run("tip merged into main reports landed", func(t *testing.T) {
		repo := newRepo(t)
		gitRun(t, repo, "checkout", "-b", "feature")
		tip := commitFile(t, repo, "feature.txt", "feature work\n")
		gitRun(t, repo, "checkout", "main")
		gitRun(t, repo, "merge", "--no-ff", "-m", "merge feature", "feature")

		landed, err := CommitsLandedOnMain(repo, "main", []string{tip})
		if err != nil {
			t.Fatalf("CommitsLandedOnMain: %v", err)
		}
		if !landed {
			t.Fatalf("branch tip %s was merged into main, want landed", tip)
		}
	})

	t.Run("tip ahead of main reports not landed", func(t *testing.T) {
		repo := newRepo(t)
		gitRun(t, repo, "checkout", "-b", "feature")
		tip := commitFile(t, repo, "feature.txt", "feature work\n")

		landed, err := CommitsLandedOnMain(repo, "main", []string{tip})
		if err != nil {
			t.Fatalf("CommitsLandedOnMain: %v", err)
		}
		if landed {
			t.Fatalf("branch tip %s is ahead of main, want not landed", tip)
		}
	})

	t.Run("mixed commit set reports not landed", func(t *testing.T) {
		repo := newRepo(t)
		seed := gitRun(t, repo, "rev-parse", "HEAD")
		gitRun(t, repo, "checkout", "-b", "feature")
		first := commitFile(t, repo, "feature.txt", "first feature commit\n")
		gitRun(t, repo, "checkout", "main")
		gitRun(t, repo, "merge", "--no-ff", "-m", "merge feature", "feature")
		// The branch moves again after the merge, so its new tip is not on
		// main: the set {landed, landed, not landed} must report not landed.
		gitRun(t, repo, "checkout", "feature")
		ahead := commitFile(t, repo, "more.txt", "commit after the merge\n")

		landed, err := CommitsLandedOnMain(repo, "main", []string{seed, first, ahead})
		if err != nil {
			t.Fatalf("CommitsLandedOnMain: %v", err)
		}
		if landed {
			t.Fatalf("commit %s is ahead of main, want not landed for the mixed set", ahead)
		}
	})

	t.Run("unresolvable sha reports an error", func(t *testing.T) {
		repo := newRepo(t)
		_, err := CommitsLandedOnMain(repo, "main", []string{"0000000000000000000000000000000000000000"})
		if err == nil {
			t.Fatal("want an error for an unresolvable sha, got nil")
		}
		if !strings.Contains(err.Error(), "merge-base --is-ancestor") {
			t.Fatalf("error should name the failing git command, got: %v", err)
		}
	})
}
