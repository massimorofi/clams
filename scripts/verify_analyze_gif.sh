#!/usr/bin/env bash
# Verifies that the "Analysis in progress" status message on the Improvements
# screen (frontend/src/components/Improvements.tsx) renders a spinning gif
# icon next to the message text: the message source file must reference a
# .gif image and define a spin/rotate/animation rule. Exits non-zero on any
# failed assertion.
set -u

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
message_file="$repo_root/frontend/src/components/Improvements.tsx"

fail() {
  echo "FAIL: $1" >&2
  exit 1
}

[ -f "$message_file" ] || fail "analysis-message source file not found: $message_file"

# 1. The 'Analysis in progress' message must still be present in the file.
if ! grep -q 'Analysis in progress' "$message_file"; then
  fail "'Analysis in progress' message not found in $message_file"
fi

# 2. The message file must reference a .gif image. Flatten newlines so a
# multi-line <img ...> element still matches.
if ! tr '\n' ' ' < "$message_file" | grep -Eq '<img[^>]*src="[^"]*\.gif"'; then
  fail "no <img> element referencing a .gif image found in $message_file"
fi

# 3. The referenced gif asset must actually ship with the repo.
gif_src="$(tr '\n' ' ' < "$message_file" | grep -Eo '<img[^>]*src="[^"]*\.gif"' | grep -Eo 'src="[^"]*\.gif"' | head -1 | sed 's/^src="//; s/"$//')"
[ -n "$gif_src" ] || fail "could not extract the .gif src from $message_file"
case "$gif_src" in
  /*) gif_asset="$repo_root/frontend/public${gif_src}" ;;
  *)  gif_asset="$repo_root/frontend/public/$gif_src" ;;
esac
if [ ! -f "$gif_asset" ]; then
  fail "gif asset referenced by $message_file not found: $gif_asset (src: $gif_src)"
fi

# 4. A spin/rotate/animation rule must exist in the message file: either a
# @keyframes rule whose name suggests spinning/rotating, or a CSS animation
# rule, or a rotate() transform.
if ! grep -Eq '@keyframes[[:space:]]+[A-Za-z0-9_-]*([Ss]pin|[Rr]otate)' "$message_file"; then
  if ! grep -Eq 'animation[A-Za-z-]*:[^;]*(spin|rotate)' "$message_file"; then
    if ! grep -Eq 'transform:[^;}]*rotate\(' "$message_file"; then
      fail "no spin/rotate/animation rule found in $message_file"
    fi
  fi
fi

# 5. The message source must be free of leftover git conflict markers.
if grep -qE '^(<{7}|={7}|>{7})( |$)' "$message_file"; then
  fail "git conflict markers left in $message_file"
fi

echo "PASS: $message_file references the gif '$gif_src' and defines a spin/rotate/animation rule."
exit 0
