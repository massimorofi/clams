#!/usr/bin/env bash
# Verifies that the Claudio UI screen header (the SectionTitle in
# frontend/src/components/ClaudioFrame.tsx, which renders the "Claudio UI"
# text) shows the Claudio logo via an <img> element placed immediately before
# that text, and that the referenced logo asset actually ships under
# frontend/public/. Exits non-zero on any failed assertion.
set -u

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
header_file="$repo_root/frontend/src/components/ClaudioFrame.tsx"
public_dir="$repo_root/frontend/public"

fail() {
  echo "FAIL: $1" >&2
  exit 1
}

[ -f "$header_file" ] || fail "header source file not found: $header_file"

# Flatten newlines so a multi-line <img ...> element still matches.
flat="$(tr '\n' ' ' < "$header_file")"

# 1. An <img> element whose src references a claudio/logo asset must be present.
img_tag="$(printf '%s' "$flat" | grep -oE '<img[^>]*src="[^"]*claudio[^"]*logo[^"]*"[^>]*>' | head -1)"
[ -n "$img_tag" ] || fail "no <img> element referencing a claudio/logo image found in $header_file"

# 2. That <img> must be rendered immediately before the 'Claudio UI' text node
#    (i.e. the img tag is followed only by whitespace and then 'Claudio UI').
if ! printf '%s' "$flat" | grep -Eq '<img[^>]*src="[^"]*claudio[^"]*logo[^"]*"[^>]*>[[:space:]]*Claudio UI'; then
  fail "the claudio/logo <img> is not rendered immediately before the 'Claudio UI' text in $header_file"
fi

# 3. The referenced asset must exist under frontend/public/.
src_path="$(printf '%s' "$img_tag" | grep -oE 'src="[^"]*"' | head -1 | sed -e 's/^src="//' -e 's/"$//')"
[ -n "$src_path" ] || fail "could not extract the logo src path from $header_file"
case "$src_path" in
  /*) asset="$public_dir$src_path" ;;
  *)  asset="$public_dir/$src_path" ;;
esac
[ -f "$asset" ] || fail "logo asset referenced as '$src_path' not found at $asset"

# 4. The header source must be free of leftover git conflict markers.
if grep -qE '^(<{7}|={7}|>{7})( |$)' "$header_file"; then
  fail "git conflict markers left in $header_file"
fi

echo "PASS: $header_file renders the Claudio logo <img src=\"$src_path\"> before the 'Claudio UI' text; asset exists at $asset."
exit 0
