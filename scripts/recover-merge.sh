#!/usr/bin/env bash
#
# recover-merge.sh - Recover a repository from an interrupted merge.
#
# Usage: recover-merge.sh [repo-path]   (default: current directory)
#
# When a merge is in progress (.git/MERGE_HEAD exists): abort the merge,
# hard-reset the working tree to discard leftover conflict-marker changes,
# refresh origin when configured, and report the workflow source branch and
# commit. Exits 0 on successful recovery, and prints a clear message when
# no merge state was found.

set -euo pipefail

REPO="${1:-.}"

if ! GIT_DIR="$(git -C "$REPO" rev-parse --git-dir 2>/dev/null)"; then
    echo "ERROR: '$REPO' is not a git repository" >&2
    exit 1
fi

case "$GIT_DIR" in
    /*) MERGE_HEAD_FILE="$GIT_DIR/MERGE_HEAD" ;;
    *)  MERGE_HEAD_FILE="$REPO/$GIT_DIR/MERGE_HEAD" ;;
esac

if [ ! -f "$MERGE_HEAD_FILE" ]; then
    echo "No merge state found in '$REPO' (no MERGE_HEAD). Nothing to recover."
    exit 0
fi

echo "Merge in progress detected in '$REPO'. Recovering..."

git -C "$REPO" merge --abort || echo "WARNING: 'git merge --abort' failed; continuing with hard reset." >&2
git -C "$REPO" reset --hard HEAD

if [ -f "$MERGE_HEAD_FILE" ]; then
    echo "ERROR: merge state still present after recovery ($MERGE_HEAD_FILE)" >&2
    exit 1
fi

if git -C "$REPO" remote get-url origin >/dev/null 2>&1; then
    git -C "$REPO" fetch origin >/dev/null 2>&1 \
        || echo "WARNING: 'git fetch origin' failed; continuing." >&2

    BRANCH="$(git -C "$REPO" rev-parse --abbrev-ref HEAD 2>/dev/null || echo '')"
    echo "Workflow source branch: ${BRANCH:-<detached HEAD>}"

    if [ -n "$BRANCH" ]; then
        if REMOTE_COMMIT="$(git -C "$REPO" ls-remote origin "refs/heads/$BRANCH" 2>/dev/null | cut -f1)"; then
            if [ -n "$REMOTE_COMMIT" ]; then
                echo "Workflow source commit on origin: $REMOTE_COMMIT"
            else
                echo "Branch '$BRANCH' not found on origin (git ls-remote)."
            fi
        else
            echo "Could not query 'git ls-remote origin'; skipping remote commit report."
        fi

        if command -v gh >/dev/null 2>&1; then
            PRS="$( (cd "$REPO" && gh pr list --head "$BRANCH" 2>/dev/null) || true)"
            if [ -n "$PRS" ]; then
                echo "Open pull requests from '$BRANCH':"
                echo "$PRS"
            else
                echo "No open pull requests found for '$BRANCH' (gh)."
            fi
        else
            echo "gh CLI not available; skipping pull request lookup."
        fi
    fi
else
    echo "No 'origin' remote configured; skipping fetch and remote reporting."
fi

echo "Merge recovery complete for '$REPO'."
exit 0
