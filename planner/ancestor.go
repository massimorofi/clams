// Package planner holds planning helpers that decide what git work is left
// to do. This file ports the "is this branch already landed?" question that
// the dispatcher asks before yielding a landing follow-up task.
package planner

import (
	"fmt"
	"os/exec"
	"strings"
)

// CommitsLandedOnMain reports whether every commit in shas is already an
// ancestor of mainRef (typically "main") in the repository rooted at
// repoDir. A commit set whose every sha is an ancestor of main means the
// branch's work is already landed, so there is nothing left to land.
//
// Each sha is checked with `git merge-base --is-ancestor <sha> <mainRef>`,
// where exit 0 means "ancestor", exit 1 means "not an ancestor", and any
// other exit (128 for an unresolvable ref, for example) is a real error and
// is returned as one rather than being counted as "not landed". An empty
// shas slice is vacuously landed: there are no commits left to land.
func CommitsLandedOnMain(repoDir, mainRef string, shas []string) (bool, error) {
	for _, sha := range shas {
		ancestor, err := IsAncestorOf(repoDir, sha, mainRef)
		if err != nil {
			return false, err
		}
		if !ancestor {
			return false, nil
		}
	}
	return true, nil
}

// IsAncestorOf reports whether commitish is an ancestor of ref in the
// repository rooted at repoDir, i.e. whether ref's history already contains
// commitish.
func IsAncestorOf(repoDir, commitish, ref string) (bool, error) {
	cmd := exec.Command("git", "-C", repoDir, "merge-base", "--is-ancestor", commitish, ref)
	var stderr strings.Builder
	cmd.Stderr = &stderr
	if err := cmd.Run(); err != nil {
		if exitErr, ok := err.(*exec.ExitError); ok && exitErr.ExitCode() == 1 {
			// Exit 1 is git's documented answer for "not an ancestor";
			// anything else (128 on a bad ref, missing git, ...) is an error.
			return false, nil
		}
		return false, fmt.Errorf("git merge-base --is-ancestor %s %s: %w: %s",
			commitish, ref, err, strings.TrimSpace(stderr.String()))
	}
	return true, nil
}
