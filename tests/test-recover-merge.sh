#!/usr/bin/env bash
#
# test-recover-merge.sh - End-to-end test for scripts/recover-merge.sh.
#
# Builds a throwaway git repo in a mktemp directory with two branches that
# contain conflicting edits, runs `git merge` to produce an interrupted merge
# state (MERGE_HEAD present + conflict markers in a file), executes the
# recovery script against that repo and asserts:
#   * exit status 0
#   * .git/MERGE_HEAD no longer exists
#   * no conflict markers remain in any tracked file
#   * `git status --porcelain` is empty
#
# The temp directory is always cleaned up and the test exits non-zero on any
# failed assertion.
#
# Bypassing the recovery script (to prove the assertions actually bite):
#   * RECOVER_SCRIPT=/path/to/noop.sh bash tests/test-recover-merge.sh
#   * bash tests/test-recover-merge.sh --recover-script /path/to/noop.sh
#   * bash tests/test-recover-merge.sh --bypass   (uses an internal no-op)
# In every bypass case the merge is left unrecovered and the test exits non-zero.

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RECOVER_SCRIPT="${RECOVER_SCRIPT:-$REPO_ROOT/scripts/recover-merge.sh}"
BYPASS=0

usage() {
    sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --bypass)
            BYPASS=1
            ;;
        --recover-script)
            [ "$#" -ge 2 ] || { echo "FAIL: --recover-script requires a path" >&2; exit 1; }
            RECOVER_SCRIPT="$2"
            shift
            ;;
        --recover-script=*)
            RECOVER_SCRIPT="${1#*=}"
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "FAIL: unknown argument: $1" >&2
            exit 1
            ;;
    esac
    shift
done

WORK="$(mktemp -d)"
cleanup() { [ -n "${WORK:-}" ] && rm -rf "$WORK"; }
trap cleanup EXIT

fail() { echo "FAIL: $1" >&2; exit 1; }

# Isolate the throwaway repo from any ambient git configuration.
export GIT_CONFIG_GLOBAL=/dev/null
export GIT_CONFIG_SYSTEM=/dev/null
export GIT_TERMINAL_PROMPT=0
export GIT_MERGE_AUTOEDIT=no

if [ "$BYPASS" -eq 1 ]; then
    printf '#!/usr/bin/env bash\n# no-op stand-in for recover-merge.sh\nexit 0\n' > "$WORK/noop.sh"
    RECOVER_SCRIPT="$WORK/noop.sh"
fi

[ -f "$RECOVER_SCRIPT" ] || fail "recovery script not found: $RECOVER_SCRIPT"

REPO="$WORK/repo"
mkdir -p "$REPO"

# --- Build a repo with two branches containing conflicting edits ------------
git init -q -b main "$REPO" || fail "could not init throwaway repo"
git -C "$REPO" config user.name "Test Bot"
git -C "$REPO" config user.email "test@example.com"
git -C "$REPO" config commit.gpgsign false

printf 'line1\nline2\nline3\n' > "$REPO/conflict.txt"
git -C "$REPO" add conflict.txt
git -C "$REPO" commit -qm "base commit" || fail "base commit failed"

git -C "$REPO" checkout -q -b feature || fail "could not create feature branch"
printf 'line1\nfeature-change\nline3\n' > "$REPO/conflict.txt"
git -C "$REPO" commit -qam "feature edit" || fail "feature commit failed"

git -C "$REPO" checkout -q main || fail "could not checkout main"
printf 'line1\nmain-change\nline3\n' > "$REPO/conflict.txt"
git -C "$REPO" commit -qam "main edit" || fail "main commit failed"

# --- Produce an interrupted merge (conflict) --------------------------------
git -C "$REPO" merge feature >/dev/null 2>&1
# A conflicting merge returns non-zero; we only require the interrupted state.

[ -f "$REPO/.git/MERGE_HEAD" ] || fail "setup: expected MERGE_HEAD after conflicting merge"
grep -qE '^(<<<<<<<|>>>>>>>)' "$REPO/conflict.txt" \
    || fail "setup: expected conflict markers in conflict.txt"

# --- Execute the recovery script --------------------------------------------
recover_out="$(bash "$RECOVER_SCRIPT" "$REPO" 2>&1)"
recover_rc=$?
printf '%s\n' "$recover_out" >&2

# --- Assertions --------------------------------------------------------------
[ "$recover_rc" -eq 0 ] || fail "recovery script exited $recover_rc (expected 0)"

[ ! -e "$REPO/.git/MERGE_HEAD" ] || fail ".git/MERGE_HEAD still exists after recovery"

conflict_found=0
while IFS= read -r f; do
    [ -n "$f" ] || continue
    [ -f "$REPO/$f" ] || continue
    if grep -qE '^(<<<<<<<|>>>>>>>)' "$REPO/$f"; then
        echo "conflict markers remain in tracked file: $f" >&2
        conflict_found=1
    fi
done < <(git -C "$REPO" ls-files)
[ "$conflict_found" -eq 0 ] || fail "conflict markers remain in tracked files"

porcelain="$(git -C "$REPO" status --porcelain)"
[ -z "$porcelain" ] || fail "git status --porcelain is not empty: $porcelain"

echo "PASS: recover-merge.sh recovered the interrupted merge cleanly"
exit 0
