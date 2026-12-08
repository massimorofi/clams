#!/usr/bin/env bash
# Verifies that the top-left application header (the Brand component in
# frontend/src/components/Sidebar.tsx, which renders "Clams v2") no longer
# contains the green box glyph (◈) and instead references the Clams logo
# via an <img> element. Exits non-zero on any failed assertion.
set -u

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
header_file="$repo_root/frontend/src/components/Sidebar.tsx"
logo_asset="$repo_root/frontend/public/Clams_logo.jpeg"

fail() {
  echo "FAIL: $1" >&2
  exit 1
}

[ -f "$header_file" ] || fail "header source file not found: $header_file"

# 1. The old green box glyph must be gone from the header source.
if grep -q $'◈' "$header_file"; then
  fail "green box glyph ◈ still present in $header_file"
fi

# 2. An <img> element referencing the Clams logo asset must be present.
# Flatten newlines so a multi-line <img ...> element still matches.
if ! tr '\n' ' ' < "$header_file" | grep -Eq '<img[^>]*src="/Clams_logo\.jpeg"'; then
  fail "no <img> element referencing /Clams_logo.jpeg found in $header_file"
fi

# 3. The logo asset being referenced must actually ship with the repo.
if [ ! -f "$logo_asset" ]; then
  fail "logo asset not found: $logo_asset"
fi

# 4. The 'Clams v2' text must remain intact in the header.
if ! grep -q 'Clams' "$header_file" || ! grep -q '>v2<' "$header_file"; then
  fail "'Clams v2' text no longer found in $header_file"
fi

# 5. The header source must be free of leftover git conflict markers.
if grep -qE '^(<{7}|={7}|>{7})( |$)' "$header_file"; then
  fail "git conflict markers left in $header_file"
fi

echo "PASS: $header_file uses the Clams logo <img> and no longer contains the ◈ glyph."
exit 0
