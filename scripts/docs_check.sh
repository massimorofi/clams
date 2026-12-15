#!/usr/bin/env bash
# docs_check.sh — documentation link & index checker.
#
# Usage:
#   scripts/docs_check.sh [DIR]        check DIR (default: docs/ if it exists,
#                                      otherwise doc/ — this repo merged docs/
#                                      into doc/; see tests/unit/
#                                      test_docs_integrity.py)
#   scripts/docs_check.sh --self-test  run the built-in positive and negative
#                                      fixtures and exit 0 iff both behave
#
# Exits non-zero when:
#   (a) a relative Markdown link in README.md or in DIR's top-level .md files
#       points at a file that does not exist, or
#   (b) a top-level .md file in DIR is not linked from DIR/index.md or
#       README.md.
#
# Exit codes: 0 = clean, 1 = violations found, 2 = usage/environment error.
#
# Link scanning mirrors tests/unit/test_docs_integrity.py: fenced code blocks
# are skipped (examples, not references), same-file anchors and URL-scheme
# targets are ignored, and #fragment / ?query suffixes are stripped before
# resolution.

set -u

usage() {
  sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

SELF_TEST=0
TARGET=""
for arg in "$@"; do
  case "$arg" in
    --self-test) SELF_TEST=1 ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "docs_check: unknown option: $arg" >&2; exit 2 ;;
    *)
      if [ -n "$TARGET" ]; then
        echo "docs_check: one directory argument at most (got: $TARGET $arg)" >&2
        exit 2
      fi
      TARGET="$arg"
      ;;
  esac
done

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
README="$REPO_ROOT/README.md"

# extract_links FILE — print "lineno<TAB>raw-target" for every relative
# Markdown link target outside fenced code blocks.
extract_links() {
  awk '
    /^[[:space:]]*(```|~~~)/ { fence = !fence; next }
    fence { next }
    {
      line = $0
      while (match(line, /!?\[[^]]*\]\([ ]*<?[^)> \t]+/)) {
        link = substr(line, RSTART, RLENGTH)
        line = substr(line, RSTART + RLENGTH)
        sub(/^.*\]\([ ]*/, "", link)
        sub(/^</, "", link)
        raw = link
        if (raw ~ /^#/) continue
        if (raw ~ /^[A-Za-z][A-Za-z0-9+.-]*:/) continue
        target = raw
        sub(/[#?].*$/, "", target)
        gsub(/%20/, " ", target)
        if (target != "") print NR "\t" target
      }
    }
  ' "$1"
}

# resolve BASEDIR TARGET — normalized absolute path of TARGET under BASEDIR.
resolve() {
  case "$2" in
    /*) readlink -m -- "$2" ;;
    *) readlink -m -- "$1/$2" ;;
  esac
}

errors=0

# check_links FILE — rule (a): every relative link in FILE resolves.
check_links() {
  local f="$1" dir lineno target resolved
  dir="$(dirname -- "$f")"
  while IFS=$'\t' read -r lineno target; do
    [ -n "$lineno" ] || continue
    resolved="$(resolve "$dir" "$target")"
    if [ ! -e "$resolved" ]; then
      printf 'docs_check: %s:%s: broken relative link (%s) -> %s\n' \
        "$f" "$lineno" "$target" "$resolved" >&2
      errors=$((errors + 1))
    fi
  done < <(extract_links "$f")
}

# linked_targets BASEDIR FILE — normalized absolute paths of the existing
# files that FILE links to (one per line).
linked_targets() {
  local f="$2" lineno target
  [ -f "$f" ] || return 0
  while IFS=$'\t' read -r lineno target; do
    [ -n "$lineno" ] || continue
    resolve "$1" "$target"
  done < <(extract_links "$f") | sort -u
}

run_check() {
  local target_dir="$1"
  local index_md linked f base

  if [ ! -d "$target_dir" ]; then
    echo "docs_check: no such directory: $target_dir" >&2
    return 2
  fi
  index_md="$target_dir/index.md"

  # (a) broken relative links: README.md plus the target dir's .md files.
  [ -f "$README" ] && check_links "$README"
  for f in "$target_dir"/*.md; do
    [ -f "$f" ] || continue
    check_links "$f"
  done

  # (b) every top-level .md in the target dir is linked from its index.md or
  # from README.md.
  linked="$( { linked_targets "$(dirname -- "$index_md")" "$index_md"
              linked_targets "$REPO_ROOT" "$README"; } | sort -u )"
  for f in "$target_dir"/*.md; do
    [ -f "$f" ] || continue
    base="$(basename -- "$f")"
    [ "$base" = "index.md" ] && continue
    if ! printf '%s\n' "$linked" | grep -Fxq -- "$(readlink -m -- "$f")"; then
      printf 'docs_check: %s is not linked from %s or %s\n' \
        "$f" "$index_md" "$README" >&2
      errors=$((errors + 1))
    fi
  done
}

self_test() {
  local rc=0 d good

  # negative fixture: a broken relative link must exit non-zero
  d="$(mktemp -d)"
  printf '# fixture\n\n[x](nope-missing.md)\n' > "$d/a.md"
  if bash "${BASH_SOURCE[0]}" "$d" >/dev/null 2>&1; then
    echo "self-test FAIL: broken-link fixture exited 0" >&2
    rc=1
  else
    echo "self-test ok: broken-link fixture exits non-zero"
  fi
  rm -rf "$d"

  # positive fixture: every link resolves and every doc is indexed
  good="$(mktemp -d)"
  printf '# a\n\n[see b](b.md)\n' > "$good/a.md"
  printf '# b\n\nno links here\n' > "$good/b.md"
  printf '# index\n\n[a](a.md) · [b](b.md)\n' > "$good/index.md"
  if bash "${BASH_SOURCE[0]}" "$good" >/dev/null 2>&1; then
    echo "self-test ok: clean fixture exits 0"
  else
    echo "self-test FAIL: clean fixture exited non-zero" >&2
    rc=1
  fi
  rm -rf "$good"

  return "$rc"
}

if [ "$SELF_TEST" = 1 ]; then
  self_test
  exit $?
fi

if [ -z "$TARGET" ]; then
  if [ -d "$REPO_ROOT/docs" ]; then
    TARGET="$REPO_ROOT/docs"
  else
    TARGET="$REPO_ROOT/doc"
  fi
fi

run_check "$TARGET"
if [ "$errors" -gt 0 ]; then
  echo "docs_check: $errors problem(s) found" >&2
  exit 1
fi
echo "docs_check: ok ($TARGET)"
exit 0
